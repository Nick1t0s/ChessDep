import asyncio
import contextlib
import json
import logging
import time
import uuid

import app.core.clock as clock
from fastapi import APIRouter, WebSocket
from sqlalchemy import and_, or_, select
from starlette.websockets import WebSocketDisconnect

from app.config import settings
from app.core.sessions import resolve_session
from app.db import SessionLocal, run_after_commit
from app.models import Game, User
from app.models.social import UserBlock
from app.services import pubsub
from app.services.game_view import build_state, game_players, last_game_action

logger = logging.getLogger("app.ws")
router = APIRouter(tags=["ws"])

MAX_WS_PER_USER = 10
_SESSION_RECHECK_S = 15.0
_user_ws_counts: dict[int, int] = {}


def ws_messages(message: dict, state: dict) -> list[dict]:
    out = []
    if message.get("dep"):
        out.append({"type": "dep", "data": message["dep"]})
    out.append({"type": "state", "data": state})
    if message.get("game_over"):
        out.append({"type": "game_over", "data": message["game_over"]})
    return out


def is_chat_event(event: dict) -> bool:
    return "chat" in event


async def _authenticate_ws(game_id: uuid.UUID, token: str | None) -> int | None:
    if token is None:
        return None
    result: int | None = None
    async with SessionLocal() as db:
        async with db.begin():
            resolved = await resolve_session(db, token)
            if resolved is not None:
                _, user = resolved
                if not user.is_banned:
                    game = await db.get(Game, game_id)
                    if game is not None:
                        result = user.id
        await run_after_commit(db)
    return result


async def _load_ws_snapshot(
    game_id: uuid.UUID, user_id: int
) -> tuple[Game, dict[str, User], dict | None] | None:
    async with SessionLocal() as db:
        async with db.begin():
            game = await db.get(Game, game_id)
            if game is None:
                return None
            players = await game_players(db, game)
            last_action = await last_game_action(db, game.id)
        return game, players, last_action


async def _is_session_active(token: str) -> bool:
    active = False
    async with SessionLocal() as db:
        async with db.begin():
            resolved = await resolve_session(db, token)
            if resolved is not None:
                _, user = resolved
                active = not user.is_banned
        await run_after_commit(db)
    return active


async def _is_blocked_pair_by_login(db, viewer_id: int, sender_login: str) -> bool:
    sender_id = await db.scalar(select(User.id).where(User.login == sender_login))
    if sender_id is None or sender_id == viewer_id:
        return False
    block_id = await db.scalar(
        select(UserBlock.id).where(
            or_(
                and_(UserBlock.blocker_id == viewer_id, UserBlock.blocked_id == sender_id),
                and_(UserBlock.blocker_id == sender_id, UserBlock.blocked_id == viewer_id),
            )
        )
    )
    return block_id is not None


def _state_payload(game: Game, user_id: int, players: dict[str, User], last_action: dict | None) -> dict:
    state = build_state(game, user_id, players, clock.now(), last_action)
    return state.model_dump(mode="json", by_alias=True)


async def _safe_send_json(websocket: WebSocket, ws_lock: asyncio.Lock, payload: dict) -> bool:
    async with ws_lock:
        try:
            await websocket.send_json(payload)
            return True
        except RuntimeError:
            return False


async def _safe_send_batch(
    websocket: WebSocket, ws_lock: asyncio.Lock, payloads: list[dict]
) -> bool:
    async with ws_lock:
        try:
            for out in payloads:
                await websocket.send_json(out)
            return True
        except RuntimeError:
            return False


async def _safe_close(websocket: WebSocket, ws_lock: asyncio.Lock, code: int) -> None:
    async with ws_lock:
        with contextlib.suppress(RuntimeError):
            await websocket.close(code=code)


async def _client_loop(websocket: WebSocket, ws_lock: asyncio.Lock, token: str) -> None:
    last_check = time.monotonic()
    while True:
        try:
            message = await asyncio.wait_for(websocket.receive(), timeout=_SESSION_RECHECK_S)
        except TimeoutError:
            last_check = time.monotonic()
            if not await _is_session_active(token):
                await _safe_close(websocket, ws_lock, 4403)
                return
            continue
        if message.get("type") == "websocket.disconnect":
            raise WebSocketDisconnect(code=message.get("code", 1000))
        now_mono = time.monotonic()
        if now_mono - last_check >= _SESSION_RECHECK_S:
            last_check = now_mono
            if not await _is_session_active(token):
                await _safe_close(websocket, ws_lock, 4403)
                return
        raw = message.get("text")
        if raw is None:
            # Бинарные фреймы игнорируются.
            continue
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if isinstance(data, dict) and data.get("type") == "ping":
            if not await _safe_send_json(websocket, ws_lock, {"type": "pong"}):
                return
        # Прочие сообщения клиента игнорируются.


async def _pubsub_loop(
    websocket: WebSocket,
    ws_lock: asyncio.Lock,
    pubsub_conn,
    game_id: uuid.UUID,
    user_id: int,
    token: str,
) -> None:
    last_check = time.monotonic()
    async for message in pubsub_conn.listen():
        if message.get("type") != "message":
            continue
        try:
            event = json.loads(message["data"])
        except (TypeError, ValueError):
            continue
        if is_chat_event(event):
            chat_data = event.get("chat") or {}
            sender_login = chat_data.get("login") if isinstance(chat_data, dict) else None
            now_mono = time.monotonic()
            need_recheck = now_mono - last_check >= _SESSION_RECHECK_S
            # Если открываем транзакцию БД (для блока или по таймеру) — всегда перепроверяем сессию и бан.
            if need_recheck or isinstance(sender_login, str):
                should_close = False
                skip_chat = False
                async with SessionLocal() as db:
                    async with db.begin():
                        last_check = now_mono
                        resolved = await resolve_session(db, token)
                        if resolved is None or resolved[1].is_banned:
                            should_close = True
                        elif (
                            isinstance(sender_login, str)
                            and await _is_blocked_pair_by_login(db, user_id, sender_login)
                        ):
                            skip_chat = True
                    await run_after_commit(db)
                if should_close:
                    await _safe_close(websocket, ws_lock, 4403)
                    return
                if skip_chat:
                    continue
            if not await _safe_send_json(
                websocket, ws_lock, {"type": "chat", "data": event["chat"]}
            ):
                return
            continue
        should_close = False
        game: Game | None = None
        players: dict[str, User] = {}
        last_action: dict | None = None
        async with SessionLocal() as db:
            async with db.begin():
                resolved = await resolve_session(db, token)
                if resolved is None or resolved[1].is_banned:
                    should_close = True
                else:
                    last_check = time.monotonic()
                    game = await db.get(Game, game_id)
                    if game is not None:
                        players = await game_players(db, game)
                        last_action = await last_game_action(db, game.id)
            await run_after_commit(db)
        if should_close:
            await _safe_close(websocket, ws_lock, 4403)
            return
        if game is None:
            continue
        payload = _state_payload(game, user_id, players, last_action)
        if not await _safe_send_batch(websocket, ws_lock, ws_messages(event, payload)):
            return


@router.websocket("/ws/games/{game_id}")
async def ws_game(websocket: WebSocket, game_id: uuid.UUID) -> None:
    token = websocket.cookies.get(settings.cookie_name)
    user_id = await _authenticate_ws(game_id, token)
    if user_id is None or token is None:
        await websocket.close(code=4403)
        return
    if _user_ws_counts.get(user_id, 0) >= MAX_WS_PER_USER:
        await websocket.close(code=4429)
        return
    _user_ws_counts[user_id] = _user_ws_counts.get(user_id, 0) + 1
    channel = pubsub.game_channel(game_id)
    pubsub_conn = None
    reader_task: asyncio.Task | None = None
    listener_task: asyncio.Task | None = None
    ws_lock = asyncio.Lock()
    try:
        pubsub_conn = await pubsub.subscribe(channel)
        snapshot = await _load_ws_snapshot(game_id, user_id)
        if snapshot is None:
            await websocket.close(code=4404)
            return
        game, players, last_action = snapshot
        await websocket.accept()
        if not await _safe_send_json(
            websocket,
            ws_lock,
            {"type": "state", "data": _state_payload(game, user_id, players, last_action)},
        ):
            return
        reader_task = asyncio.create_task(_client_loop(websocket, ws_lock, token))
        listener_task = asyncio.create_task(
            _pubsub_loop(websocket, ws_lock, pubsub_conn, game.id, user_id, token)
        )
        done, pending = await asyncio.wait(
            {reader_task, listener_task}, return_when=asyncio.FIRST_COMPLETED
        )
        for task in pending:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        for task in done:
            try:
                task.result()
            except WebSocketDisconnect:
                pass
            except Exception:
                logger.exception("ws task failed for game %s user %s", game_id, user_id)
    except WebSocketDisconnect:
        pass
    finally:
        for task in (reader_task, listener_task):
            if task is not None and not task.done():
                task.cancel()
            if task is not None:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        if pubsub_conn is not None:
            with contextlib.suppress(Exception):
                await pubsub_conn.unsubscribe(channel)
            with contextlib.suppress(Exception):
                await pubsub_conn.aclose()
        cur = _user_ws_counts.get(user_id, 0)
        if cur <= 1:
            _user_ws_counts.pop(user_id, None)
        else:
            _user_ws_counts[user_id] = cur - 1
