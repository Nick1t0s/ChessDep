import asyncio
import uuid
from datetime import UTC, datetime

from sqlalchemy import select

from app.core import clock as clock_module
from app.db import SessionLocal
from app.models import AdminAudit, Game, GameEvent, Invite, Ledger, MarketListing, Setting, User
from app.models.social import InviteDelivery, Notification
from app.redis import redis_client
from app.services import matchmaking
from app.worker import rebuild_deadlines, tick_clocks
from tests.conftest import give_items, set_balance, start_game


async def _make_friends(alice, bob) -> tuple[int, int]:
    bob_id = (await bob.get("/api/v1/me")).json()["id"]
    alice_id = (await alice.get("/api/v1/me")).json()["id"]
    resp = await alice.post("/api/v1/friends/requests", json={"login": "bob"})
    assert resp.status_code == 200, resp.text
    resp = await bob.post(f"/api/v1/friends/requests/{alice_id}/accept")
    assert resp.status_code == 200, resp.text
    return alice_id, bob_id


async def test_send_invite_int64_max_returns_404_not_500(alice) -> None:
    inv = await alice.post("/api/v1/invites", json={"time_control": "3+2", "mode": "dep"})
    assert inv.status_code == 200, inv.text
    code = inv.json()["code"]

    resp_existing = await alice.post(
        f"/api/v1/invites/{code}/send",
        json={"friend_id": 9_223_372_036_854_775_807},
    )
    assert resp_existing.status_code == 404, resp_existing.text
    assert resp_existing.json()["error"]["code"] == "USER_NOT_FOUND"

    resp_missing = await alice.post(
        "/api/v1/invites/nonexistentcode/send",
        json={"friend_id": 9_223_372_036_854_775_807},
    )
    assert resp_missing.status_code == 404, resp_missing.text
    assert resp_missing.json()["error"]["code"] == "INVITE_NOT_FOUND"


async def test_cancel_public_invite_and_block_user_no_deadlock(alice, bob) -> None:
    for _ in range(10):
        await _make_friends(alice, bob)
        inv = await alice.post("/api/v1/invites", json={"time_control": "3+2", "mode": "dep"})
        assert inv.status_code == 200, inv.text
        code = inv.json()["code"]
        bob_id = (await bob.get("/api/v1/me")).json()["id"]
        sent = await alice.post(f"/api/v1/invites/{code}/send", json={"friend_id": bob_id})
        assert sent.status_code == 200, sent.text

        del_res, blk_res = await asyncio.gather(
            alice.delete(f"/api/v1/invites/{code}"),
            bob.post("/api/v1/me/blocks", json={"login": "alice"}),
        )
        assert del_res.status_code in (204, 404), del_res.text
        assert blk_res.status_code in (200, 201, 204), blk_res.text

        # cleanup block for next iteration
        alice_id = (await alice.get("/api/v1/me")).json()["id"]
        unb = await bob.delete(f"/api/v1/me/blocks/{alice_id}")
        assert unb.status_code in (200, 204), unb.text


async def test_matchmaking_skips_blocked_pair(alice, bob) -> None:
    blk = await alice.post("/api/v1/me/blocks", json={"login": "bob"})
    assert blk.status_code in (200, 201, 204), blk.text

    r1 = await alice.post("/api/v1/matchmaking/queue", json={"time_control": "3+2", "mode": "dep"})
    r2 = await bob.post("/api/v1/matchmaking/queue", json={"time_control": "3+2", "mode": "dep"})
    assert r1.status_code == 202, r1.text
    assert r2.status_code == 202, r2.text

    await matchmaking.tick(clock_module.now())

    s1 = (await alice.get("/api/v1/matchmaking/status")).json()
    s2 = (await bob.get("/api/v1/matchmaking/status")).json()
    assert s1["status"] == "queued"
    assert s2["status"] == "queued"


async def test_matchmaking_matches_non_blocked_behind_blocked(alice, bob, carol) -> None:
    blk = await alice.post("/api/v1/me/blocks", json={"login": "bob"})
    assert blk.status_code in (200, 201, 204), blk.text

    for cli in (alice, bob, carol):
        r = await cli.post("/api/v1/matchmaking/queue", json={"time_control": "3+2", "mode": "dep"})
        assert r.status_code == 202, r.text

    await matchmaking.tick(clock_module.now())

    sa = (await alice.get("/api/v1/matchmaking/status")).json()
    sb = (await bob.get("/api/v1/matchmaking/status")).json()
    sc = (await carol.get("/api/v1/matchmaking/status")).json()
    assert sa["status"] == "matched"
    assert sc["status"] == "matched"
    assert sa["game_id"] == sc["game_id"]
    assert sb["status"] == "queued"


async def test_logout_dequeues_from_matchmaking(alice, bob, client) -> None:
    alice_id = (await alice.get("/api/v1/me")).json()["id"]
    # Вторая активная сессия на другом устройстве не должна мешать снятию с очереди при logout.
    second_login = await client.post(
        "/api/v1/auth/login",
        json={"login": "alice", "password": "password123"},
    )
    assert second_login.status_code == 200, second_login.text

    r1 = await alice.post("/api/v1/matchmaking/queue", json={"time_control": "3+2", "mode": "dep"})
    assert r1.status_code == 202, r1.text

    out = await alice.post("/api/v1/auth/logout")
    assert out.status_code == 204, out.text
    assert await redis_client.exists(f"mm:user:{alice_id}") == 0

    r2 = await bob.post("/api/v1/matchmaking/queue", json={"time_control": "3+2", "mode": "dep"})
    assert r2.status_code == 202, r2.text

    await matchmaking.tick(clock_module.now())
    sb = (await bob.get("/api/v1/matchmaking/status")).json()
    assert sb["status"] == "queued"


async def test_rebuild_deadlines_recovers_expired_game(alice, bob, rng, frozen) -> None:
    game_id = await start_game(alice, bob, rng)
    await redis_client.delete("clock:deadlines")
    await redis_client.delete(f"clock:deadline_ver:{game_id}")

    frozen.advance(185)
    await rebuild_deadlines()
    await tick_clocks(clock_module.now())

    async with SessionLocal() as db:
        game = await db.get(Game, uuid.UUID(game_id))
    assert game.status == "finished"
    assert game.end_reason == "timeout"


async def test_ban_expires_invites_and_reads_notifications(alice, bob, admin, frozen) -> None:
    alice_id = (await alice.get("/api/v1/me")).json()["id"]
    bob_id = (await bob.get("/api/v1/me")).json()["id"]

    # friend request from alice -> bob
    req = await alice.post("/api/v1/friends/requests", json={"login": "bob"})
    assert req.status_code == 200, req.text

    # unread count for bob is 1
    assert (await bob.get("/api/v1/notifications/unread-count")).json()["count"] == 1

    # create invite from alice
    inv = await alice.post("/api/v1/invites", json={"time_control": "3+2", "mode": "dep"})
    assert inv.status_code == 200, inv.text
    code = inv.json()["code"]

    # ban alice
    ban = await admin.post(f"/api/v1/admin/users/{alice_id}/ban", json={"reason": "spam"})
    assert ban.status_code == 200, ban.text

    # bob's unread count dropped to 0
    assert (await bob.get("/api/v1/notifications/unread-count")).json()["count"] == 0

    # unban alice: invite must stay expired
    unban = await admin.post(f"/api/v1/admin/users/{alice_id}/unban")
    assert unban.status_code == 200, unban.text

    async with SessionLocal() as db:
        invite = await db.get(Invite, code)
        assert invite is not None
        assert invite.expires_at <= clock_module.now()

    accept = await bob.post(f"/api/v1/invites/{code}/accept")
    assert accept.status_code == 400, accept.text
    assert accept.json()["error"]["code"] == "INVITE_EXPIRED"


async def test_ban_declines_pending_invite_deliveries(alice, bob, admin) -> None:
    alice_id, bob_id = await _make_friends(alice, bob)
    inv = await alice.post("/api/v1/invites", json={"time_control": "3+2", "mode": "dep"})
    code = inv.json()["code"]
    sent = await alice.post(f"/api/v1/invites/{code}/send", json={"friend_id": bob_id})
    assert sent.status_code == 200, sent.text

    assert (await bob.get("/api/v1/notifications/unread-count")).json()["count"] >= 1

    ban = await admin.post(f"/api/v1/admin/users/{alice_id}/ban", json={"reason": "test"})
    assert ban.status_code == 200, ban.text

    async with SessionLocal() as db:
        deliv = await db.scalar(
            select(InviteDelivery).where(
                InviteDelivery.code == code, InviteDelivery.recipient_id == bob_id
            )
        )
        assert deliv is not None
        assert deliv.status == "declined"


async def test_resign_and_draw_accept_event_clocks_match_game_over(alice, bob, rng, frozen) -> None:
    # 1. Resign
    game_id = await start_game(alice, bob, rng)
    frozen.advance(3)
    res = await alice.post(f"/api/v1/games/{game_id}/resign", json={})
    assert res.status_code == 200, res.text

    async with SessionLocal() as db:
        events = list(
            (
                await db.scalars(
                    select(GameEvent)
                    .where(GameEvent.game_id == uuid.UUID(game_id))
                    .order_by(GameEvent.seq)
                )
            ).all()
        )
    resign_ev = [e for e in events if e.kind == "resign"][0]
    over_ev = [e for e in events if e.kind == "game_over"][0]
    assert resign_ev.white_ms == 177000
    assert resign_ev.white_ms == over_ev.white_ms
    assert resign_ev.black_ms == over_ev.black_ms

    # 2. Draw accept
    game_id2 = await start_game(alice, bob, rng)
    frozen.advance(2)
    off = await alice.post(f"/api/v1/games/{game_id2}/draw/offer", json={})
    assert off.status_code == 200, off.text
    frozen.advance(5)
    acc = await bob.post(f"/api/v1/games/{game_id2}/draw/accept", json={})
    assert acc.status_code == 200, acc.text

    async with SessionLocal() as db:
        events2 = list(
            (
                await db.scalars(
                    select(GameEvent)
                    .where(GameEvent.game_id == uuid.UUID(game_id2))
                    .order_by(GameEvent.seq)
                )
            ).all()
        )
    accept_ev = [e for e in events2 if e.kind == "draw_accept"][0]
    over_ev2 = [e for e in events2 if e.kind == "game_over"][0]
    assert accept_ev.white_ms == 173000
    assert accept_ev.white_ms == over_ev2.white_ms
    assert accept_ev.black_ms == over_ev2.black_ms


async def test_take_unseen_sales_marks_notification_read(alice, bob) -> None:
    ids = await give_items("alice", ["genesis-wp"])
    resp = await alice.post("/api/v1/market/listings", json={"item_id": ids[0], "price": 1000})
    assert resp.status_code == 201, resp.text
    listing_id = resp.json()["id"]
    await set_balance("bob", 5000)
    buy = await bob.post(f"/api/v1/market/listings/{listing_id}/buy")
    assert buy.status_code == 200, buy.text

    alice_id = (await alice.get("/api/v1/me")).json()["id"]
    async with SessionLocal() as db:
        notif_before = await db.scalar(
            select(Notification).where(
                Notification.user_id == alice_id,
                Notification.kind == "market_sale",
            )
        )
        assert notif_before is not None
        assert notif_before.read is False

    seen = await alice.get("/api/v1/me/sales/unseen")
    assert seen.status_code == 200, seen.text

    async with SessionLocal() as db:
        notif_after = await db.get(Notification, notif_before.id)
        assert notif_after.read is True


async def test_time_controls_rejects_unicode_and_leading_zeros(admin) -> None:
    r_dup = await admin.put(
        "/api/v1/admin/settings/time_controls",
        json={"value": ["3+2", "03+2"]},
    )
    assert r_dup.status_code in (400, 422), r_dup.text

    r_uni = await admin.put(
        "/api/v1/admin/settings/time_controls",
        json={"value": ["٣+٢"]},
    )
    assert r_uni.status_code in (400, 422), r_uni.text

    r_ok = await admin.put(
        "/api/v1/admin/settings/time_controls",
        json={"value": ["1+0", "3+2", "10+5"]},
    )
    assert r_ok.status_code == 200, r_ok.text


async def test_pagination_next_cursor_none_at_exact_limit(alice, bob, admin, rng, frozen) -> None:
    # /me/ledger: alice already has 1 signup_bonus entry -> limit=1 gives next_cursor=None
    ledger = await alice.get("/api/v1/me/ledger?limit=1")
    assert ledger.status_code == 200, ledger.text
    assert len(ledger.json()["items"]) == 1
    assert ledger.json()["next_cursor"] is None

    # /me/gifts: send 1 gift to bob
    ids = await give_items("alice", ["genesis-wp"])
    g = await alice.post("/api/v1/gifts", json={"item_id": ids[0], "to_login": "bob"})
    assert g.status_code in (200, 201), g.text
    gifts = await bob.get("/api/v1/me/gifts?direction=in&limit=1")
    assert gifts.status_code == 200, gifts.text
    assert len(gifts.json()["items"]) == 1
    assert gifts.json()["next_cursor"] is None

    # /me/games: play and resign 1 game
    game_id = await start_game(alice, bob, rng)
    await alice.post(f"/api/v1/games/{game_id}/resign", json={})
    games = await alice.get("/api/v1/me/games?limit=1")
    assert games.status_code == 200, games.text
    assert len(games.json()["items"]) == 1
    assert games.json()["next_before"] is None

    # /admin/rolls: give_items didn't create roll, let's do 1 dep or check count
    async with SessionLocal() as db:
        from app.models import Roll

        roll = Roll(
            user_id=(await alice.get("/api/v1/me")).json()["id"],
            kind="dep",
            ref=game_id,
            chance=0.5,
            roll_value=0.1,
            input={},
            outcome={},
            created_at=clock_module.now(),
        )
        db.add(roll)
        await db.commit()
    rolls = await admin.get("/api/v1/admin/rolls?limit=1")
    assert rolls.status_code == 200, rolls.text
    assert len(rolls.json()["items"]) == 1
    assert rolls.json()["next_cursor"] is None

    # /admin/market: 1 listing
    ids2 = await give_items("alice", ["genesis-wp"])
    lst = await alice.post("/api/v1/market/listings", json={"item_id": ids2[0], "price": 500})
    assert lst.status_code == 201, lst.text
    mkt = await admin.get("/api/v1/admin/market?limit=1")
    assert mkt.status_code == 200, mkt.text
    assert len(mkt.json()["items"]) == 1
    assert mkt.json()["next_cursor"] is None

    # /admin/audit: 1 audit entry via settings update
    await admin.put("/api/v1/admin/settings/trade_hold_hours", json={"value": 0})
    audit = await admin.get("/api/v1/admin/audit?limit=1")
    assert audit.status_code == 200, audit.text
    assert len(audit.json()["items"]) == 1
    assert audit.json()["next_cursor"] is None


async def test_games_history_tie_breaker_before_id(alice, bob, rng, frozen) -> None:
    g1 = await start_game(alice, bob, rng)
    await alice.post(f"/api/v1/games/{g1}/resign", json={})
    g2 = await start_game(alice, bob, rng)
    await alice.post(f"/api/v1/games/{g2}/resign", json={})

    # force identical finished_at
    same_ts = datetime(2026, 10, 21, 13, 0, tzinfo=UTC)
    async with SessionLocal() as db:
        async with db.begin():
            for gid in (g1, g2):
                game = await db.get(Game, uuid.UUID(gid))
                game.finished_at = same_ts

    page1 = (await alice.get("/api/v1/me/games?limit=1")).json()
    assert len(page1["items"]) == 1
    assert page1["next_before"] is not None
    first_id = page1["items"][0]["id"]

    page2_resp = await alice.get(
        "/api/v1/me/games",
        params={"limit": 1, "before": page1["next_before"], "before_id": first_id},
    )
    assert page2_resp.status_code == 200, page2_resp.text
    page2 = page2_resp.json()
    assert len(page2["items"]) == 1
    assert page2["items"][0]["id"] != first_id
    assert page2["next_before"] is None


async def test_abort_first_move_s_absent_from_settings() -> None:
    async with SessionLocal() as db:
        row = await db.get(Setting, "abort_first_move_s")
    assert row is None
