from datetime import datetime
from typing import Any

import app.core.clock as clock
from pydantic import ValidationError
from sqlalchemy import BigInteger, cast, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.core.sessions import revoke_all
from app.db import SessionLocal, after_commit
from app.models import (
    ActivePlayer,
    AdminAudit,
    Invite,
    MarketListing,
    Setting,
    User,
)
from app.models.social import InviteDelivery, Notification
from app.services import games as games_service
from app.services import market as market_service
from app.services import matchmaking
from app.services.economy import apply_delta, lock_user, lock_user_lifecycle
from app.services.settings import DEFAULTS, SETTINGS_SCHEMA, clear_cache
from app.services.social_settings import lock_social_user

_USER_NOT_FOUND = AppError(404, "USER_NOT_FOUND", "Пользователь не найден")
_CANNOT_BAN_SELF = AppError(400, "CANNOT_BAN_SELF", "Нельзя забанить себя")
_CANNOT_BAN_ADMIN = AppError(
    400, "CANNOT_BAN_ADMIN", "Нельзя забанить админа: сначала снимите роль через CLI"
)
_SETTINGS_INCONSISTENT = AppError(
    400, "SETTINGS_INCONSISTENT", "Настройки противоречат друг другу"
)
_SETTING_NOT_FOUND = AppError(404, "SETTING_NOT_FOUND", "Неизвестная настройка")
_VALIDATION_ERROR = AppError(422, "VALIDATION_ERROR", "Некорректные данные")


def audit(db: AsyncSession, admin: User, action: str, target: str, payload: Any) -> None:
    db.add(
        AdminAudit(
            admin_id=admin.id,
            action=action,
            target=target,
            payload=payload,
        )
    )


async def get_setting_current(db: AsyncSession, key: str) -> Any:
    row = await db.get(Setting, key)
    return row.value if row is not None else DEFAULTS[key]


async def ban_user(db: AsyncSession, admin: User, user_id: int, reason: str, now: datetime) -> User:
    if user_id == admin.id:
        raise _CANNOT_BAN_SELF
    # Порядок блокировок: lock_social_user → lock_user_lifecycle → Invite → InviteDelivery
    # → MarketListing → Game → User → Notification.
    await lock_social_user(db, user_id)
    await lock_user_lifecycle(db, user_id)

    user = await db.scalar(
        select(User).where(User.id == user_id).execution_options(populate_existing=True)
    )
    if user is None:
        raise _USER_NOT_FOUND
    if user.role == "admin":
        raise _CANNOT_BAN_ADMIN

    # 1. Протушим неиспользованные инвайты забаненного и отклоним pending доставки.
    unused_invites = list(
        (
            await db.scalars(
                select(Invite)
                .where(Invite.creator_id == user_id, Invite.game_id.is_(None))
                .order_by(Invite.code)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).all()
    )
    affected_codes: list[str] = []
    for inv in unused_invites:
        affected_codes.append(inv.code)
        if inv.expires_at > now:
            inv.expires_at = now
    if affected_codes:
        pending_deliveries = list(
            (
                await db.scalars(
                    select(InviteDelivery)
                    .where(
                        InviteDelivery.code.in_(affected_codes),
                        InviteDelivery.status == "pending",
                    )
                    .order_by(InviteDelivery.code, InviteDelivery.recipient_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).all()
        )
        for deliv in pending_deliveries:
            deliv.status = "declined"

    # 2. Активные лоты по возрастанию id: лот → предмет на каждый.
    listing_ids = list(
        (
            await db.scalars(
                select(MarketListing.id)
                .where(MarketListing.seller_id == user_id, MarketListing.status == "active")
                .order_by(MarketListing.id)
            )
        ).all()
    )
    for listing_id in listing_ids:
        try:
            await market_service.cancel_listing(db, user, listing_id, now, by_admin=admin)
        except AppError as exc:
            if exc.code not in ("LISTING_NOT_ACTIVE", "LISTING_NOT_FOUND"):
                raise

    # 3. Активная партия: games, затем пользователи внутри forfeit/finish_game.
    game_id = await db.scalar(select(ActivePlayer.game_id).where(ActivePlayer.user_id == user_id))
    if game_id is not None:
        game = await games_service.lock_game(db, game_id)
        color = games_service.color_of(game, user_id)
        await games_service.forfeit(db, game, color, now)

    # 4. Пользователь (users — последняя сущность по порядку блокировок).
    banned = await lock_user(db, user_id)
    if banned.role == "admin":
        raise _CANNOT_BAN_ADMIN
    was_banned = banned.is_banned
    banned.is_banned = True
    await revoke_all(db, user_id)

    # 4b. Помечаем прочитанными непрочитанные социальные уведомления от забаненного.
    uid_str = str(user_id)
    notif_match = or_(
        Notification.data["actor_id"].astext == uid_str,
        Notification.data["requester_id"].astext == uid_str,
    )
    if affected_codes:
        notif_match = or_(
            notif_match,
            Notification.data["invite_code"].astext.in_(affected_codes),
        )
    await db.execute(
        update(Notification)
        .where(
            Notification.read.is_(False),
            Notification.kind.in_(("friend_request", "match_invite")),
            notif_match,
        )
        .values(read=True)
    )

    # 5. Очередь матчмейкинга — только после коммита (Redis), с перепроверкой бана
    # под lock_user_lifecycle, чтобы запоздавший хук не отменил поиск после разбана.
    async def _dequeue() -> None:
        async with SessionLocal() as check_db:
            async with check_db.begin():
                await lock_user_lifecycle(check_db, user_id)
                still_banned = await check_db.scalar(
                    select(User.is_banned).where(User.id == user_id)
                )
                if still_banned:
                    await matchmaking.dequeue(banned)

    after_commit(db, _dequeue)

    # 6. Аудит (не дублируем при идемпотентном повторном бане).
    if not was_banned:
        audit(db, admin, "user.ban", f"user:{user_id}", {"reason": reason})
    return banned


async def unban_user(db: AsyncSession, admin: User, user_id: int, now: datetime) -> User:
    await lock_user_lifecycle(db, user_id)
    banned = await db.scalar(
        select(User)
        .where(User.id == user_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if banned is None:
        raise _USER_NOT_FOUND
    was_banned = banned.is_banned
    banned.is_banned = False
    if was_banned:
        # Гарантируем, что старая очередь удалена до снятия блокировки и до нового входа.
        await matchmaking.dequeue(banned)
        audit(db, admin, "user.unban", f"user:{user_id}", {})
    return banned


async def adjust_balance(
    db: AsyncSession, admin: User, user_id: int, delta: int, comment: str
) -> int:
    user = await db.get(User, user_id)
    if user is None:
        raise _USER_NOT_FOUND
    new_balance = await apply_delta(
        db, user_id, delta, "admin_adjust", ref=comment, actor_id=admin.id
    )
    audit(db, admin, "user.balance", f"user:{user_id}", {"delta": delta, "comment": comment})
    return new_balance


async def set_setting(db: AsyncSession, admin: User, key: str, value: Any, now: datetime) -> Any:
    if key not in DEFAULTS:
        raise _SETTING_NOT_FOUND
    validator = SETTINGS_SCHEMA[key]
    try:
        normalized = validator(value)
    except ValidationError:
        raise _VALIDATION_ERROR

    # Перекрёстная проверка min/max шансов апгрейда сериализуется advisory-локом -1002.
    if key in ("upgrade_min_chance", "upgrade_max_chance"):
        await db.execute(select(func.pg_advisory_xact_lock(cast(-1002, BigInteger))))
    if key == "upgrade_min_chance":
        if float(normalized) > float(await get_setting_current(db, "upgrade_max_chance")):
            raise _SETTINGS_INCONSISTENT
    elif key == "upgrade_max_chance":
        if float(normalized) < float(await get_setting_current(db, "upgrade_min_chance")):
            raise _SETTINGS_INCONSISTENT

    await db.execute(
        insert(Setting)
        .values(key=key, value=normalized, updated_at=now, updated_by=admin.id)
        .on_conflict_do_update(
            index_elements=["key"],
            set_={
                "value": normalized,
                "updated_at": now,
                "updated_by": admin.id,
            },
        )
    )

    async def _clear() -> None:
        clear_cache()

    after_commit(db, _clear)
    audit(db, admin, "settings.update", f"settings:{key}", {"value": normalized})
    return normalized


async def cancel_listing_by_admin(
    db: AsyncSession, admin: User, listing_id: int, reason: str
) -> MarketListing:
    listing = await market_service.cancel_listing(
        db, admin, listing_id, clock.now(), by_admin=admin
    )
    audit(db, admin, "market.cancel", f"listing:{listing_id}", {"reason": reason})
    return listing
