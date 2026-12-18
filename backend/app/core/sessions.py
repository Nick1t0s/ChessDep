from datetime import UTC, datetime, timedelta

from fastapi import Response
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.security import hash_token, new_session_token
from app.db import SessionLocal, after_commit
from app.models import Session as SessionModel
from app.models import Session, User

_LAST_SEEN_UPDATE_S = 60


async def create_session(
    db: AsyncSession, user_id: int, ip: str | None, user_agent: str | None
) -> str:
    token = new_session_token()
    now = datetime.now(UTC)
    db.add(
        Session(
            user_id=user_id,
            token_hash=hash_token(token),
            created_at=now,
            expires_at=now + timedelta(days=settings.session_ttl_days),
            last_seen_at=now,
            ip=ip,
            user_agent=(user_agent or "")[:512],
        )
    )
    return token


async def resolve_session(
    db: AsyncSession, token: str
) -> tuple[SessionModel, User] | None:
    row = await db.scalar(select(SessionModel).where(SessionModel.token_hash == hash_token(token)))
    if row is None:
        return None
    now = datetime.now(UTC)
    if row.revoked_at is not None or row.expires_at <= now:
        return None
    user = await db.get(User, row.user_id)
    if user is None:
        return None
    if not user.is_banned and (now - row.last_seen_at).total_seconds() > _LAST_SEEN_UPDATE_S:
        # Обновляем last_seen_at после коммита в короткой транзакции, чтобы не
        # блокировать строку sessions до lock_user_lifecycle (защита от дедлока с баном).
        session_id = row.id
        seen_at = now

        async def _touch_last_seen() -> None:
            async with SessionLocal() as touch_db:
                async with touch_db.begin():
                    await touch_db.execute(
                        update(SessionModel)
                        .where(
                            SessionModel.id == session_id,
                            SessionModel.revoked_at.is_(None),
                            SessionModel.last_seen_at < seen_at,
                        )
                        .values(last_seen_at=seen_at)
                    )

        after_commit(db, _touch_last_seen)
    return row, user


async def revoke_session(db: AsyncSession, session_id: int) -> None:
    row = await db.get(SessionModel, session_id)
    if row is not None and row.revoked_at is None:
        row.revoked_at = datetime.now(UTC)


async def revoke_all(
    db: AsyncSession, user_id: int, except_session_id: int | None = None
) -> None:
    rows = await db.scalars(select(SessionModel).where(SessionModel.user_id == user_id))
    now = datetime.now(UTC)
    for row in rows:
        if row.id != except_session_id and row.revoked_at is None:
            row.revoked_at = now


async def verify_session_active(db: AsyncSession, user_id: int, session_id: int) -> bool:
    row = await db.scalar(
        select(SessionModel)
        .where(SessionModel.id == session_id)
        .execution_options(populate_existing=True)
    )
    if row is None or row.user_id != user_id:
        return False
    return row.revoked_at is None and row.expires_at > datetime.now(UTC)


def _ttl_seconds() -> int:
    return settings.session_ttl_days * 24 * 60 * 60


def set_session_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        settings.cookie_name,
        token,
        max_age=_ttl_seconds(),
        httponly=True,
        secure=settings.cookie_secure,
        samesite="strict",
        path="/",
    )


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(
        settings.cookie_name,
        path="/",
        secure=settings.cookie_secure,
        httponly=True,
        samesite="strict",
    )
