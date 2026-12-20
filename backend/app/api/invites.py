import secrets
from datetime import timedelta
from typing import Annotated

import app.core.clock as clock
from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import bindparam, or_, select, update
from sqlalchemy.dialects.postgresql import JSONB, insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import current_user
from app.core.errors import AppError
from app.core.ratelimit import hit
from app.db import get_db
from app.models import ActivePlayer, Invite, User
from app.models.social import InviteDelivery, Notification
from app.schemas.games import TimeControlIn
from app.services.economy import lock_user_lifecycle
from app.services.friends import _lock_user_pair, require_friend
from app.services.items import ensure_loadout_complete
from app.services.notifications import notify
from app.services.settings import get_setting
from app.services.social_matches import accept_invite_domain
from app.services.social_settings import ensure_invitation_allowed, lock_social_user

router = APIRouter(prefix="/api/v1", tags=["invites"])

DbDep = Annotated[AsyncSession, Depends(get_db)]
UserDep = Annotated[User, Depends(current_user)]

_INVITE_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"
_INVITE_TTL = timedelta(minutes=10)


class SendInviteIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    friend_id: int = Field(ge=1, le=9_223_372_036_854_775_807)


@router.post("/invites")
async def create_invite(body: TimeControlIn, user: UserDep, db: DbDep) -> dict:
    await hit(f"rl:invite:create:{user.id}", limit=20, window_s=60)
    await lock_user_lifecycle(db, user.id)
    fresh_banned = await db.scalar(select(User.is_banned).where(User.id == user.id))
    if fresh_banned is None or fresh_banned:
        raise AppError(403, "USER_BANNED", "Аккаунт заблокирован")
    now = clock.now()
    time_controls = await get_setting(db, "time_controls")
    if body.time_control not in time_controls:
        raise AppError(400, "INVALID_TIME_CONTROL", "Недопустимый контроль времени")
    active = await db.get(ActivePlayer, user.id)
    if active is not None:
        raise AppError(409, "ALREADY_IN_GAME", "У вас уже есть активная партия")
    await ensure_loadout_complete(db, user.id)
    code = "".join(secrets.choice(_INVITE_ALPHABET) for _ in range(10))
    invite = Invite(
        code=code,
        creator_id=user.id,
        time_control=body.time_control,
        mode=body.mode,
        created_at=now,
        expires_at=now + _INVITE_TTL,
    )
    db.add(invite)
    return {
        "code": code,
        "expires_at": invite.expires_at,
        "mode": invite.mode,
        "time_control": invite.time_control,
    }


@router.post("/invites/{code}/send")
async def send_invite(
    code: str, body: SendInviteIn, user: UserDep, db: DbDep
) -> dict:
    if "\x00" in code:
        raise AppError(404, "INVITE_NOT_FOUND", "Инвайт не найден")
    await hit(f"rl:invite:send:{user.id}", 20, 60)
    if user.id == body.friend_id:
        raise AppError(400, "CANNOT_INVITE_SELF", "Нельзя пригласить себя")
    now = clock.now()
    # Предварительная проверка до advisory-лока: не утекаем чужие коды и не берём лок на несуществующий friend_id
    peek_creator_id = await db.scalar(select(Invite.creator_id).where(Invite.code == code))
    if peek_creator_id is None or peek_creator_id != user.id:
        raise AppError(404, "INVITE_NOT_FOUND", "Инвайт не найден")
    # Сериализация с block_user / update_social_settings до Invite FOR UPDATE
    for uid in sorted((user.id, body.friend_id)):
        await lock_social_user(db, uid)
    # 1. Захватываем блокировку инвайта до любых проверок
    invite = await db.scalar(
        select(Invite)
        .where(Invite.code == code)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    # Не утекаем информацию о существовании инвайта неавторизованным пользователям
    if invite is None or invite.creator_id != user.id:
        raise AppError(404, "INVITE_NOT_FOUND", "Инвайт не найден")

    if invite.game_id is not None or invite.expires_at <= now:
        raise AppError(400, "INVITE_EXPIRED", "Инвайт недействителен")
    if invite.target_user_id is not None and invite.target_user_id != body.friend_id:
        raise AppError(403, "FORBIDDEN", "Это приглашение предназначено другому игроку")

    # 2. Проверяем, что создатель инвайта сам не находится в активной партии
    active_creator = await db.get(ActivePlayer, user.id)
    if active_creator is not None:
        raise AppError(409, "ALREADY_IN_GAME", "У вас уже есть активная партия")

    # 3. Блокируем пару пользователей, затем проверяем бан отправителя, дружбу, блокировки и политику
    sender_locked, _ = await _lock_user_pair(db, user.id, body.friend_id)
    if sender_locked.is_banned:
        raise AppError(403, "USER_BANNED", "Аккаунт заблокирован")
    recipient = await require_friend(db, user.id, body.friend_id)
    await ensure_invitation_allowed(db, user.id, recipient.id, require_friendship=True)

    # 5. Проверяем, что получатель не в активной партии
    active_recipient = await db.get(ActivePlayer, recipient.id)
    if active_recipient is not None:
        raise AppError(409, "ALREADY_IN_GAME", "Игрок уже в партии")

    # 6. Идемпотентная доставка через pg_insert on_conflict_do_nothing
    stmt = (
        pg_insert(InviteDelivery)
        .values(code=invite.code, recipient_id=recipient.id, status="pending")
        .on_conflict_do_nothing(index_elements=["code", "recipient_id"])
    )
    res = await db.execute(stmt)

    # 7. Уведомление применяется только при реальной новой отправке
    if res.rowcount and res.rowcount > 0:
        mode_label = "Обычные шахматы" if invite.mode == "classic" else "С депом"
        await notify(
            db,
            user_id=recipient.id,
            kind="match_invite",
            title="Приглашение в игру",
            body=f"{user.login} приглашает вас сыграть партию ({invite.time_control}, {mode_label})",
            href=f"/invite.html?code={invite.code}",
            now=now,
            data={"actor_id": user.id, "invite_code": invite.code, "mode": invite.mode},
        )
    else:
        existing = await db.scalar(
            select(InviteDelivery).where(
                InviteDelivery.code == invite.code,
                InviteDelivery.recipient_id == recipient.id,
            )
        )
        if existing is not None and existing.status == "declined":
            raise AppError(400, "INVITE_DECLINED", "Игрок уже отклонил это приглашение")

    return {"status": "sent"}


@router.post("/invites/{code}/accept")
async def accept_invite(code: str, user: UserDep, db: DbDep) -> dict:
    if "\x00" in code:
        raise AppError(404, "INVITE_NOT_FOUND", "Инвайт не найден")
    game_id = await accept_invite_domain(db, code, user)
    return {"game_id": game_id}


@router.delete("/invites/{code}", status_code=204)
async def cancel_invite(code: str, user: UserDep, db: DbDep) -> None:
    if "\x00" in code:
        raise AppError(404, "INVITE_NOT_FOUND", "Инвайт не найден")
    await lock_social_user(db, user.id)
    invite = await db.scalar(
        select(Invite)
        .where(Invite.code == code)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if invite is None or invite.creator_id != user.id:
        raise AppError(404, "INVITE_NOT_FOUND", "Инвайт не найден")
    if invite.game_id is not None:
        raise AppError(400, "INVITE_EXPIRED", "Инвайт недействителен")
    # Фиксируем получателей со статусом declined до ON DELETE CASCADE (под блокировкой Invite FOR UPDATE).
    declined_recipient_ids = list(
        (
            await db.scalars(
                select(InviteDelivery.recipient_id).where(
                    InviteDelivery.code == code,
                    InviteDelivery.status == "declined",
                )
            )
        ).all()
    )
    # Сначала удаляем инвайт и сбрасываем flush, чтобы ON DELETE CASCADE заблокировал
    # InviteDelivery ДО блокировки Notification (единый порядок блокировок с block_user).
    await db.delete(invite)
    await db.flush()
    notif_match = or_(
        Notification.href == f"/invite.html?code={code}",
        Notification.href.like(f"%code={code}%"),
        Notification.data["invite_code"].astext == code,
    )
    if declined_recipient_ids:
        await db.execute(
            update(Notification)
            .where(
                Notification.kind == "match_invite",
                Notification.user_id.in_(declined_recipient_ids),
                notif_match,
            )
            .values(
                read=True,
                data=Notification.data.op("||")(
                    bindparam("declined_patch", {"invite_status": "declined"}, type_=JSONB)
                ),
            )
        )
    await db.execute(
        update(Notification)
        .where(Notification.kind == "match_invite", Notification.read.is_(False))
        .where(notif_match)
        .values(read=True)
    )
