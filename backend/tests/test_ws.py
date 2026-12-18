import json
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update

from app.api.ws import _authenticate_ws, _is_session_active, _pubsub_loop
from app.config import settings
from app.db import SessionLocal
from app.models import Session as SessionModel
from app.models import User
from tests.conftest import start_game


class _FakeWebSocket:
    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.closed_codes: list[int] = []

    async def send_json(self, data: dict) -> None:
        self.sent.append(data)

    async def close(self, code: int = 1000) -> None:
        self.closed_codes.append(code)


class _FakePubSub:
    def __init__(self, messages: list[dict]) -> None:
        self._messages = messages

    async def listen(self):
        for msg in self._messages:
            yield msg


async def _user_id(login: str) -> int:
    async with SessionLocal() as db:
        return await db.scalar(select(User.id).where(User.login == login))


async def _age_user_sessions(user_id: int, seconds: int = 120) -> datetime:
    stale_at = datetime.now(UTC) - timedelta(seconds=seconds)
    async with SessionLocal() as db:
        async with db.begin():
            await db.execute(
                update(SessionModel)
                .where(SessionModel.user_id == user_id)
                .values(last_seen_at=stale_at)
            )
    return stale_at


async def _latest_last_seen(user_id: int) -> datetime | None:
    async with SessionLocal() as db:
        return await db.scalar(
            select(SessionModel.last_seen_at)
            .where(SessionModel.user_id == user_id, SessionModel.revoked_at.is_(None))
            .order_by(SessionModel.id.desc())
            .limit(1)
        )


async def test_ws_updates_session_last_seen_at(alice, bob, rng) -> None:
    alice_id = await _user_id("alice")
    alice_token = alice.cookies.get(settings.cookie_name)
    assert alice_token is not None

    game_id_str = await start_game(alice, bob, rng)
    game_id = uuid.UUID(game_id_str)

    # 1. _authenticate_ws обновляет last_seen_at через run_after_commit.
    stale_1 = await _age_user_sessions(alice_id, 120)
    assert await _authenticate_ws(game_id, alice_token) == alice_id
    seen_1 = await _latest_last_seen(alice_id)
    assert seen_1 is not None and seen_1 > stale_1

    # 2. _is_session_active обновляет last_seen_at через run_after_commit.
    stale_2 = await _age_user_sessions(alice_id, 120)
    assert await _is_session_active(alice_token) is True
    seen_2 = await _latest_last_seen(alice_id)
    assert seen_2 is not None and seen_2 > stale_2

    # 3. _pubsub_loop (обновление состояния партии) обновляет last_seen_at через run_after_commit.
    stale_3 = await _age_user_sessions(alice_id, 120)
    ws = _FakeWebSocket()
    pubsub_conn = _FakePubSub([{"type": "message", "data": json.dumps({"version": 1})}])
    await _pubsub_loop(ws, pubsub_conn, game_id, alice_id, alice_token)
    assert len(ws.sent) == 1
    assert ws.sent[0]["type"] == "state"
    seen_3 = await _latest_last_seen(alice_id)
    assert seen_3 is not None and seen_3 > stale_3

    # 4. Забаненный пользователь не обновляет last_seen_at даже при не отозванной строке сессии.
    stale_4 = await _age_user_sessions(alice_id, 120)
    async with SessionLocal() as db:
        async with db.begin():
            user = await db.get(User, alice_id)
            assert user is not None
            user.is_banned = True

    assert await _authenticate_ws(game_id, alice_token) is None
    assert await _is_session_active(alice_token) is False
    assert await _latest_last_seen(alice_id) == stale_4
