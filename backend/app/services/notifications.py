from datetime import datetime
from typing import Any

from sqlalchemy import Text, and_, cast, exists, func, not_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

import app.core.clock as clock
from app.core.errors import AppError
from app.models.market import ItemTransfer, MarketListing
from app.models.social import Notification, UserSocialSettings

_NOTIFICATION_NOT_FOUND = AppError(404, "NOTIFICATION_NOT_FOUND", "Уведомление не найдено")
_ALLOWED_KINDS = frozenset({"friend_request", "friend_accepted", "match_invite", "market_sale", "gift"})


async def notify(
    db: AsyncSession,
    *,
    user_id: int,
    kind: str,
    title: str,
    body: str,
    href: str | None = None,
    data: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> Notification | None:
    if kind not in _ALLOWED_KINDS:
        raise AppError(400, "INVALID_NOTIFICATION_KIND", f"Неизвестный тип уведомления: {kind}")
    if href is not None:
        if not href.startswith("/") or href.startswith("//") or "\\" in href:
            raise AppError(400, "INVALID_NOTIFICATION_HREF", "Недопустимый адрес ссылки")

    # Проверяем настройки уведомлений пользователя
    settings = await db.scalar(
        select(UserSocialSettings).where(UserSocialSettings.user_id == user_id)
    )
    if settings is not None and settings.notification_settings:
        if settings.notification_settings.get(kind) is False:
            return None

    if now is None:
        now = clock.now()
    notification = Notification(
        user_id=user_id,
        kind=kind,
        title=title,
        body=body,
        href=href,
        data=data if data is not None else {},
        read=False,
        created_at=now,
    )
    db.add(notification)
    await db.flush()
    return notification


async def get_unread_count(db: AsyncSession, user_id: int) -> int:
    count = await db.scalar(
        select(func.count(Notification.id)).where(
            Notification.user_id == user_id,
            Notification.read.is_(False),
        )
    )
    return count or 0


async def list_notifications(
    db: AsyncSession,
    user_id: int,
    *,
    before_id: int | None = None,
    limit: int = 20,
) -> tuple[list[Notification], int | None, int]:
    limit = max(1, min(limit, 100))
    query = (
        select(Notification)
        .where(Notification.user_id == user_id)
        .order_by(Notification.id.desc())
        .limit(limit + 1)
    )
    if before_id is not None:
        query = query.where(Notification.id < before_id)

    rows = list((await db.scalars(query)).all())
    has_more = len(rows) > limit
    items = rows[:limit]
    next_cursor = items[-1].id if has_more and items else None
    unread_count = await get_unread_count(db, user_id)
    return items, next_cursor, unread_count


async def mark_read(db: AsyncSession, user_id: int, notification_id: int) -> None:
    notification = await db.get(Notification, notification_id)
    if notification is None or notification.user_id != user_id:
        raise _NOTIFICATION_NOT_FOUND
    # Единый порядок блокировок: ItemTransfer -> MarketListing -> Notification.
    # Не помечаем Notification dirty до обновления связанных записей (из-за autoflush).
    data = notification.data if isinstance(notification.data, dict) else {}
    if notification.kind == "gift":
        transfer_id = data.get("transfer_id")
        if isinstance(transfer_id, int) and not isinstance(transfer_id, bool):
            await db.execute(
                update(ItemTransfer)
                .where(
                    ItemTransfer.id == transfer_id,
                    ItemTransfer.to_user_id == user_id,
                    ItemTransfer.kind == "gift",
                    ItemTransfer.seen.is_(False),
                )
                .values(seen=True)
            )
    elif notification.kind == "market_sale":
        listing_id = data.get("listing_id")
        if isinstance(listing_id, int) and not isinstance(listing_id, bool):
            await db.execute(
                update(MarketListing)
                .where(
                    MarketListing.id == listing_id,
                    MarketListing.seller_id == user_id,
                    MarketListing.seller_seen.is_(False),
                )
                .values(seller_seen=True)
            )
    if not notification.read:
        await db.execute(
            update(Notification)
            .where(
                Notification.id == notification_id,
                Notification.user_id == user_id,
                Notification.read.is_(False),
            )
            .values(read=True)
        )


async def mark_all_read(db: AsyncSession, user_id: int) -> None:
    # Единый порядок блокировок: ItemTransfer -> MarketListing -> Notification.
    await db.execute(
        update(ItemTransfer)
        .where(
            ItemTransfer.to_user_id == user_id,
            ItemTransfer.kind == "gift",
            ItemTransfer.seen.is_(False),
        )
        .values(seen=True)
    )
    await db.execute(
        update(MarketListing)
        .where(
            MarketListing.seller_id == user_id,
            MarketListing.seller_seen.is_(False),
        )
        .values(seller_seen=True)
    )
    gift_transfer_id = Notification.data["transfer_id"].astext
    sale_listing_id = Notification.data["listing_id"].astext
    has_unseen_gift = exists(
        select(1).where(
            ItemTransfer.to_user_id == user_id,
            ItemTransfer.kind == "gift",
            ItemTransfer.seen.is_(False),
            cast(ItemTransfer.id, Text) == gift_transfer_id,
        )
    )
    has_unseen_sale = exists(
        select(1).where(
            MarketListing.seller_id == user_id,
            MarketListing.seller_seen.is_(False),
            cast(MarketListing.id, Text) == sale_listing_id,
        )
    )
    # Не помечаем прочитанными подарки/продажи, чьи связанные записи появились
    # конкурентно после первых двух UPDATE и всё ещё не отмечены просмотренными.
    await db.execute(
        update(Notification)
        .where(
            Notification.user_id == user_id,
            Notification.read.is_(False),
            or_(
                Notification.kind.notin_(("gift", "market_sale")),
                and_(
                    Notification.kind == "gift",
                    or_(gift_transfer_id.is_(None), not_(has_unseen_gift)),
                ),
                and_(
                    Notification.kind == "market_sale",
                    or_(sale_listing_id.is_(None), not_(has_unseen_sale)),
                ),
            ),
        )
        .values(read=True)
    )
