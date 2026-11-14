import uuid
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select

import app.core.clock as clock
from app.db import SessionLocal
from app.models import ActivePlayer, Game, GameEvent, Invite, Roll, User
from app.redis import redis_client
from app.services import matchmaking
from tests.conftest import FixedRng


def _queue_key(tc: str, mode: str = "dep") -> str:
    if mode == "classic":
        return f"mm:queue:classic:{tc}"
    return f"mm:queue:{tc}"


def _user_key(user_id: int) -> str:
    return f"mm:user:{user_id}"


async def _get_user_id(login: str) -> int:
    async with SessionLocal() as db:
        return await db.scalar(select(User.id).where(User.login == login))


async def start_classic_game(
    alice_client: AsyncClient,
    bob_client: AsyncClient,
    rng: FixedRng,
    tc: str = "3+2",
) -> str:
    """Helper creating a classic game with Alice as white and Bob as black."""
    rng.values = [0.0]
    resp = await alice_client.post(
        "/api/v1/invites", json={"time_control": tc, "mode": "classic"}
    )
    assert resp.status_code == 200, resp.text
    code = resp.json()["code"]
    resp_acc = await bob_client.post(f"/api/v1/invites/{code}/accept")
    assert resp_acc.status_code == 200, resp_acc.text
    return resp_acc.json()["game_id"]


@pytest.mark.asyncio
async def test_classic_mode_api_defaults_and_validation(
    alice: AsyncClient,
) -> None:
    """Verify default mode="dep" and rejection of invalid mode in invites & queue."""
    # 1. Invite default mode is "dep"
    resp = await alice.post("/api/v1/invites", json={"time_control": "3+2"})
    assert resp.status_code == 200, resp.text
    code = resp.json()["code"]
    async with SessionLocal() as db:
        invite = await db.scalar(select(Invite).where(Invite.code == code))
        assert invite is not None
        assert invite.mode == "dep"
    await alice.delete(f"/api/v1/invites/{code}")

    # 2. Invite explicit classic mode
    resp = await alice.post(
        "/api/v1/invites", json={"time_control": "3+2", "mode": "classic"}
    )
    assert resp.status_code == 200, resp.text
    code_classic = resp.json()["code"]
    async with SessionLocal() as db:
        invite_c = await db.scalar(select(Invite).where(Invite.code == code_classic))
        assert invite_c is not None
        assert invite_c.mode == "classic"
    await alice.delete(f"/api/v1/invites/{code_classic}")

    # 3. Invite invalid mode -> rejected
    resp_inv = await alice.post(
        "/api/v1/invites", json={"time_control": "3+2", "mode": "speed_chess"}
    )
    assert resp_inv.status_code in (400, 422), resp_inv.text

    # 4. Matchmaking default mode is "dep"
    resp_q_def = await alice.post(
        "/api/v1/matchmaking/queue", json={"time_control": "3+2"}
    )
    assert resp_q_def.status_code == 202, resp_q_def.text
    status_def = (await alice.get("/api/v1/matchmaking/status")).json()
    assert status_def["status"] == "queued"
    assert status_def.get("mode") == "dep"
    await alice.delete("/api/v1/matchmaking/queue")

    # 5. Matchmaking explicit classic mode
    resp_q_classic = await alice.post(
        "/api/v1/matchmaking/queue", json={"time_control": "3+2", "mode": "classic"}
    )
    assert resp_q_classic.status_code == 202, resp_q_classic.text
    status_classic = (await alice.get("/api/v1/matchmaking/status")).json()
    assert status_classic["status"] == "queued"
    assert status_classic.get("mode") == "classic"
    await alice.delete("/api/v1/matchmaking/queue")

    # 6. Matchmaking invalid mode -> rejected
    resp_q_inv = await alice.post(
        "/api/v1/matchmaking/queue", json={"time_control": "3+2", "mode": "custom_mode"}
    )
    assert resp_q_inv.status_code in (400, 422), resp_q_inv.text


@pytest.mark.asyncio
async def test_classic_invite_creates_game_with_saved_loadout_snapshot(
    alice: AsyncClient, bob: AsyncClient, rng: FixedRng
) -> None:
    """Verify classic invite creates game, mode=classic, and cosmetic loadout snapshot is preserved."""
    game_id = await start_classic_game(alice, bob, rng, "3+2")

    # Check Game row in database
    async with SessionLocal() as db:
        game = await db.get(Game, uuid.UUID(game_id))
        assert game is not None
        assert game.mode == "classic"
        assert game.time_control == "3+2"
        # Cosmetic loadouts must be snapshotted and non-empty even in classic
        assert game.white_loadout is not None
        assert len(game.white_loadout) > 0
        assert game.black_loadout is not None
        assert len(game.black_loadout) > 0

    # Check API representation for both players
    for client, expected_color in ((alice, "white"), (bob, "black")):
        resp = await client.get(f"/api/v1/games/{game_id}")
        assert resp.status_code == 200, resp.text
        state = resp.json()
        assert state["id"] == game_id
        assert state["mode"] == "classic"
        assert state["you"] == expected_color
        assert state["deps"]["limit"] == 0
        assert state["deps"]["white_used"] == 0
        assert state["deps"]["black_used"] == 0
        # Loadouts present in players info
        assert len(state["players"]["white"]["loadout"]) > 0
        assert len(state["players"]["black"]["loadout"]) > 0


@pytest.mark.asyncio
async def test_classic_game_legal_moves(
    alice: AsyncClient, bob: AsyncClient, rng: FixedRng
) -> None:
    """Verify normal chess moves, versioning, turn alternation, and illegal move checks in classic mode."""
    game_id = await start_classic_game(alice, bob, rng, "3+2")
    url = f"/api/v1/games/{game_id}/move"

    # Alice legal move e2e4
    resp = await alice.post(url, json={"uci": "e2e4"})
    assert resp.status_code == 200, resp.text
    state1 = resp.json()
    assert state1["version"] == 1
    assert state1["ply"] == 1
    assert state1["turn"] == "black"
    assert state1["last_action"]["uci"] == "e2e4"
    assert state1["mode"] == "classic"

    # Alice cannot move on Bob's turn
    resp_again = await alice.post(url, json={"uci": "d2d4"})
    assert resp_again.status_code == 400
    assert resp_again.json()["error"]["code"] == "NOT_YOUR_TURN"

    # Bob legal move e7e5
    resp_bob = await bob.post(url, json={"uci": "e7e5"})
    assert resp_bob.status_code == 200, resp_bob.text
    state2 = resp_bob.json()
    assert state2["version"] == 2
    assert state2["ply"] == 2
    assert state2["turn"] == "white"
    assert state2["last_action"]["uci"] == "e7e5"
    assert state2["mode"] == "classic"

    # Alice illegal move
    resp_ill = await alice.post(url, json={"uci": "e1e8"})
    assert resp_ill.status_code == 400
    assert resp_ill.json()["error"]["code"] == "ILLEGAL_MOVE"


@pytest.mark.asyncio
async def test_classic_dep_options_and_disabled_post_dep(
    alice: AsyncClient, bob: AsyncClient, rng: FixedRng
) -> None:
    """Verify dep-options exact contract and POST dep returning 400 DEP_DISABLED without side effects."""
    game_id = await start_classic_game(alice, bob, rng, "3+2")

    # 1. dep-options exact contract for both active and inactive turn
    resp_opt_alice = await alice.get(f"/api/v1/games/{game_id}/dep-options")
    assert resp_opt_alice.status_code == 200, resp_opt_alice.text
    assert resp_opt_alice.json() == {
        "available": False,
        "unavailable_reason": "DEP_DISABLED",
        "deps_left": 0,
        "pieces": [],
    }

    resp_opt_bob = await bob.get(f"/api/v1/games/{game_id}/dep-options")
    assert resp_opt_bob.status_code == 200, resp_opt_bob.text
    assert resp_opt_bob.json() == {
        "available": False,
        "unavailable_reason": "DEP_DISABLED",
        "deps_left": 0,
        "pieces": [],
    }

    # Record state before dep attempt
    gid = uuid.UUID(game_id)
    async with SessionLocal() as db:
        g_before = await db.get(Game, gid)
        fen_before = g_before.fen
        ver_before = g_before.version

    # 2. POST dep must return 400 DEP_DISABLED before RNG/Roll/GameEvent/pause
    resp_dep = await alice.post(
        f"/api/v1/games/{game_id}/dep", json={"square": "e2", "target": "N"}
    )
    assert resp_dep.status_code == 400, resp_dep.text
    assert resp_dep.json()["error"]["code"] == "DEP_DISABLED"

    # Opponent attempt also returns DEP_DISABLED
    resp_dep_bob = await bob.post(
        f"/api/v1/games/{game_id}/dep", json={"square": "e7", "target": "N"}
    )
    assert resp_dep_bob.status_code == 400, resp_dep_bob.text
    assert resp_dep_bob.json()["error"]["code"] == "DEP_DISABLED"

    # 3. Assert DB state was NOT modified: version, FEN, dep counts, Roll, GameEvent
    async with SessionLocal() as db:
        g_after = await db.get(Game, gid)
        assert g_after.version == ver_before
        assert g_after.fen == fen_before
        assert g_after.white_deps == 0
        assert g_after.black_deps == 0
        assert g_after.dep_used_this_turn is False

        # No Roll record created for this game
        roll_count = await db.scalar(
            select(func.count()).select_from(Roll).where(Roll.ref == str(gid))
        )
        assert roll_count == 0

        # No GameEvent record created for dep
        event_count = await db.scalar(
            select(func.count())
            .select_from(GameEvent)
            .where(GameEvent.game_id == gid, GameEvent.kind == "dep")
        )
        assert event_count == 0


@pytest.mark.asyncio
async def test_classic_rematch_inherits_mode(
    alice: AsyncClient, bob: AsyncClient, rng: FixedRng
) -> None:
    """Verify rematch of a classic game inherits mode="classic"."""
    game_id = await start_classic_game(alice, bob, rng, "3+2")

    # Bob resigns -> game finishes
    resp_resign = await bob.post(f"/api/v1/games/{game_id}/resign")
    assert resp_resign.status_code == 200, resp_resign.text
    state = resp_resign.json()
    assert state["status"] == "finished"
    assert state["mode"] == "classic"

    # Alice requests rematch
    resp_rematch = await alice.post(f"/api/v1/games/{game_id}/rematch")
    assert resp_rematch.status_code == 200, resp_rematch.text
    rematch_code = resp_rematch.json()["code"]

    # Rematch invite in DB must inherit mode="classic"
    async with SessionLocal() as db:
        invite = await db.scalar(select(Invite).where(Invite.code == rematch_code))
        assert invite is not None
        assert invite.mode == "classic"
        assert invite.source_game_id == uuid.UUID(game_id)

    # Bob accepts rematch
    resp_accept = await bob.post(f"/api/v1/invites/{rematch_code}/accept")
    assert resp_accept.status_code == 200, resp_accept.text
    new_game_id = resp_accept.json()["game_id"]

    # New game must be classic
    async with SessionLocal() as db:
        new_game = await db.get(Game, uuid.UUID(new_game_id))
        assert new_game is not None
        assert new_game.mode == "classic"

    new_state = (await alice.get(f"/api/v1/games/{new_game_id}")).json()
    assert new_state["mode"] == "classic"
    assert new_state["deps"]["limit"] == 0


@pytest.mark.asyncio
async def test_matchmaking_queues_mode_and_tc_isolated(
    alice: AsyncClient, bob: AsyncClient, carol: AsyncClient
) -> None:
    """Verify queues with different modes are isolated: classic pair matches, dep player remains."""
    # Alice queues classic 3+2
    resp_a = await alice.post(
        "/api/v1/matchmaking/queue", json={"time_control": "3+2", "mode": "classic"}
    )
    assert resp_a.status_code == 202, resp_a.text

    # Bob queues dep 3+2
    resp_b = await bob.post(
        "/api/v1/matchmaking/queue", json={"time_control": "3+2", "mode": "dep"}
    )
    assert resp_b.status_code == 202, resp_b.text

    # Carol queues classic 3+2
    resp_c = await carol.post(
        "/api/v1/matchmaking/queue", json={"time_control": "3+2", "mode": "classic"}
    )
    assert resp_c.status_code == 202, resp_c.text

    # Run matchmaking tick
    await matchmaking.tick(clock.now())

    # Alice and Carol must be matched in a classic game
    st_a = (await alice.get("/api/v1/matchmaking/status")).json()
    st_c = (await carol.get("/api/v1/matchmaking/status")).json()
    assert st_a["status"] == "matched", st_a
    assert st_c["status"] == "matched", st_c
    assert st_a["game_id"] is not None
    assert st_a["game_id"] == st_c["game_id"]
    assert st_a.get("mode") == "classic"
    assert st_c.get("mode") == "classic"

    # Bob (the dep player) MUST remain queued in dep queue!
    st_b = (await bob.get("/api/v1/matchmaking/status")).json()
    assert st_b["status"] == "queued", st_b
    assert st_b.get("mode") == "dep"
    assert st_b["time_control"] == "3+2"
    assert st_b["game_id"] is None

    # Cleanup Bob's queue
    await bob.delete("/api/v1/matchmaking/queue")


@pytest.mark.asyncio
async def test_matchmaking_heartbeat_conflict_and_cancel(alice: AsyncClient) -> None:
    """Verify heartbeat repeat, QUEUE_CONFLICT on changing parameters without breaking old queue, and dequeue."""
    # 1. Enqueue classic 3+2
    resp = await alice.post(
        "/api/v1/matchmaking/queue", json={"time_control": "3+2", "mode": "classic"}
    )
    assert resp.status_code == 202, resp.text

    st = (await alice.get("/api/v1/matchmaking/status")).json()
    assert st["status"] == "queued"
    assert st.get("mode") == "classic"
    assert st["time_control"] == "3+2"

    # 2. Heartbeat repeat with identical parameters -> 202, still queued with same parameters
    resp_hb = await alice.post(
        "/api/v1/matchmaking/queue", json={"time_control": "3+2", "mode": "classic"}
    )
    assert resp_hb.status_code == 202, resp_hb.text

    # 3. Parameter change attempt (different mode: dep) -> QUEUE_CONFLICT (or 409)
    resp_conflict_mode = await alice.post(
        "/api/v1/matchmaking/queue", json={"time_control": "3+2", "mode": "dep"}
    )
    assert resp_conflict_mode.status_code in (400, 409), resp_conflict_mode.text
    if resp_conflict_mode.status_code in (400, 409) and "error" in resp_conflict_mode.json():
        assert resp_conflict_mode.json()["error"]["code"] == "QUEUE_CONFLICT"

    # Parameter change attempt (different tc: 5+0) -> QUEUE_CONFLICT (or 409)
    resp_conflict_tc = await alice.post(
        "/api/v1/matchmaking/queue", json={"time_control": "5+0", "mode": "classic"}
    )
    assert resp_conflict_tc.status_code in (400, 409), resp_conflict_tc.text
    if resp_conflict_tc.status_code in (400, 409) and "error" in resp_conflict_tc.json():
        assert resp_conflict_tc.json()["error"]["code"] == "QUEUE_CONFLICT"

    # CRITICAL: QUEUE_CONFLICT must NOT break the original queue!
    st_after_conflict = (await alice.get("/api/v1/matchmaking/status")).json()
    assert st_after_conflict["status"] == "queued"
    assert st_after_conflict.get("mode") == "classic"
    assert st_after_conflict["time_control"] == "3+2"
    assert st_after_conflict["game_id"] is None

    # 4. Dequeue
    resp_del = await alice.delete("/api/v1/matchmaking/queue")
    assert resp_del.status_code == 204

    # Status must be idle with null mode
    st_idle = (await alice.get("/api/v1/matchmaking/status")).json()
    assert st_idle["status"] == "idle"
    assert st_idle.get("mode") is None
    assert st_idle.get("time_control") is None
    assert st_idle.get("game_id") is None
