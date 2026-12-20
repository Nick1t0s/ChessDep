import uuid
from typing import Annotated

import app.core.clock as clock
from fastapi import APIRouter, Depends, Query, Request
from pydantic import AwareDatetime
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import current_user
from app.core.errors import AppError
from app.core.ratelimit import hit
from app.core.security import hash_password_async, verify_password_async
from app.core.sessions import revoke_all, verify_session_active
from app.db import get_db
from app.models import ActivePlayer, Ledger, User
from app.schemas.auth import LedgerItemOut, MeOut, Page, PasswordIn
from app.schemas.games import GamesHistoryOut
from app.schemas.items import DailyRewardClaimOut, DailyRewardOut
from app.services.daily_reward import claim as claim_daily_reward
from app.services.daily_reward import get_status as get_daily_reward_status
from app.services.economy import lock_user, lock_user_lifecycle
from app.services import history

router = APIRouter(prefix="/api/v1", tags=["me"])

DbDep = Annotated[AsyncSession, Depends(get_db)]
UserDep = Annotated[User, Depends(current_user)]


def me_out(user: User) -> MeOut:
    return MeOut(
        id=user.id,
        login=user.login,
        role=user.role,
        balance=user.balance,
        elo=user.elo,
    )


@router.get("/me", response_model=MeOut)
async def read_me(user: UserDep, db: DbDep) -> MeOut:
    return me_out(user)


@router.get("/me/daily-reward", response_model=DailyRewardOut)
async def read_daily_reward(user: UserDep, db: DbDep) -> DailyRewardOut:
    return await get_daily_reward_status(db, user, clock.now())


@router.post("/me/daily-reward", response_model=DailyRewardClaimOut)
async def claim_daily_reward_endpoint(user: UserDep, db: DbDep) -> DailyRewardClaimOut:
    await hit(f"rl:items:{user.id}", 3, 1)
    return await claim_daily_reward(db, user, clock.now())


@router.post("/me/password", status_code=204)
async def change_password(
    body: PasswordIn, request: Request, user: UserDep, db: DbDep
) -> None:
    await hit(f"rl:password:{user.id}", limit=5, window_s=300)
    old_hash = user.password_hash
    if not await verify_password_async(old_hash, body.old_password):
        raise AppError(400, "WRONG_PASSWORD", "Неверный пароль")
    new_hash = await hash_password_async(body.new_password)
    await lock_user_lifecycle(db, user.id)
    locked = await lock_user(db, user.id)
    if locked.is_banned:
        raise AppError(403, "USER_BANNED", "Аккаунт заблокирован")
    if locked.password_hash != old_hash:
        raise AppError(400, "WRONG_PASSWORD", "Неверный пароль")
    session_id = getattr(request.state, "session_id", None)
    if session_id is not None and not await verify_session_active(db, locked.id, session_id):
        raise AppError(401, "UNAUTHENTICATED", "Требуется вход")
    locked.password_hash = new_hash
    await revoke_all(db, locked.id, except_session_id=session_id)


@router.get("/me/active-game")
async def read_active_game(user: UserDep, db: DbDep) -> dict:
    active = await db.get(ActivePlayer, user.id)
    return {"game_id": str(active.game_id) if active is not None else None}


@router.get("/me/games", response_model=GamesHistoryOut)
async def read_games_history(
    user: UserDep,
    db: DbDep,
    before: AwareDatetime | None = None,
    before_id: uuid.UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> GamesHistoryOut:
    data = await history.user_games(db, user, before, limit, before_id=before_id)
    return GamesHistoryOut.model_validate(data)


@router.get("/me/ledger", response_model=Page[LedgerItemOut])
async def read_ledger(
    user: UserDep,
    db: DbDep,
    cursor: Annotated[int | None, Query(ge=1, le=9_223_372_036_854_775_807)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> Page[LedgerItemOut]:
    query = select(Ledger).where(Ledger.user_id == user.id)
    if cursor is not None:
        query = query.where(Ledger.id < cursor)
    query = query.order_by(Ledger.id.desc()).limit(limit + 1)
    rows = list((await db.scalars(query)).all())
    has_more = len(rows) > limit
    rows = rows[:limit]
    items = [
        LedgerItemOut(
            id=row.id,
            delta=row.delta,
            balance_after=row.balance_after,
            reason=row.reason,
            ref=row.ref,
            created_at=row.created_at,
        )
        for row in rows
    ]
    next_cursor = items[-1].id if has_more and items else None
    return Page[LedgerItemOut](items=items, next_cursor=next_cursor)
