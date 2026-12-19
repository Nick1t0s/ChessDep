from datetime import UTC, datetime, timedelta

from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

from app.main import app
from app.models import (
    InventoryItem,
    Ledger,
    Loadout,
    Session as SessionModel,
    User,
)
from app.core.security import hash_token
from app.services.settings import DEFAULTS
from tests.conftest import register


async def test_register_sets_httponly_cookie_and_signup_bonus(client, db) -> None:
    resp = await register(client)
    assert resp.status_code == 201
    set_cookie = resp.headers["set-cookie"].lower()
    assert "sid=" in set_cookie
    assert "httponly" in set_cookie
    assert "samesite=strict" in set_cookie
    assert "path=/" in set_cookie
    token = resp.cookies.get("sid")
    assert token is not None
    assert "." not in token

    me = (await client.get("/api/v1/me")).json()
    assert me["balance"] == DEFAULTS["starting_balance"]

    async with db.begin():
        total = await db.scalar(select(func.count()).select_from(Ledger))
        signup = await db.scalar(
            select(func.count()).select_from(Ledger).where(Ledger.reason == "signup_bonus")
        )
        items = (
            await db.scalars(select(InventoryItem).where(InventoryItem.source == "base"))
        ).all()
        loadout_rows = (await db.scalars(select(Loadout))).all()
    assert total == 1
    assert signup == 1
    # После регистрации — 13 базовых предметов и 13 строк loadouts (все экипированы).
    assert len(items) == 13
    assert {item.item_def_id for item in items} == set(range(1, 14))
    assert len(loadout_rows) == 13
    assert {row.slot for row in loadout_rows} == {
        "wP", "wN", "wB", "wR", "wQ", "wK",
        "bP", "bN", "bB", "bR", "bQ", "bK", "board",
    }
    assert len({row.inventory_item_id for row in loadout_rows}) == 13


async def test_session_token_stored_hashed(client, db) -> None:
    resp = await register(client)
    token = resp.cookies.get("sid")

    async with db.begin():
        rows = (await db.scalars(select(SessionModel))).all()

    assert len(rows) == 1
    saved = rows[0].token_hash
    assert saved == hash_token(token)
    assert saved != token.encode()
    assert token.encode() not in saved


async def test_register_duplicate_login_and_email(client) -> None:
    resp = await register(client, login="alice")
    assert resp.status_code == 201

    resp = await register(client, login="alice", email="other@example.com")
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "LOGIN_TAKEN"

    resp = await register(client, login="Alice", email="second@example.com")
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "LOGIN_TAKEN"

    resp = await register(client, login="bob", email="alice@example.com")
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "EMAIL_TAKEN"

    resp = await register(client, login="bob", email="ALICE@example.com")
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "EMAIL_TAKEN"


async def test_register_validation(client, db) -> None:
    payloads: list[dict[str, str]] = [
        {"login": "ab", "email": "a@example.com", "password": "password123"},
        {"login": "a b", "email": "a@example.com", "password": "password123"},
        {"login": "bad!login", "email": "a@example.com", "password": "password123"},
        {"login": "okuser", "email": "a@example.com", "password": "short"},
        {"login": "okuser", "email": "not-an-email", "password": "password123"},
        {"login": "okuser", "email": "a@example.com", "password": "password123", "role": "admin"},
    ]
    for payload in payloads:
        resp = await client.post("/api/v1/auth/register", json=payload)
        assert resp.status_code == 422, payload
        assert resp.json()["error"]["code"] == "VALIDATION_ERROR"
    async with db.begin():
        assert await db.scalar(select(func.count()).select_from(User)) == 0


async def test_login_ok_and_wrong_password(client) -> None:
    resp = await register(client, login="alice")
    assert resp.status_code == 201

    unknown = await client.post(
        "/api/v1/auth/login", json={"login": "ghost", "password": "password123"}
    )
    wrong = await client.post(
        "/api/v1/auth/login", json={"login": "alice", "password": "wrong-password"}
    )
    assert unknown.status_code == 401
    assert wrong.status_code == 401
    assert unknown.json() == wrong.json()

    ok = await client.post(
        "/api/v1/auth/login", json={"login": "alice", "password": "password123"}
    )
    assert ok.status_code == 200
    assert ok.json()["login"] == "alice"


async def test_login_fail_lockout(client) -> None:
    resp = await register(client, login="alice")
    assert resp.status_code == 201
    for _ in range(5):
        resp = await client.post(
            "/api/v1/auth/login", json={"login": "alice", "password": "wrong-password"}
        )
        assert resp.status_code == 401
    resp = await client.post(
        "/api/v1/auth/login", json={"login": "alice", "password": "password123"}
    )
    assert resp.status_code == 429
    assert resp.json()["error"]["code"] == "RATE_LIMITED"


async def test_logout_revokes_session(client) -> None:
    resp = await register(client)
    token = resp.cookies.get("sid")

    logout = await client.post("/api/v1/auth/logout")
    assert logout.status_code == 204

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as fresh:
        me = await fresh.get("/api/v1/me", headers={"Cookie": f"sid={token}"})
    assert me.status_code == 401
    assert me.json()["error"]["code"] == "UNAUTHENTICATED"


async def test_password_change_revokes_other_sessions(client) -> None:
    resp = await register(client)
    old_token = resp.cookies.get("sid")

    login = await client.post(
        "/api/v1/auth/login", json={"login": "alice", "password": "password123"}
    )
    assert login.status_code == 200

    changed = await client.post(
        "/api/v1/me/password",
        json={"old_password": "password123", "new_password": "new-password-8"},
    )
    assert changed.status_code == 204

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as fresh:
        me_old = await fresh.get("/api/v1/me", headers={"Cookie": f"sid={old_token}"})
    assert me_old.status_code == 401

    me_new = await client.get("/api/v1/me")
    assert me_new.status_code == 200


async def test_banned_user_rejected(client, db) -> None:
    resp = await register(client)
    assert resp.status_code == 201
    async with db.begin():
        user = (await db.scalars(select(User))).one()
        user.is_banned = True

    me = await client.get("/api/v1/me")
    assert me.status_code == 403
    assert me.json()["error"]["code"] == "USER_BANNED"

    login = await client.post(
        "/api/v1/auth/login", json={"login": "alice", "password": "password123"}
    )
    assert login.status_code == 403
    assert login.json()["error"]["code"] == "USER_BANNED"


async def test_expired_session_rejected(client, db) -> None:
    resp = await register(client)
    assert resp.status_code == 201
    async with db.begin():
        row = (await db.scalars(select(SessionModel))).one()
        row.expires_at = datetime.now(UTC) - timedelta(seconds=1)

    me = await client.get("/api/v1/me")
    assert me.status_code == 401


async def test_logout_clears_cookie_when_banned_and_login_no_enum(client, db) -> None:
    resp = await register(client, login="alice")
    assert resp.status_code == 201
    async with db.begin():
        user = (await db.scalars(select(User))).one()
        user.is_banned = True

    # Забаненный может очистить куку через /logout.
    out = await client.post("/api/v1/auth/logout")
    assert out.status_code == 204
    assert "Max-Age=0" in out.headers["set-cookie"]

    # Несуществующий логин тоже ограничен после 5 попыток с того же IP (нет перечисления).
    for _ in range(5):
        r = await client.post("/api/v1/auth/login", json={"login": "ghost_user", "password": "bad"})
        assert r.status_code == 401
    r6 = await client.post("/api/v1/auth/login", json={"login": "ghost_user", "password": "bad"})
    assert r6.status_code == 429


async def test_password_change_rate_limited(client) -> None:
    await register(client, login="alice")
    for _ in range(5):
        r = await client.post(
            "/api/v1/me/password",
            json={"old_password": "wrong-pass", "new_password": "new-password-8"},
        )
        assert r.status_code == 400
    r6 = await client.post(
        "/api/v1/me/password",
        json={"old_password": "wrong-pass", "new_password": "new-password-8"},
    )
    assert r6.status_code == 429


async def test_login_nul_byte_rejected_422(client) -> None:
    resp = await client.post(
        "/api/v1/auth/login", json={"login": "alice\u0000", "password": "password123"}
    )
    assert resp.status_code == 422


async def test_password_change_and_login_race_checks_hash(client, monkeypatch) -> None:
    from app.api import auth as auth_api
    from app.api import me as me_api

    await register(client, login="alice", password="password123")
    orig_verify = auth_api.verify_password_async
    changed_once = False

    async def verify_then_change(stored_hash: str, plain: str) -> bool:
        nonlocal changed_once
        ok = await orig_verify(stored_hash, plain)
        if not changed_once:
            changed_once = True
            async with AsyncClient(
                transport=ASGITransport(app=app),
                base_url="http://test",
                headers={"Origin": "http://test"},
            ) as other:
                res = await other.post(
                    "/api/v1/auth/login", json={"login": "alice", "password": "password123"}
                )
                assert res.status_code == 200
                upd = await other.post(
                    "/api/v1/me/password",
                    json={"old_password": "password123", "new_password": "new-password-8"},
                )
                assert upd.status_code == 204
        return ok

    monkeypatch.setattr(auth_api, "verify_password_async", verify_then_change)
    stale_login = await client.post(
        "/api/v1/auth/login", json={"login": "alice", "password": "password123"}
    )
    assert stale_login.status_code == 401
    monkeypatch.undo()

    # Проверка, что смена пароля с устаревшим хешем также отклоняется.
    orig_hash = me_api.hash_password_async
    swapped = False

    async def hash_then_rotate(plain: str) -> str:
        nonlocal swapped
        hashed = await orig_hash(plain)
        if not swapped:
            swapped = True
            async with AsyncClient(
                transport=ASGITransport(app=app),
                base_url="http://test",
                headers={"Origin": "http://test"},
            ) as other:
                login = await other.post(
                    "/api/v1/auth/login", json={"login": "alice", "password": "new-password-8"}
                )
                assert login.status_code == 200
                upd = await other.post(
                    "/api/v1/me/password",
                    json={"old_password": "new-password-8", "new_password": "rotated-password-9"},
                )
                assert upd.status_code == 204
        return hashed

    monkeypatch.setattr(me_api, "hash_password_async", hash_then_rotate)
    login2 = await client.post(
        "/api/v1/auth/login", json={"login": "alice", "password": "new-password-8"}
    )
    assert login2.status_code == 200
    stale_pw = await client.post(
        "/api/v1/me/password",
        json={"old_password": "new-password-8", "new_password": "attacker-password-1"},
    )
    assert stale_pw.status_code in (400, 401)


async def test_register_zero_starting_balance_no_ledger_row(client, db) -> None:
    from tests.conftest import set_setting

    await set_setting("starting_balance", 0)
    resp = await register(client, login="zerouser", email="zero@example.com")
    assert resp.status_code == 201, resp.text
    assert resp.json()["balance"] == 0

    async with db.begin():
        rows = (
            await db.scalars(select(Ledger).where(Ledger.reason == "signup_bonus"))
        ).all()
    assert rows == []


async def test_change_password_revoked_session_returns_unauthenticated(client, monkeypatch) -> None:
    from app.api import me as me_api

    resp = await register(client, login="pwuser", email="pwuser@example.com")
    assert resp.status_code == 201, resp.text

    async def always_revoked(db, user_id, session_id):
        return False

    monkeypatch.setattr(me_api, "verify_session_active", always_revoked)
    change = await client.post(
        "/api/v1/me/password",
        json={"old_password": "password123", "new_password": "new-password-8"},
    )
    assert change.status_code == 401
    assert change.json()["error"]["code"] == "UNAUTHENTICATED"
