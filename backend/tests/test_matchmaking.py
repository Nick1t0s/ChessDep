import asyncio
import uuid

import pytest
from sqlalchemy import select

from app.api import matchmaking as api_matchmaking
from app.core import clock as clock_module
from app.db import SessionLocal
from app.models import ActivePlayer, Game, User
from app.redis import redis_client
from app.services import matchmaking
from app.services.game_clock import deadline
from app.worker import tick_clocks
from tests.conftest import anonymous, register


def _user_key(user_id: int) -> str:
    return f"mm:user:{user_id}"


def _ticket_key(user_id: int) -> str:
    return f"mm:ticket:{user_id}"


def _queue_key(tc: str) -> str:
    return f"mm:queue:{tc}"


async def _user_id(login: str) -> int:
    async with SessionLocal() as db:
        return await db.scalar(select(User.id).where(User.login == login))


async def test_queue_and_match(alice, bob) -> None:
    resp = await alice.post("/api/v1/matchmaking/queue", json={"time_control": "3+2"})
    assert resp.status_code == 202, resp.text
    assert resp.json()["status"] == "queued"
    resp = await bob.post("/api/v1/matchmaking/queue", json={"time_control": "3+2"})
    assert resp.status_code == 202, resp.text

    for client in (alice, bob):
        resp = await client.get("/api/v1/matchmaking/status")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "queued"
        assert data["time_control"] == "3+2"
        assert data["game_id"] is None

    alice_id, bob_id = await _user_id("alice"), await _user_id("bob")
    assert await redis_client.lindex(_queue_key("3+2"), 0) == str(alice_id)
    assert await redis_client.lindex(_queue_key("3+2"), 1) == str(bob_id)

    await matchmaking.tick(clock_module.now())

    game_ids = []
    for client in (alice, bob):
        resp = await client.get("/api/v1/matchmaking/status")
        data = resp.json()
        assert data["status"] == "matched", resp.text
        assert data["game_id"] is not None
        assert data["time_control"] == "3+2"
        game_ids.append(data["game_id"])
    assert game_ids[0] == game_ids[1]

    assert await redis_client.llen(_queue_key("3+2")) == 0
    for user_id in (alice_id, bob_id):
        assert await redis_client.get(_user_key(user_id)) is None

    async with SessionLocal() as db:
        active_count = len(
            (await db.scalars(select(ActivePlayer).where(ActivePlayer.game_id == uuid.UUID(game_ids[0])))).all()
        )
    assert active_count == 2


async def test_queue_errors(alice) -> None:
    resp = await alice.post("/api/v1/matchmaking/queue", json={"time_control": "1+0"})
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "INVALID_TIME_CONTROL"

    resp = await alice.post("/api/v1/matchmaking/queue", json={"time_control": "3+2"})
    assert resp.status_code == 202, resp.text
    alice_id = await _user_id("alice")
    assert await redis_client.llen(_queue_key("3+2")) == 1

    # Повторное подключение продлевает heartbeat и не дублирует запись.
    resp = await alice.post("/api/v1/matchmaking/queue", json={"time_control": "3+2"})
    assert resp.status_code == 202, resp.text
    assert await redis_client.llen(_queue_key("3+2")) == 1


async def test_stale_heartbeat_skipped(alice, bob) -> None:
    resp = await alice.post("/api/v1/matchmaking/queue", json={"time_control": "3+2"})
    assert resp.status_code == 202
    alice_id = await _user_id("alice")
    # Heartbeat истёк: mm:user-ключ пропал, а запись в очереди осталась.
    await redis_client.delete(_user_key(alice_id))

    resp = await bob.post("/api/v1/matchmaking/queue", json={"time_control": "3+2"})
    assert resp.status_code == 202

    await matchmaking.tick(clock_module.now())

    async with SessionLocal() as db:
        active_rows = (await db.scalars(select(ActivePlayer))).all()
    assert len(active_rows) == 0

    bob_id = await _user_id("bob")
    resp = await bob.get("/api/v1/matchmaking/status")
    assert resp.json()["status"] == "queued"
    assert await redis_client.lindex(_queue_key("3+2"), 0) == str(bob_id)


async def test_dequeue(alice) -> None:
    resp = await alice.post("/api/v1/matchmaking/queue", json={"time_control": "3+2"})
    assert resp.status_code == 202

    resp = await alice.delete("/api/v1/matchmaking/queue")
    assert resp.status_code == 204

    resp = await alice.get("/api/v1/matchmaking/status")
    assert resp.json()["status"] == "idle"
    assert await redis_client.llen(_queue_key("3+2")) == 0
    alice_id = await _user_id("alice")
    assert await redis_client.get(_user_key(alice_id)) is None


async def test_queue_from_different_time_controls_not_matched(alice, bob) -> None:
    resp = await alice.post("/api/v1/matchmaking/queue", json={"time_control": "3+2"})
    assert resp.status_code == 202
    resp = await bob.post("/api/v1/matchmaking/queue", json={"time_control": "5+0"})
    assert resp.status_code == 202

    await matchmaking.tick(clock_module.now())

    async with SessionLocal() as db:
        active_rows = (await db.scalars(select(ActivePlayer))).all()
    assert len(active_rows) == 0
    assert await redis_client.llen(_queue_key("3+2")) == 1
    assert await redis_client.llen(_queue_key("5+0")) == 1


async def test_already_in_game_pushed_back(alice, bob, client, rng) -> None:
    resp = await alice.post("/api/v1/matchmaking/queue", json={"time_control": "3+2"})
    assert resp.status_code == 202
    resp = await bob.post("/api/v1/matchmaking/queue", json={"time_control": "3+2"})
    assert resp.status_code == 202

    alice_id, bob_id = await _user_id("alice"), await _user_id("bob")

    resp = await register(client, "carol")
    assert resp.status_code == 201
    resp = await client.post("/api/v1/invites", json={"time_control": "3+2"})
    code = resp.json()["code"]
    resp = await alice.post(f"/api/v1/invites/{code}/accept")
    assert resp.status_code == 200, resp.text

    await matchmaking.tick(clock_module.now())

    async with SessionLocal() as db:
        active = await db.get(ActivePlayer, bob_id)
    assert active is None
    resp = await bob.get("/api/v1/matchmaking/status")
    assert resp.json()["status"] == "queued"

    # Alice уже в партии: её mm:user удалён, bob возвращён в начало очереди.
    assert await redis_client.get(_user_key(alice_id)) is None
    assert await redis_client.lindex(_queue_key("3+2"), 0) == str(bob_id)
    assert await redis_client.llen(_queue_key("3+2")) == 1


async def _queue_both(alice, bob) -> tuple[int, int]:
    for client in (alice, bob):
        resp = await client.post("/api/v1/matchmaking/queue", json={"time_control": "3+2"})
        assert resp.status_code == 202, resp.text
    return await _user_id("alice"), await _user_id("bob")


async def test_matched_game_has_deadline(alice, bob) -> None:
    await _queue_both(alice, bob)
    await matchmaking.tick(clock_module.now())

    game_id = (await alice.get("/api/v1/matchmaking/status")).json()["game_id"]
    async with SessionLocal() as db:
        game = await db.get(Game, uuid.UUID(game_id))
    assert game is not None
    score = await redis_client.zscore("clock:deadlines", game_id)
    assert score == clock_module.to_ms(deadline(game))


async def test_matched_game_times_out_without_moves(alice, bob, frozen) -> None:
    await _queue_both(alice, bob)
    await matchmaking.tick(clock_module.now())
    game_id = (await alice.get("/api/v1/matchmaking/status")).json()["game_id"]

    frozen.advance(181)
    await tick_clocks(clock_module.now())

    async with SessionLocal() as db:
        game = await db.get(Game, uuid.UUID(game_id))
    assert game.status == "finished"
    assert game.end_reason == "timeout"
    for client in (alice, bob):
        assert (await client.get("/api/v1/me/active-game")).json() == {"game_id": None}


async def test_requeue_when_missing_from_list(alice) -> None:
    resp = await alice.post("/api/v1/matchmaking/queue", json={"time_control": "3+2"})
    assert resp.status_code == 202
    alice_id = await _user_id("alice")

    await redis_client.lrem(_queue_key("3+2"), 0, str(alice_id))
    status = (await alice.get("/api/v1/matchmaking/status")).json()
    assert status["status"] == "queued"
    assert await redis_client.llen(_queue_key("3+2")) == 1

    await redis_client.lrem(_queue_key("3+2"), 0, str(alice_id))
    resp = await alice.post("/api/v1/matchmaking/queue", json={"time_control": "3+2"})
    assert resp.status_code == 202
    assert await redis_client.llen(_queue_key("3+2")) == 1


async def test_match_failure_requeues_both(alice, bob, monkeypatch) -> None:
    alice_id, bob_id = await _queue_both(alice, bob)

    async def broken_create_game(*args, **kwargs):
        raise RuntimeError("db is down")

    monkeypatch.setattr(matchmaking, "create_game", broken_create_game)
    with pytest.raises(RuntimeError):
        await matchmaking.tick(clock_module.now())

    assert await redis_client.lrange(_queue_key("3+2"), 0, -1) == [str(alice_id), str(bob_id)]


async def test_duplicate_queue_entry_does_not_loop_or_self_match(alice, frozen) -> None:
    alice_id = await _user_id("alice")
    resp = await alice.post("/api/v1/matchmaking/queue", json={"time_control": "3+2"})
    assert resp.status_code == 202

    # Симулируем истёкший mm:user, при этом старый элемент остался в списке, затем повторный enqueue.
    await redis_client.delete(_user_key(alice_id))
    resp = await alice.post("/api/v1/matchmaking/queue", json={"time_control": "3+2"})
    assert resp.status_code == 202
    assert await redis_client.lrange(_queue_key("3+2"), 0, -1) == [str(alice_id)]

    # Даже если в списке вручную оказался дубль, tick не падает и не зацикливается.
    await redis_client.rpush(_queue_key("3+2"), str(alice_id))
    await matchmaking.tick(clock_module.now())
    assert (await alice.get("/api/v1/me/active-game")).json() == {"game_id": None}
    assert await redis_client.lrange(_queue_key("3+2"), 0, -1) == [str(alice_id)]


async def test_banned_user_evicted_from_matchmaking_queue(alice, bob, admin) -> None:
    alice_id, bob_id = await _queue_both(alice, bob)
    resp = await admin.post(f"/api/v1/admin/users/{bob_id}/ban", json={"reason": "test"})
    assert resp.status_code == 200

    # Возвращаем bob_id в Redis вручную (гонка ban_user vs tick).
    await redis_client.set(_user_key(bob_id), "3+2", ex=10)
    await redis_client.rpush(_queue_key("3+2"), str(bob_id))

    await matchmaking.tick(clock_module.now())
    assert await redis_client.get(_user_key(bob_id)) is None
    assert await redis_client.lrange(_queue_key("3+2"), 0, -1) == [str(alice_id)]


async def test_match_pair_skips_stale_ticket_after_ban_unban(alice, bob, admin) -> None:
    alice_id, bob_id = await _queue_both(alice, bob)
    q_key = _queue_key("3+2")
    a = await matchmaking._pop_live(q_key, "3+2", "dep")
    b = await matchmaking._pop_live(q_key, "3+2", "dep", exclude=a)
    assert a is not None and b is not None

    ban_resp = await admin.post(f"/api/v1/admin/users/{bob_id}/ban", json={"reason": "popped"})
    assert ban_resp.status_code == 200, ban_resp.text
    unban_resp = await admin.post(f"/api/v1/admin/users/{bob_id}/unban")
    assert unban_resp.status_code == 200, unban_resp.text

    await matchmaking._match_pair(a, b, "3+2", clock_module.now(), q_key, mode="dep")

    async with SessionLocal() as db:
        assert (await db.scalars(select(ActivePlayer))).all() == []
        assert (await db.scalars(select(Game))).all() == []
    assert await redis_client.lrange(q_key, 0, -1) == [str(alice_id)]
    assert await redis_client.get(_user_key(bob_id)) is None


async def test_match_pair_skips_cancelled_ticket(alice, bob) -> None:
    alice_id, bob_id = await _queue_both(alice, bob)
    q_key = _queue_key("3+2")
    a = await matchmaking._pop_live(q_key, "3+2", "dep")
    b = await matchmaking._pop_live(q_key, "3+2", "dep", exclude=a)
    assert a is not None and b is not None

    leave_resp = await bob.delete("/api/v1/matchmaking/queue")
    assert leave_resp.status_code == 204, leave_resp.text

    await matchmaking._match_pair(a, b, "3+2", clock_module.now(), q_key, mode="dep")

    async with SessionLocal() as db:
        assert (await db.scalars(select(ActivePlayer))).all() == []
        assert (await db.scalars(select(Game))).all() == []
    assert await redis_client.lrange(q_key, 0, -1) == [str(alice_id)]
    assert await redis_client.get(_user_key(bob_id)) is None


async def test_revoked_session_cannot_enqueue_or_dequeue_after_ban_unban(
    bob, admin, monkeypatch
) -> None:
    bob_id = await _user_id("bob")

    # 1. Начавшийся до бана POST /matchmaking/queue после разбана отклоняется 401.
    orig_service_lock = matchmaking.lock_user_lifecycle
    enq_paused = asyncio.Event()
    release_enq = asyncio.Event()
    gated_enq = False

    async def paused_enqueue_lock(db, user_id):
        nonlocal gated_enq
        if user_id == bob_id and not gated_enq:
            gated_enq = True
            enq_paused.set()
            await release_enq.wait()
        return await orig_service_lock(db, user_id)

    monkeypatch.setattr(matchmaking, "lock_user_lifecycle", paused_enqueue_lock)

    enq_task = asyncio.create_task(
        bob.post("/api/v1/matchmaking/queue", json={"time_control": "3+2"})
    )
    await asyncio.wait_for(enq_paused.wait(), timeout=5)

    assert (await admin.post(f"/api/v1/admin/users/{bob_id}/ban", json={"reason": "r1"})).status_code == 200
    assert (await admin.post(f"/api/v1/admin/users/{bob_id}/unban")).status_code == 200

    release_enq.set()
    enq_resp = await enq_task
    assert enq_resp.status_code == 401, enq_resp.text
    assert enq_resp.json()["error"]["code"] == "UNAUTHENTICATED"
    assert await redis_client.get(_user_key(bob_id)) is None
    assert await redis_client.get(_ticket_key(bob_id)) is None
    assert await redis_client.lrange(_queue_key("3+2"), 0, -1) == []

    # 2. Начавшийся до бана DELETE /matchmaking/queue после разбана не удаляет новый поиск.
    monkeypatch.undo()
    async with anonymous() as old_bob:
        login_old = await old_bob.post(
            "/api/v1/auth/login", json={"login": "bob", "password": "password123"}
        )
        assert login_old.status_code == 200, login_old.text

        orig_api_lock = api_matchmaking.lock_user_lifecycle
        del_paused = asyncio.Event()
        release_del = asyncio.Event()
        gated_del = False

        async def paused_leave_lock(db, user_id):
            nonlocal gated_del
            if user_id == bob_id and not gated_del:
                gated_del = True
                del_paused.set()
                await release_del.wait()
            return await orig_api_lock(db, user_id)

        monkeypatch.setattr(api_matchmaking, "lock_user_lifecycle", paused_leave_lock)

        del_task = asyncio.create_task(old_bob.delete("/api/v1/matchmaking/queue"))
        await asyncio.wait_for(del_paused.wait(), timeout=5)

        assert (await admin.post(f"/api/v1/admin/users/{bob_id}/ban", json={"reason": "r2"})).status_code == 200
        assert (await admin.post(f"/api/v1/admin/users/{bob_id}/unban")).status_code == 200
        monkeypatch.undo()

        login_new = await bob.post(
            "/api/v1/auth/login", json={"login": "bob", "password": "password123"}
        )
        assert login_new.status_code == 200, login_new.text
        new_q = await bob.post(
            "/api/v1/matchmaking/queue", json={"time_control": "5+0", "mode": "classic"}
        )
        assert new_q.status_code == 202, new_q.text

        release_del.set()
        del_resp = await del_task
        assert del_resp.status_code == 401, del_resp.text
        assert del_resp.json()["error"]["code"] == "UNAUTHENTICATED"

        assert await redis_client.get(_user_key(bob_id)) == "classic:5+0"
        status_resp = await bob.get("/api/v1/matchmaking/status")
        assert status_resp.status_code == 200, status_resp.text
        assert status_resp.json() == {
            "status": "queued",
            "time_control": "5+0",
            "game_id": None,
            "mode": "classic",
        }


async def test_cancel_and_reenqueue_preserves_fifo_with_ticket(
    alice, bob, carol, monkeypatch
) -> None:
    alice_id, bob_id = await _queue_both(alice, bob)
    carol_resp = await carol.post("/api/v1/matchmaking/queue", json={"time_control": "3+2"})
    assert carol_resp.status_code == 202, carol_resp.text
    carol_id = await _user_id("carol")

    orig_lock = matchmaking.lock_user_lifecycle
    match_paused = asyncio.Event()
    release_match = asyncio.Event()
    gated = False

    async def paused_match_lock(db, user_id):
        nonlocal gated
        if not gated:
            gated = True
            match_paused.set()
            await release_match.wait()
        return await orig_lock(db, user_id)

    monkeypatch.setattr(matchmaking, "lock_user_lifecycle", paused_match_lock)

    tick_task = asyncio.create_task(matchmaking.tick(clock_module.now()))
    await asyncio.wait_for(match_paused.wait(), timeout=5)

    # Боб отменяет поиск и встаёт заново позади Кэрол уже с новым ticket.
    assert (await bob.delete("/api/v1/matchmaking/queue")).status_code == 204
    assert (
        await bob.post("/api/v1/matchmaking/queue", json={"time_control": "3+2"})
    ).status_code == 202

    release_match.set()
    await tick_task

    alice_active = (await alice.get("/api/v1/me/active-game")).json()["game_id"]
    carol_active = (await carol.get("/api/v1/me/active-game")).json()["game_id"]
    bob_active = (await bob.get("/api/v1/me/active-game")).json()["game_id"]
    assert alice_active is not None
    assert carol_active == alice_active
    assert bob_active is None

    bob_status = await bob.get("/api/v1/matchmaking/status")
    assert bob_status.status_code == 200
    assert bob_status.json() == {
        "status": "queued",
        "time_control": "3+2",
        "game_id": None,
        "mode": "dep",
    }
    assert await redis_client.lrange(_queue_key("3+2"), 0, -1) == [str(bob_id)]


async def test_delayed_match_cleanup_does_not_cancel_new_search_after_abort(
    alice, bob, monkeypatch
) -> None:
    alice_id, bob_id = await _queue_both(alice, bob)

    orig_delete_ticket = matchmaking._delete_ticket
    cleanup_paused = asyncio.Event()
    release_cleanup = asyncio.Event()
    gated = False

    async def paused_delete_ticket(user_id, expected_ticket=matchmaking._UNSET):
        nonlocal gated
        if not gated:
            gated = True
            cleanup_paused.set()
            await release_cleanup.wait()
        return await orig_delete_ticket(user_id, expected_ticket)

    monkeypatch.setattr(matchmaking, "_delete_ticket", paused_delete_ticket)

    tick_task = asyncio.create_task(matchmaking.tick(clock_module.now()))
    await asyncio.wait_for(cleanup_paused.wait(), timeout=5)

    # Партия уже создана, но очистка Redis ещё не выполнилась.
    game_id = (await alice.get("/api/v1/me/active-game")).json()["game_id"]
    assert game_id is not None

    resign_resp = await alice.post(f"/api/v1/games/{game_id}/resign")
    assert resign_resp.status_code == 200, resign_resp.text
    requeue_resp = await alice.post("/api/v1/matchmaking/queue", json={"time_control": "3+2"})
    assert requeue_resp.status_code == 202, requeue_resp.text

    release_cleanup.set()
    await tick_task

    assert await redis_client.get(_user_key(alice_id)) == "3+2"
    assert await redis_client.get(_ticket_key(alice_id)) is not None
    assert await redis_client.lrange(_queue_key("3+2"), 0, -1) == [str(alice_id)]
    assert (await alice.get("/api/v1/matchmaking/status")).json() == {
        "status": "queued",
        "time_control": "3+2",
        "game_id": None,
        "mode": "dep",
    }

    assert await redis_client.get(_user_key(bob_id)) is None
    assert await redis_client.get(_ticket_key(bob_id)) is None


async def test_pop_live_ticket_is_atomic_and_sets_claim(alice, bob, carol, monkeypatch) -> None:
    await _queue_both(alice, bob)
    carol_resp = await carol.post("/api/v1/matchmaking/queue", json={"time_control": "3+2"})
    assert carol_resp.status_code == 202, carol_resp.text
    alice_id, bob_id = await _user_id("alice"), await _user_id("bob")
    carol_id = await _user_id("carol")

    async def forbid_lpop(*args, **kwargs):
        raise AssertionError("redis_client.lpop не должен вызываться напрямую")

    monkeypatch.setattr(redis_client, "lpop", forbid_lpop)

    orig_pop = matchmaking._pop_live_ticket
    done = False

    async def pop_and_restart_bob(*args, **kwargs):
        nonlocal done
        res = await orig_pop(*args, **kwargs)
        if res is not None:
            uid, ticket = res
            assert ticket is not None
            if uid == str(bob_id) and not done:
                done = True
                assert await redis_client.get(matchmaking._claim_key(bob_id)) == ticket
                assert (await bob.delete("/api/v1/matchmaking/queue")).status_code == 204
                assert (
                    await bob.post("/api/v1/matchmaking/queue", json={"time_control": "3+2"})
                ).status_code == 202
        return res

    monkeypatch.setattr(matchmaking, "_pop_live_ticket", pop_and_restart_bob)

    await matchmaking.tick(clock_module.now())

    alice_game = (await alice.get("/api/v1/me/active-game")).json()["game_id"]
    carol_game = (await carol.get("/api/v1/me/active-game")).json()["game_id"]
    bob_game = (await bob.get("/api/v1/me/active-game")).json()["game_id"]
    assert done
    assert alice_game is not None and alice_game == carol_game
    assert bob_game is None
    assert await redis_client.lrange(_queue_key("3+2"), 0, -1) == [str(bob_id)]
    assert await redis_client.get(matchmaking._claim_key(alice_id)) is None
    assert await redis_client.get(matchmaking._claim_key(carol_id)) is None


async def test_poll_after_abort_does_not_lose_new_search(alice, bob, monkeypatch) -> None:
    await _queue_both(alice, bob)
    bob_id = await _user_id("bob")
    orig_after_commit = matchmaking.run_after_commit

    async def pause(db):
        await orig_after_commit(db)
        gid = (await bob.get("/api/v1/me/active-game")).json()["game_id"]
        assert gid is not None
        assert (await bob.post(f"/api/v1/games/{gid}/resign")).status_code == 200
        poll = (await bob.get("/api/v1/matchmaking/status")).json()
        assert poll["status"] == "idle"
        assert (
            await bob.post("/api/v1/matchmaking/queue", json={"time_control": "3+2"})
        ).status_code == 202

    monkeypatch.setattr(matchmaking, "run_after_commit", pause)
    await matchmaking.tick(clock_module.now())

    status = (await bob.get("/api/v1/matchmaking/status")).json()
    assert status == {
        "status": "queued",
        "time_control": "3+2",
        "game_id": None,
        "mode": "dep",
    }
    assert await redis_client.lrange(_queue_key("3+2"), 0, -1) == [str(bob_id)]


async def test_restart_before_requeue_preserves_fifo(alice, bob, carol, monkeypatch) -> None:
    _, bob_id = await _queue_both(alice, bob)
    for key in (_user_key(bob_id), _ticket_key(bob_id)):
        await redis_client.pexpire(key, 10)
    await asyncio.sleep(0.05)
    assert not await redis_client.exists(_user_key(bob_id), _ticket_key(bob_id))

    orig_requeue = matchmaking._requeue_front
    done = False

    async def pause(*args):
        nonlocal done
        if not done:
            done = True
            assert (await alice.delete("/api/v1/matchmaking/queue")).status_code == 204
            for c in (bob, carol, alice):
                resp = await c.post("/api/v1/matchmaking/queue", json={"time_control": "3+2"})
                assert resp.status_code == 202, resp.text
        return await orig_requeue(*args)

    monkeypatch.setattr(matchmaking, "_requeue_front", pause)
    await matchmaking.tick(clock_module.now())
    await matchmaking.tick(clock_module.now())

    alice_game = (await alice.get("/api/v1/me/active-game")).json()["game_id"]
    bob_game = (await bob.get("/api/v1/me/active-game")).json()["game_id"]
    carol_game = (await carol.get("/api/v1/me/active-game")).json()["game_id"]
    assert done
    assert bob_game is not None and bob_game == carol_game
    assert alice_game is None


async def test_poll_before_game_and_abort_preserves_new_search(alice, bob, monkeypatch) -> None:
    await _queue_both(alice, bob)
    bob_id = await _user_id("bob")
    orig_match = matchmaking._match_pair
    orig_after_commit = matchmaking.run_after_commit

    async def before_match(*args, **kwargs):
        poll = (await bob.get("/api/v1/matchmaking/status")).json()
        assert poll["status"] == "queued"
        # Poll не должен возвращать в список заявку в состоянии matching (mm:claim).
        assert await redis_client.lpos(_queue_key("3+2"), str(bob_id)) is None
        return await orig_match(*args, **kwargs)

    async def abort_and_rejoin(db):
        await orig_after_commit(db)
        gid = (await bob.get("/api/v1/me/active-game")).json()["game_id"]
        assert gid is not None
        assert (await bob.post(f"/api/v1/games/{gid}/resign")).status_code == 200
        assert (
            await bob.post("/api/v1/matchmaking/queue", json={"time_control": "3+2"})
        ).status_code == 202

    monkeypatch.setattr(matchmaking, "_match_pair", before_match)
    monkeypatch.setattr(matchmaking, "run_after_commit", abort_and_rejoin)
    await matchmaking.tick(clock_module.now())

    status = (await bob.get("/api/v1/matchmaking/status")).json()
    assert status == {
        "status": "queued",
        "time_control": "3+2",
        "game_id": None,
        "mode": "dep",
    }
    assert await redis_client.lrange(_queue_key("3+2"), 0, -1) == [str(bob_id)]


async def test_slow_cleanup_after_claim_expiry_preserves_new_search(
    alice, bob, monkeypatch
) -> None:
    _, bob_id = await _queue_both(alice, bob)
    old_ticket = await redis_client.get(_ticket_key(bob_id))
    assert old_ticket is not None
    orig_after_commit = matchmaking.run_after_commit

    async def pause(db):
        await orig_after_commit(db)
        gid = (await bob.get("/api/v1/me/active-game")).json()["game_id"]
        assert gid is not None
        assert (await bob.post(f"/api/v1/games/{gid}/resign")).status_code == 200
        await asyncio.sleep(5.2)
        assert not await redis_client.exists(matchmaking._claim_key(bob_id))
        poll = (await bob.get("/api/v1/matchmaking/status")).json()
        assert poll["status"] == "idle"
        assert (
            await bob.post("/api/v1/matchmaking/queue", json={"time_control": "3+2"})
        ).status_code == 202
        new_ticket = await redis_client.get(_ticket_key(bob_id))
        assert new_ticket is not None and new_ticket != old_ticket

    monkeypatch.setattr(matchmaking, "run_after_commit", pause)
    await matchmaking.tick(clock_module.now())

    status = (await bob.get("/api/v1/matchmaking/status")).json()
    assert status == {
        "status": "queued",
        "time_control": "3+2",
        "game_id": None,
        "mode": "dep",
    }
    assert await redis_client.lrange(_queue_key("3+2"), 0, -1) == [str(bob_id)]


async def test_worker_crash_after_commit_does_not_rematch_after_abort(
    alice, bob, carol, monkeypatch
) -> None:
    await _queue_both(alice, bob)

    async def crash(*args, **kwargs):
        raise asyncio.CancelledError

    with monkeypatch.context() as m:
        m.setattr(matchmaking, "_delete_ticket", crash)
        try:
            await matchmaking.tick(clock_module.now())
        except asyncio.CancelledError:
            pass

    gid = (await bob.get("/api/v1/me/active-game")).json()["game_id"]
    assert gid is not None
    assert (await bob.post(f"/api/v1/games/{gid}/resign")).status_code == 200
    await asyncio.sleep(5.2)

    poll = (await bob.get("/api/v1/matchmaking/status")).json()
    assert poll["status"] == "idle"
    assert (
        await carol.post("/api/v1/matchmaking/queue", json={"time_control": "3+2"})
    ).status_code == 202
    await matchmaking.tick(clock_module.now())
    assert (await bob.get("/api/v1/me/active-game")).json()["game_id"] is None


async def test_exclude_does_not_drop_new_search_preserving_fifo(
    alice, bob, carol, monkeypatch
) -> None:
    await _queue_both(alice, bob)
    orig_pop = matchmaking._pop_live_ticket
    done = False

    async def pause(*args, **kwargs):
        nonlocal done
        res = await orig_pop(*args, **kwargs)
        if res and not done:
            done = True
            for c in (bob, alice):
                assert (await c.delete("/api/v1/matchmaking/queue")).status_code == 204
            for c in (alice, bob, carol):
                resp = await c.post("/api/v1/matchmaking/queue", json={"time_control": "3+2"})
                assert resp.status_code == 202, resp.text
        return res

    monkeypatch.setattr(matchmaking, "_pop_live_ticket", pause)
    await matchmaking.tick(clock_module.now())
    await matchmaking.tick(clock_module.now())

    alice_game = (await alice.get("/api/v1/me/active-game")).json()["game_id"]
    bob_game = (await bob.get("/api/v1/me/active-game")).json()["game_id"]
    carol_game = (await carol.get("/api/v1/me/active-game")).json()["game_id"]
    assert done
    assert alice_game is not None and alice_game == bob_game
    assert carol_game is None


async def test_worker_crash_before_commit_recovers_after_claim_expiry(alice, bob) -> None:
    await _queue_both(alice, bob)
    q_key = _queue_key("3+2")
    assert await matchmaking._pop_live_ticket(q_key, "3+2") is not None
    assert await matchmaking._pop_live_ticket(q_key, "3+2") is not None

    await asyncio.sleep(5.2)
    for c in (alice, bob):
        assert (await c.get("/api/v1/matchmaking/status")).json()["status"] == "queued"

    await matchmaking.tick(clock_module.now())
    alice_game = (await alice.get("/api/v1/me/active-game")).json()["game_id"]
    bob_game = (await bob.get("/api/v1/me/active-game")).json()["game_id"]
    assert alice_game is not None and alice_game == bob_game


@pytest.mark.parametrize("point", ["before_exists", "before_count", "before_lua"])
async def test_status_returns_match_committed_during_poll(alice, bob, monkeypatch, point) -> None:
    _, bob_id = await _queue_both(alice, bob)
    owner, method = {
        "before_exists": (redis_client, "exists"),
        "before_count": (matchmaking, "_user_games_count"),
        "before_lua": (redis_client, "eval"),
    }[point]
    original = getattr(owner, method)
    pending_cleanup = []

    async def defer_delete(user_id, ticket):
        pending_cleanup.append((user_id, ticket))

    async def match_before_read(*args, **kwargs):
        # Воркер использует те же методы. Восстанавливаем их перед запуском tick.
        monkeypatch.setattr(owner, method, original)
        with monkeypatch.context() as worker:
            if point == "before_count":
                # Коммит уже виден в БД, но заявка ещё в Redis.
                worker.setattr(matchmaking, "_delete_ticket", defer_delete)
            await matchmaking.tick(clock_module.now())
        assert bool(await redis_client.exists(_user_key(bob_id))) == (point == "before_count")
        return await original(*args, **kwargs)

    monkeypatch.setattr(owner, method, match_before_read)
    response = await bob.get("/api/v1/matchmaking/status")
    for user_id, ticket in pending_cleanup:
        await matchmaking._delete_ticket(user_id, ticket)

    game_id = (await bob.get("/api/v1/me/active-game")).json()["game_id"]
    assert game_id is not None
    assert response.status_code == 200
    assert response.json() == {
        "status": "matched",
        "game_id": game_id,
        "time_control": "3+2",
        "mode": "dep",
    }


async def test_enqueue_lua_respects_active_claim(alice) -> None:
    alice_id = await _user_id("alice")
    q = await alice.post("/api/v1/matchmaking/queue", json={"time_control": "3+2", "mode": "dep"})
    assert q.status_code == 202, q.text
    ticket = await redis_client.get(f"mm:ticket:{alice_id}")
    assert ticket is not None
    await redis_client.lrem(_queue_key("3+2"), 0, str(alice_id))
    await redis_client.set(f"mm:claim:{alice_id}", ticket, ex=5)

    # Другой режим/контроль при активном claim -> 409 QUEUE_CONFLICT, claim не удалён.
    conflict = await alice.post(
        "/api/v1/matchmaking/queue", json={"time_control": "5+0", "mode": "classic"}
    )
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "QUEUE_CONFLICT"
    assert await redis_client.get(f"mm:claim:{alice_id}") == ticket
    assert await redis_client.get(f"mm:ticket:{alice_id}") == ticket

    # Тот же режим/контроль -> продление без сброса claim и ticket.
    renew = await alice.post(
        "/api/v1/matchmaking/queue", json={"time_control": "3+2", "mode": "dep"}
    )
    assert renew.status_code == 202
    assert await redis_client.get(f"mm:claim:{alice_id}") == ticket
    assert await redis_client.get(f"mm:ticket:{alice_id}") == ticket


async def test_status_cleans_queue_when_time_control_removed(alice, admin) -> None:
    resp = await alice.post("/api/v1/matchmaking/queue", json={"time_control": "3+2", "mode": "dep"})
    assert resp.status_code == 202, resp.text
    upd = await admin.put("/api/v1/admin/settings/time_controls", json={"value": ["5+0"]})
    assert upd.status_code == 200, upd.text
    status = (await alice.get("/api/v1/matchmaking/status")).json()
    assert status == {"status": "idle", "time_control": None, "game_id": None, "mode": None}
    alice_id = await _user_id("alice")
    assert await redis_client.get(_user_key(alice_id)) is None


async def test_enqueue_evicts_removed_time_control_without_conflict(alice, admin) -> None:
    resp = await alice.post("/api/v1/matchmaking/queue", json={"time_control": "3+2", "mode": "dep"})
    assert resp.status_code == 202, resp.text
    upd = await admin.put("/api/v1/admin/settings/time_controls", json={"value": ["5+0"]})
    assert upd.status_code == 200, upd.text

    # Без предварительного polling: немедленный вход в 5+0 выселяет мёртвый 3+2 вместо 409.
    q2 = await alice.post("/api/v1/matchmaking/queue", json={"time_control": "5+0", "mode": "dep"})
    assert q2.status_code == 202, q2.text
    alice_id = await _user_id("alice")
    assert await redis_client.get(_user_key(alice_id)) == "5+0"
    assert str(alice_id) not in await redis_client.lrange(_queue_key("3+2"), 0, -1)
    assert await redis_client.lrange(_queue_key("5+0"), 0, -1) == [str(alice_id)]


async def test_tick_handles_invalid_time_control_and_matches_other_queue(
    alice, bob, carol, admin, monkeypatch
) -> None:
    from tests.conftest import _registered_client

    async with _registered_client("dave") as dave:
        # Пара в 3+2 и пара в 5+0.
        alice_id, bob_id = await _queue_both(alice, bob)
        assert (await carol.post("/api/v1/matchmaking/queue", json={"time_control": "5+0"})).status_code == 202
        assert (await dave.post("/api/v1/matchmaking/queue", json={"time_control": "5+0"})).status_code == 202

        orig_get_setting = matchmaking.get_setting
        first_call = True

        async def stale_time_controls(db, key):
            nonlocal first_call
            if key == "time_controls" and first_call:
                first_call = False
                # tick() ещё видит 3+2 и 5+0, но create_game() уже увидит только 5+0.
                await admin.put("/api/v1/admin/settings/time_controls", json={"value": ["5+0"]})
                return ["3+2", "5+0"]
            return await orig_get_setting(db, key)

        monkeypatch.setattr(matchmaking, "get_setting", stale_time_controls)
        await matchmaking.tick(clock_module.now())

        # Мёртвая пара 3+2 очищена.
        assert await redis_client.get(_user_key(alice_id)) is None
        assert await redis_client.get(_user_key(bob_id)) is None
        assert (await alice.get("/api/v1/me/active-game")).json()["game_id"] is None
        assert (await bob.get("/api/v1/me/active-game")).json()["game_id"] is None

        # Валидная пара 5+0 сматчилась в этом же tick().
        carol_gid = (await carol.get("/api/v1/me/active-game")).json()["game_id"]
        dave_gid = (await dave.get("/api/v1/me/active-game")).json()["game_id"]
        assert carol_gid is not None and carol_gid == dave_gid
