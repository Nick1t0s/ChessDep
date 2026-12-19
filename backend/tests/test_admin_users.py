import asyncio
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update

from app.core import clock as clock_module
from app.core.errors import AppError
from app.core.security import hash_password
from app.db import SessionLocal
from app.models import (
    ActivePlayer,
    AdminAudit,
    Game,
    InventoryItem,
    Ledger,
    MarketListing,
    Session as SessionModel,
    User,
)
from app.redis import redis_client
from app.services import admin_users as admin_users_service
from app.services import games as games_service
from app.services import matchmaking
from app.services.settings import DEFAULTS
from tests.conftest import anonymous, give_items, start_game


async def _user_id(login: str) -> int:
    async with SessionLocal() as db:
        return await db.scalar(select(User.id).where(User.login == login))


async def test_admin_endpoints_require_admin(alice, admin, rng) -> None:
    alice_id = await _user_id("alice")
    game_id = await start_game(alice, admin, rng)
    paths = [
        "/api/v1/admin/users",
        f"/api/v1/admin/users/{alice_id}",
        "/api/v1/admin/settings",
        "/api/v1/admin/rolls",
        f"/api/v1/admin/games/{game_id}/events",
        "/api/v1/admin/market",
        "/api/v1/admin/audit",
    ]
    for path in paths:
        resp = await alice.get(path)
        assert resp.status_code == 403, (path, resp.text)
        assert resp.json()["error"]["code"] == "FORBIDDEN"


async def test_admin_users_search(alice, bob, admin) -> None:
    resp = await admin.get("/api/v1/admin/users?q=ali")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["total"] == 1
    assert body["items"][0]["login"] == "alice"

    resp = await admin.get("/api/v1/admin/users?q=@example")
    body = resp.json()
    assert body["total"] == 3
    assert {i["login"] for i in body["items"]} == {"alice", "bob", "admin"}

    # Пагинация: limit=2 → 2 из 3.
    resp = await admin.get("/api/v1/admin/users?q=@example&limit=2")
    body = resp.json()
    assert body["total"] == 3
    assert len(body["items"]) == 2

    alice_id = await _user_id("alice")
    resp = await admin.get(f"/api/v1/admin/users/{alice_id}")
    assert resp.status_code == 200, resp.text
    detail = resp.json()
    assert "ledger" in detail
    # 13 базовых предметов при регистрации.
    assert detail["items_owned"] == 13
    assert detail["active_listings"] == 0


async def test_ban_flow(alice, bob, admin, rng) -> None:
    alice_id = await _user_id("alice")
    bob_id = await _user_id("bob")
    admin_id = await _user_id("admin")

    ids = await give_items("bob", ["genesis-wp"])
    resp = await bob.post(
        "/api/v1/market/listings", json={"item_id": ids[0], "price": 10}
    )
    assert resp.status_code == 201, resp.text
    listing_id = resp.json()["id"]

    game_id = await start_game(alice, bob, rng)

    # «Зависший» в очереди bob имитируется напрямую в Redis.
    await redis_client.set(f"mm:user:{bob_id}", "3+2")
    await redis_client.rpush("mm:queue:3+2", str(bob_id))

    resp = await admin.post(
        f"/api/v1/admin/users/{bob_id}/ban", json={"reason": "тест"}
    )
    assert resp.status_code == 200, resp.text

    # Партия finished, побеждает alice, resign.
    async with SessionLocal() as db:
        game = await db.get(Game, uuid.UUID(game_id))
        assert game is not None
        alice_color = "white" if game.white_id == alice_id else "black"
        assert game.status == "finished"
        assert game.result == alice_color
        assert game.end_reason == "resign"

        listing = await db.get(MarketListing, listing_id)
        assert listing is not None
        assert listing.status == "cancelled"
        item = await db.get(InventoryItem, ids[0])
        assert item is not None
        assert item.user_id == bob_id
        assert item.status == "owned"

        audit_rows = (
            await db.scalars(
                select(AdminAudit).where(
                    AdminAudit.action == "user.ban", AdminAudit.target == f"user:{bob_id}"
                )
            )
        ).all()
        assert len(audit_rows) == 1
        assert audit_rows[0].admin_id == admin_id
        assert audit_rows[0].payload == {"reason": "тест"}

    # Очередь матчмейкинга очищена.
    assert await redis_client.get(f"mm:user:{bob_id}") is None
    assert await redis_client.llen("mm:queue:3+2") == 0

    # Старая cookie bob отозвана, логин заблокирован.
    resp = await bob.get("/api/v1/me")
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "UNAUTHENTICATED"

    async with anonymous() as fresh:
        resp = await fresh.post(
            "/api/v1/auth/login", json={"login": "bob", "password": "password123"}
        )
        assert resp.status_code == 403, resp.text
        assert resp.json()["error"]["code"] == "USER_BANNED"

    # Разбан: логин успешен.
    resp = await admin.post(f"/api/v1/admin/users/{bob_id}/unban")
    assert resp.status_code == 200, resp.text
    async with anonymous() as fresh:
        resp = await fresh.post(
            "/api/v1/auth/login", json={"login": "bob", "password": "password123"}
        )
        assert resp.status_code == 200, resp.text


async def test_ban_restrictions(alice, admin) -> None:
    admin_id = await _user_id("admin")

    resp = await admin.post(
        f"/api/v1/admin/users/{admin_id}/ban", json={"reason": "себя"}
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "CANNOT_BAN_SELF"

    async with SessionLocal() as db:
        async with db.begin():
            boss = User(
                login="boss",
                email="boss@example.com",
                password_hash=hash_password("password123"),
                role="admin",
            )
            db.add(boss)
            await db.flush()
            boss_id = boss.id

    resp = await admin.post(
        f"/api/v1/admin/users/{boss_id}/ban", json={"reason": "админ"}
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "CANNOT_BAN_ADMIN"

    resp = await admin.post(
        "/api/v1/admin/users/999999/ban", json={"reason": "нет такого"}
    )
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "USER_NOT_FOUND"


async def test_admin_balance(alice, admin) -> None:
    alice_id = await _user_id("alice")
    admin_id = await _user_id("admin")

    resp = await admin.post(
        f"/api/v1/admin/users/{alice_id}/balance",
        json={"delta": 500, "comment": "выдача за тесты"},
    )
    assert resp.status_code == 200, resp.text
    assert (await alice.get("/api/v1/me")).json()["balance"] == 1500

    async with SessionLocal() as db:
        row = (
            await db.scalars(
                select(Ledger).where(
                    Ledger.user_id == alice_id, Ledger.reason == "admin_adjust"
                )
            )
        ).one()
        assert row.delta == 500
        assert row.actor_id == admin_id
        assert row.ref == "выдача за тесты"

    resp = await admin.post(
        f"/api/v1/admin/users/{alice_id}/balance",
        json={"delta": -1_000_000, "comment": "штраф"},
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "INSUFFICIENT_FUNDS"

    resp = await admin.post(
        f"/api/v1/admin/users/{alice_id}/balance",
        json={"delta": 0, "comment": "ноль"},
    )
    assert resp.status_code == 422


async def test_admin_settings(alice, bob, admin, rng) -> None:
    resp = await admin.get("/api/v1/admin/settings")
    assert resp.status_code == 200, resp.text
    body = {row["key"]: row for row in resp.json()}
    assert set(body) == set(DEFAULTS)
    for key, entry in body.items():
        assert entry["default"] == DEFAULTS[key]
        assert entry["value"] == DEFAULTS[key]

    game_id = await start_game(alice, bob, rng)

    resp = await admin.put(
        "/api/v1/admin/settings/dep_multiplier", json={"value": 0.5}
    )
    assert resp.status_code == 200, resp.text

    # Шанс N→Q у ходящего = 3/9 * 0.5 = 1/6.
    resp = await alice.get(f"/api/v1/games/{game_id}/dep-options")
    assert resp.status_code == 200, resp.text
    options = resp.json()
    n_options = [p for p in options["pieces"] if p["piece"] == "N"]
    assert n_options
    q_target = next(t for t in n_options[0]["targets"] if t["piece"] == "Q")
    assert abs(q_target["chance"] - 1 / 6) < 1e-9

    resp = await admin.put(
        "/api/v1/admin/settings/dep_multiplier", json={"value": "abc"}
    )
    assert resp.status_code == 422
    resp = await admin.put("/api/v1/admin/settings/dep_multiplier", json={"value": 0})
    assert resp.status_code == 422

    resp = await admin.put(
        "/api/v1/admin/settings/unknown_key", json={"value": 1}
    )
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "SETTING_NOT_FOUND"

    resp = await admin.put(
        "/api/v1/admin/settings/upgrade_min_chance", json={"value": 0.9}
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "SETTINGS_INCONSISTENT"

    resp = await admin.put(
        "/api/v1/admin/settings/time_controls", json={"value": ["3+2", "bad"]}
    )
    assert resp.status_code == 422

    bad_weights = {k: 1 for k in ("common", "uncommon", "rare", "epic", "legendary")}
    resp = await admin.put(
        "/api/v1/admin/settings/rarity_weights", json={"value": bad_weights}
    )
    assert resp.status_code == 422

    async with SessionLocal() as db:
        rows = (
            await db.scalars(
                select(AdminAudit).where(AdminAudit.action == "settings.update")
            )
        ).all()
    assert len(rows) == 1


async def test_admin_rolls_events_market_audit(alice, bob, admin, rng) -> None:
    alice_id = await _user_id("alice")
    bob_id = await _user_id("bob")
    game_id = await start_game(alice, bob, rng)

    # Деп (успех при roll_value 0 меньше шанса).
    resp = await alice.post(
        f"/api/v1/games/{game_id}/dep", json={"square": "e2", "target": "N"}
    )
    assert resp.status_code == 200, resp.text

    resp = await admin.get(f"/api/v1/admin/rolls?user_id={alice_id}")
    assert resp.status_code == 200, resp.text
    rolls = resp.json()["items"]
    assert len(rolls) == 1
    assert rolls[0]["kind"] == "dep"
    assert rolls[0]["ref"] == game_id

    resp = await admin.get(f"/api/v1/admin/rolls?user_id={alice_id}&kind=case_open")
    assert resp.json()["items"] == []
    resp = await admin.get(f"/api/v1/admin/rolls?user_id={bob_id}&kind=dep")
    assert resp.json()["items"] == []

    # После депа белых ход сразу у чёрных — ответ чёрных даёт второе событие в events.
    resp = await bob.post(f"/api/v1/games/{game_id}/move", json={"uci": "e7e5"})
    assert resp.status_code == 200, resp.text

    resp = await admin.get(f"/api/v1/admin/games/{game_id}/events")
    assert resp.status_code == 200, resp.text
    events = resp.json()
    assert [e["seq"] for e in events] == sorted(e["seq"] for e in events)
    assert [e["kind"] for e in events] == ["dep", "move"]

    # Админ снимает чужой лот.
    ids = await give_items("bob", ["genesis-wp"])
    resp = await bob.post(
        "/api/v1/market/listings", json={"item_id": ids[0], "price": 50}
    )
    assert resp.status_code == 201, resp.text
    listing_id = resp.json()["id"]

    resp = await admin.post(
        f"/api/v1/admin/market/listings/{listing_id}/cancel",
        json={"reason": "модерация"},
    )
    assert resp.status_code == 200, resp.text

    resp = await admin.get("/api/v1/admin/market?status=cancelled")
    body = resp.json()
    assert body["items"][0]["id"] == listing_id

    async with SessionLocal() as db:
        item = await db.get(InventoryItem, ids[0])
        assert item is not None
        assert item.user_id == bob_id
        assert item.status == "owned"

    # Журнал админа: последние сверху.
    resp = await admin.get("/api/v1/admin/audit")
    body = resp.json()
    assert body["items"][0]["action"] == "market.cancel"
    assert body["items"][0]["admin_login"] == "admin"
    ids_in_order = [row["id"] for row in body["items"]]
    assert ids_in_order == sorted(ids_in_order, reverse=True)


async def test_admin_rarity_weights_and_daily_reward_rolls(admin) -> None:
    weights = {
        "common": 5000,
        "uncommon": 2500,
        "rare": 1500,
        "epic": 700,
        "legendary": 250,
        "mythic": 50,
    }
    resp = await admin.put("/api/v1/admin/settings/rarity_weights", json={"value": weights})
    assert resp.status_code == 200, resp.text
    assert resp.json()["value"] == weights

    resp_rolls = await admin.get("/api/v1/admin/rolls?kind=daily_reward")
    assert resp_rolls.status_code == 200, resp_rolls.text
    assert resp_rolls.json()["items"] == []


async def test_ban_concurrent_with_create_game_leaves_no_active_game(alice, bob, admin) -> None:
    alice_id = await _user_id("alice")
    bob_id = await _user_id("bob")
    inv = await alice.post("/api/v1/invites", json={"time_control": "3+2"})
    assert inv.status_code == 200
    code = inv.json()["code"]

    ban_resp, accept_resp = await asyncio.gather(
        admin.post(f"/api/v1/admin/users/{bob_id}/ban", json={"reason": "race"}),
        bob.post(f"/api/v1/invites/{code}/accept"),
    )
    assert ban_resp.status_code == 200, ban_resp.text
    assert accept_resp.status_code in (200, 403), accept_resp.text

    async with SessionLocal() as db:
        bob_user = await db.get(User, bob_id)
        active = await db.get(ActivePlayer, bob_id)
        created_game = (
            await db.get(Game, uuid.UUID(accept_resp.json()["game_id"]))
            if accept_resp.status_code == 200
            else None
        )
    assert bob_user is not None and bob_user.is_banned is True
    assert active is None
    if created_game is not None:
        alice_color = "white" if created_game.white_id == alice_id else "black"
        assert created_game.status == "finished"
        assert created_game.end_reason == "resign"
        assert created_game.result == alice_color


async def test_ban_error_rolls_back_atomically_and_retry_forfeits_game(
    alice, bob, admin, rng, monkeypatch
) -> None:
    alice_id = await _user_id("alice")
    bob_id = await _user_id("bob")

    ids = await give_items("bob", ["genesis-wp"])
    listing_resp = await bob.post(
        "/api/v1/market/listings", json={"item_id": ids[0], "price": 25}
    )
    assert listing_resp.status_code == 201, listing_resp.text
    listing_id = listing_resp.json()["id"]

    game_id = await start_game(alice, bob, rng)

    async def fail_forfeit(*args, **kwargs):
        raise AppError(500, "INJECTED_ERROR", "fail")

    monkeypatch.setattr(games_service, "forfeit", fail_forfeit)

    resp = await admin.post(
        f"/api/v1/admin/users/{bob_id}/ban", json={"reason": "err"}
    )
    assert resp.status_code == 500, resp.text

    async with SessionLocal() as db:
        bob_user = await db.get(User, bob_id)
        active_bob = await db.get(ActivePlayer, bob_id)
        game = await db.get(Game, uuid.UUID(game_id))
        listing = await db.get(MarketListing, listing_id)
        audit_rows = (
            await db.scalars(
                select(AdminAudit).where(
                    AdminAudit.action == "user.ban", AdminAudit.target == f"user:{bob_id}"
                )
            )
        ).all()
    assert bob_user is not None and bob_user.is_banned is False
    assert active_bob is not None
    assert game is not None and game.status == "active"
    assert listing is not None and listing.status == "active"
    assert len(audit_rows) == 0
    assert (await bob.get("/api/v1/me")).status_code == 200

    monkeypatch.undo()
    retry_resp = await admin.post(
        f"/api/v1/admin/users/{bob_id}/ban", json={"reason": "retry"}
    )
    assert retry_resp.status_code == 200, retry_resp.text

    async with SessionLocal() as db:
        bob_user = await db.get(User, bob_id)
        active_bob = await db.get(ActivePlayer, bob_id)
        game = await db.get(Game, uuid.UUID(game_id))
        listing = await db.get(MarketListing, listing_id)
        audit_rows = (
            await db.scalars(
                select(AdminAudit).where(
                    AdminAudit.action == "user.ban", AdminAudit.target == f"user:{bob_id}"
                )
            )
        ).all()
    assert bob_user is not None and bob_user.is_banned is True
    assert active_bob is None
    assert game is not None
    alice_color = "white" if game.white_id == alice_id else "black"
    assert game.status == "finished"
    assert game.end_reason == "resign"
    assert game.result == alice_color
    assert listing is not None and listing.status == "cancelled"
    assert len(audit_rows) == 1

    repeat_resp = await admin.post(
        f"/api/v1/admin/users/{bob_id}/ban", json={"reason": "repeat"}
    )
    assert repeat_resp.status_code == 200, repeat_resp.text
    async with SessionLocal() as db:
        audit_rows_after = (
            await db.scalars(
                select(AdminAudit).where(
                    AdminAudit.action == "user.ban", AdminAudit.target == f"user:{bob_id}"
                )
            )
        ).all()
    assert len(audit_rows_after) == 1


async def test_ban_serialized_with_unban_never_forfeits_post_unban_game(
    alice, bob, admin, rng, monkeypatch
) -> None:
    alice_id = await _user_id("alice")
    bob_id = await _user_id("bob")
    game1_id = await start_game(alice, bob, rng)

    orig_forfeit = games_service.forfeit
    entered = asyncio.Event()
    release = asyncio.Event()
    triggered = False

    async def paused_forfeit(db, game, color, now):
        nonlocal triggered
        if not triggered:
            triggered = True
            entered.set()
            await release.wait()
        return await orig_forfeit(db, game, color, now)

    monkeypatch.setattr(games_service, "forfeit", paused_forfeit)

    ban_task = asyncio.create_task(
        admin.post(f"/api/v1/admin/users/{bob_id}/ban", json={"reason": "serial"})
    )
    await asyncio.wait_for(entered.wait(), timeout=5)
    unban_task = asyncio.create_task(admin.post(f"/api/v1/admin/users/{bob_id}/unban"))
    await asyncio.sleep(0.05)
    assert not unban_task.done()

    release.set()
    ban_resp, unban_resp = await asyncio.gather(ban_task, unban_task)
    assert ban_resp.status_code == 200, ban_resp.text
    assert unban_resp.status_code == 200, unban_resp.text

    async with SessionLocal() as db:
        game1 = await db.get(Game, uuid.UUID(game1_id))
        bob_user = await db.get(User, bob_id)
    assert game1 is not None
    alice_color = "white" if game1.white_id == alice_id else "black"
    assert game1.status == "finished"
    assert game1.end_reason == "resign"
    assert game1.result == alice_color
    assert bob_user is not None and bob_user.is_banned is False
    elo_after_ban = bob_user.elo
    assert elo_after_ban < 1200

    login_resp = await bob.post(
        "/api/v1/auth/login", json={"login": "bob", "password": "password123"}
    )
    assert login_resp.status_code == 200, login_resp.text

    game2_id = await start_game(alice, bob, rng)
    async with SessionLocal() as db:
        game2 = await db.get(Game, uuid.UUID(game2_id))
        active_bob = await db.get(ActivePlayer, bob_id)
        bob_user2 = await db.get(User, bob_id)
    assert game2 is not None and game2.status == "active"
    assert active_bob is not None and active_bob.game_id == uuid.UUID(game2_id)
    assert bob_user2 is not None and bob_user2.elo == elo_after_ban


async def _age_sessions(user_id: int, seconds: int = 120) -> datetime:
    stale_at = datetime.now(UTC) - timedelta(seconds=seconds)
    async with SessionLocal() as db:
        async with db.begin():
            await db.execute(
                update(SessionModel)
                .where(SessionModel.user_id == user_id)
                .values(last_seen_at=stale_at)
            )
    return stale_at


async def test_ban_concurrent_with_stale_session_no_deadlock(
    alice, bob, admin, monkeypatch
) -> None:
    bob_id = await _user_id("bob")

    # 1. Обычный запрос после паузы > 60 с по-прежнему обновляет last_seen_at после коммита.
    stale_at = await _age_sessions(bob_id, 120)
    me_resp = await bob.get("/api/v1/me")
    assert me_resp.status_code == 200, me_resp.text
    async with SessionLocal() as db:
        latest_seen = await db.scalar(
            select(SessionModel.last_seen_at)
            .where(SessionModel.user_id == bob_id, SessionModel.revoked_at.is_(None))
            .order_by(SessionModel.id.desc())
            .limit(1)
        )
    assert latest_seen is not None and latest_seen > stale_at

    # 2. Детерминированная гонка: приём инвайта при протухшем last_seen_at + параллельный бан.
    await _age_sessions(bob_id, 120)
    inv = await alice.post("/api/v1/invites", json={"time_control": "3+2"})
    assert inv.status_code == 200, inv.text
    code = inv.json()["code"]

    orig_game_lifecycle = games_service.lock_user_lifecycle
    orig_revoke_all = admin_users_service.revoke_all
    invite_at_lifecycle = asyncio.Event()
    release_invite = asyncio.Event()
    gated = False

    async def wrapped_game_lifecycle(db, user_id):
        nonlocal gated
        if user_id == bob_id and not gated:
            gated = True
            invite_at_lifecycle.set()
            await release_invite.wait()
        return await orig_game_lifecycle(db, user_id)

    async def wrapped_revoke_all(db, user_id, except_session_id=None):
        if user_id == bob_id:
            await asyncio.wait_for(invite_at_lifecycle.wait(), timeout=5)
            release_invite.set()
            await asyncio.sleep(0.05)
        return await orig_revoke_all(db, user_id, except_session_id=except_session_id)

    monkeypatch.setattr(games_service, "lock_user_lifecycle", wrapped_game_lifecycle)
    monkeypatch.setattr(admin_users_service, "revoke_all", wrapped_revoke_all)

    accept_task = asyncio.create_task(bob.post(f"/api/v1/invites/{code}/accept"))
    await asyncio.wait_for(invite_at_lifecycle.wait(), timeout=5)
    ban_task = asyncio.create_task(
        admin.post(f"/api/v1/admin/users/{bob_id}/ban", json={"reason": "deadlock-test"})
    )
    ban_resp, accept_resp = await asyncio.gather(ban_task, accept_task)
    assert ban_resp.status_code == 200, ban_resp.text
    assert accept_resp.status_code == 403, accept_resp.text

    async with SessionLocal() as db:
        bob_user = await db.get(User, bob_id)
        active = await db.get(ActivePlayer, bob_id)
    assert bob_user is not None and bob_user.is_banned is True
    assert active is None

    # 3. Разбан, повторный вход и гонка бана с созданием лота при протухшем last_seen_at.
    monkeypatch.undo()
    unban_resp = await admin.post(f"/api/v1/admin/users/{bob_id}/unban")
    assert unban_resp.status_code == 200, unban_resp.text
    login_resp = await bob.post(
        "/api/v1/auth/login", json={"login": "bob", "password": "password123"}
    )
    assert login_resp.status_code == 200, login_resp.text

    ids = await give_items("bob", ["genesis-wp"])
    await _age_sessions(bob_id, 120)

    ban_resp2, listing_resp = await asyncio.gather(
        admin.post(f"/api/v1/admin/users/{bob_id}/ban", json={"reason": "listing-race"}),
        bob.post("/api/v1/market/listings", json={"item_id": ids[0], "price": 50}),
    )
    assert ban_resp2.status_code == 200, ban_resp2.text
    assert listing_resp.status_code in (201, 403), listing_resp.text

    async with SessionLocal() as db:
        bob_user2 = await db.get(User, bob_id)
        active_listings = (
            await db.scalars(
                select(MarketListing).where(
                    MarketListing.seller_id == bob_id, MarketListing.status == "active"
                )
            )
        ).all()
    assert bob_user2 is not None and bob_user2.is_banned is True
    assert active_listings == []


async def test_stale_ban_dequeue_does_not_cancel_post_unban_search(
    alice, bob, admin, monkeypatch
) -> None:
    bob_id = await _user_id("bob")

    q1 = await bob.post(
        "/api/v1/matchmaking/queue", json={"time_control": "3+2", "mode": "dep"}
    )
    assert q1.status_code == 202, q1.text

    captured_hooks = []

    def capture_after_commit(db, fn):
        captured_hooks.append(fn)

    monkeypatch.setattr(admin_users_service, "after_commit", capture_after_commit)

    ban_resp = await admin.post(
        f"/api/v1/admin/users/{bob_id}/ban", json={"reason": "stale-dequeue"}
    )
    assert ban_resp.status_code == 200, ban_resp.text
    assert len(captured_hooks) == 1

    monkeypatch.undo()
    # Быстрый разбан до выполнения отложенного _dequeue: сам unban_user обязан
    # очистить старую очередь под lock_user_lifecycle, чтобы Боб не попал в матч без входа.
    unban_resp = await admin.post(f"/api/v1/admin/users/{bob_id}/unban")
    assert unban_resp.status_code == 200, unban_resp.text
    assert await redis_client.get(f"mm:user:{bob_id}") is None
    assert await redis_client.lrange("mm:queue:3+2", 0, -1) == []

    q_alice = await alice.post(
        "/api/v1/matchmaking/queue", json={"time_control": "3+2", "mode": "dep"}
    )
    assert q_alice.status_code == 202, q_alice.text
    await matchmaking.tick(clock_module.now())
    async with SessionLocal() as db:
        assert await db.get(ActivePlayer, bob_id) is None
    await alice.delete("/api/v1/matchmaking/queue")

    login_resp = await bob.post(
        "/api/v1/auth/login", json={"login": "bob", "password": "password123"}
    )
    assert login_resp.status_code == 200, login_resp.text

    q2 = await bob.post(
        "/api/v1/matchmaking/queue", json={"time_control": "5+0", "mode": "classic"}
    )
    assert q2.status_code == 202, q2.text

    # Запускаем запоздавший after_commit-хук от старого бана.
    await captured_hooks[0]()

    assert await redis_client.get(f"mm:user:{bob_id}") == "classic:5+0"
    status_resp = await bob.get("/api/v1/matchmaking/status")
    assert status_resp.status_code == 200, status_resp.text
    assert status_resp.json() == {
        "status": "queued",
        "time_control": "5+0",
        "game_id": None,
        "mode": "classic",
    }


async def test_settings_reject_json_booleans(admin) -> None:
    resp = await admin.put("/api/v1/admin/settings/starting_balance", json={"value": True})
    assert resp.status_code == 422, resp.text
    resp = await admin.put("/api/v1/admin/settings/game_win_reward", json={"value": False})
    assert resp.status_code == 422, resp.text
    resp = await admin.put("/api/v1/admin/settings/dep_multiplier", json={"value": True})
    assert resp.status_code == 422, resp.text
    resp = await admin.put("/api/v1/admin/settings/dep_multiplier", json={"value": 1})
    assert resp.status_code == 200, resp.text
    assert resp.json()["value"] == 1


async def test_admin_users_search_escapes_like(admin) -> None:
    async with SessionLocal() as db:
        async with db.begin():
            db.add_all([
                User(login="abc_1", email="abc1@example.com", password_hash=hash_password("password123")),
                User(login="abcX1", email="abcx1@example.com", password_hash=hash_password("password123")),
            ])
    resp = await admin.get("/api/v1/admin/users?q=abc_1")
    assert resp.status_code == 200, resp.text
    logins = [u["login"] for u in resp.json()["items"]]
    assert logins == ["abc_1"]


async def test_admin_rejects_nul_byte_in_text_fields(alice, admin) -> None:
    alice_id = await _user_id("alice")
    r_ban = await admin.post(
        f"/api/v1/admin/users/{alice_id}/ban", json={"reason": "bad\x00reason"}
    )
    assert r_ban.status_code == 422, r_ban.text
    r_bal = await admin.post(
        f"/api/v1/admin/users/{alice_id}/balance",
        json={"delta": 10, "comment": "bad\x00comment"},
    )
    assert r_bal.status_code == 422, r_bal.text
    r_cancel = await admin.post(
        "/api/v1/admin/market/listings/999999/cancel",
        json={"reason": "bad\x00cancel"},
    )
    assert r_cancel.status_code == 422, r_cancel.text


async def test_unban_audit_idempotent_and_returns_active_game_id(alice, bob, admin, rng) -> None:
    alice_id = await _user_id("alice")
    # Лишний unban для незабаненного пользователя не пишет запись в admin_audit.
    r0 = await admin.post(f"/api/v1/admin/users/{alice_id}/unban")
    assert r0.status_code == 200, r0.text
    async with SessionLocal() as db:
        audits = (
            await db.scalars(
                select(AdminAudit).where(
                    AdminAudit.action == "user.unban",
                    AdminAudit.target == f"user:{alice_id}",
                )
            )
        ).all()
    assert audits == []

    # Бан -> партия уже активна -> unban возвращает active_game_id и пишет ровно 1 запись.
    game_id = await start_game(alice, bob, rng)
    async with SessionLocal() as db:
        async with db.begin():
            u = await db.get(User, alice_id)
            assert u is not None
            u.is_banned = True

    r1 = await admin.post(f"/api/v1/admin/users/{alice_id}/unban")
    assert r1.status_code == 200, r1.text
    assert r1.json()["active_game_id"] == game_id

    r2 = await admin.post(f"/api/v1/admin/users/{alice_id}/unban")
    assert r2.status_code == 200, r2.text
    assert r2.json()["active_game_id"] == game_id

    async with SessionLocal() as db:
        audits = (
            await db.scalars(
                select(AdminAudit).where(
                    AdminAudit.action == "user.unban",
                    AdminAudit.target == f"user:{alice_id}",
                )
            )
        ).all()
    assert len(audits) == 1
