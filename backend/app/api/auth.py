from typing import Annotated

import app.core.clock as clock
from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.deps import client_ip
from app.core.errors import AppError
from app.core.ratelimit import count, hit, incr
from app.core.security import DUMMY_HASH, hash_password_async, verify_password_async
from app.core.sessions import (
    clear_session_cookie,
    create_session,
    resolve_session,
    revoke_session,
    set_session_cookie,
)
from app.api.me import me_out
from app.db import get_db
from app.models import User
from app.redis import redis_client
from app.schemas.auth import LoginIn, MeOut, RegisterIn
from app.services import matchmaking
from app.services.economy import apply_delta, lock_user, lock_user_lifecycle
from app.services.items import grant_base_items
from app.services.settings import get_setting

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])

DbDep = Annotated[AsyncSession, Depends(get_db)]


@router.post("/register", status_code=201, response_model=MeOut)
async def register(
    body: RegisterIn, request: Request, response: Response, db: DbDep
) -> MeOut:
    ip = client_ip(request)
    await hit(f"rl:register:{ip}", limit=5, window_s=3600)
    login_taken = await db.scalar(select(User.id).where(User.login == body.login))
    if login_taken is not None:
        raise AppError(409, "LOGIN_TAKEN", "Логин уже занят")
    email_taken = await db.scalar(select(User.id).where(User.email == body.email))
    if email_taken is not None:
        raise AppError(409, "EMAIL_TAKEN", "Email уже занят")
    user = User(
        login=body.login,
        email=body.email,
        password_hash=await hash_password_async(body.password),
        balance=0,
    )
    db.add(user)
    try:
        await db.flush()
    except IntegrityError as exc:
        orig = exc.orig
        constraint = (
            getattr(orig, "constraint_name", None)
            or getattr(getattr(orig, "__cause__", None), "constraint_name", None)
            or ""
        )
        if constraint.endswith("uq_users_login"):
            raise AppError(409, "LOGIN_TAKEN", "Логин уже занят") from exc
        if constraint.endswith("uq_users_email"):
            raise AppError(409, "EMAIL_TAKEN", "Email уже занят") from exc
        raise
    starting_balance = int(await get_setting(db, "starting_balance"))
    if starting_balance > 0:
        await apply_delta(db, user.id, starting_balance, "signup_bonus")
    await grant_base_items(db, user.id, clock.now())
    token = await create_session(
        db, user.id, ip, request.headers.get("user-agent")
    )
    set_session_cookie(response, token)
    return me_out(user)


@router.post("/login", status_code=200, response_model=MeOut)
async def login(
    body: LoginIn, request: Request, response: Response, db: DbDep
) -> MeOut:
    ip = client_ip(request)
    await hit(f"rl:login:{ip}", limit=10, window_s=60)
    loginfail_key = f"rl:loginfail:{ip or 'unknown'}:{body.login.lower()}"
    if await incr(loginfail_key, 900) > 5:
        raise AppError(429, "RATE_LIMITED", "Слишком много попыток, подождите")
    user = await db.scalar(select(User).where(User.login == body.login))
    if user is None:
        await verify_password_async(DUMMY_HASH, body.password)
        raise AppError(401, "INVALID_CREDENTIALS", "Неверный логин или пароль")
    checked_hash = user.password_hash
    if not await verify_password_async(checked_hash, body.password):
        raise AppError(401, "INVALID_CREDENTIALS", "Неверный логин или пароль")
    user = await lock_user(db, user.id)
    if user.is_banned:
        raise AppError(403, "USER_BANNED", "Аккаунт заблокирован")
    if user.password_hash != checked_hash:
        raise AppError(401, "INVALID_CREDENTIALS", "Неверный логин или пароль")
    await redis_client.delete(loginfail_key)
    token = await create_session(db, user.id, ip, request.headers.get("user-agent"))
    set_session_cookie(response, token)
    return me_out(user)


@router.post("/logout", status_code=204)
async def logout(request: Request, response: Response, db: DbDep) -> None:
    token = request.cookies.get(settings.cookie_name)
    if token:
        resolved = await resolve_session(db, token)
        if resolved is not None:
            session_obj, user = resolved
            await lock_user_lifecycle(db, user.id)
            await revoke_session(db, session_obj.id)
            await matchmaking.dequeue(user)
    clear_session_cookie(response)
