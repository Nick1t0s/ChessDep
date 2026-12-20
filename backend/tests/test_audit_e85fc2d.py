import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from sqlalchemy import func, select, text

from app.core import clock as clock_module
from app.core.errors import AppError
from app.db import SessionLocal
from app.models import (
    ActivePlayer,
    Case,
    Collection,
    Game,
    InventoryItem,
    ItemDef,
    ItemSet,
    Ledger,
    User,
)
from app.models.social import UserBlock
from app.redis import redis_client
from app.services import catalog_admin, economy, games as games_service, matchmaking, social_settings
from tests.conftest import give_items, set_balance


async def _backend_pid(db) -> int:
    pid = await db.scalar(text("SELECT pg_backend_pid()"))
    assert isinstance(pid, int)
    return pid


async def _wait_for_blocked_by(holder_pid: int, timeout: float = 5.0) -> None:
    """Ждёт конкретную транзакцию PostgreSQL, заблокированную holder_pid на advisory lock."""
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        async with SessionLocal() as db:
            waiting = await db.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE :holder_pid = ANY(pg_blocking_pids(pid)) "
                    "AND wait_event_type = 'Lock' AND wait_event = 'advisory'"
                ),
                {"holder_pid": holder_pid},
            )
        if waiting and waiting > 0:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(
        f"Вторая транзакция не дошла до ожидания advisory lock от PID {holder_pid}"
    )


async def _user_id(client) -> int:
    return (await client.get("/api/v1/me")).json()["id"]


async def _make_released_set_and_def(db, code: str = "audit_set") -> tuple[int, int, int]:
    s = ItemSet(code=code, name=code, description="", status="released", is_base=False)
    db.add(s)
    await db.flush()
    col = Collection(set_id=s.id, code=f"{code}_col", name="Col", description="")
    db.add(col)
    await db.flush()
    d = ItemDef(
        kind="piece",
        set_id=s.id,
        collection_id=col.id,
        code=f"{code}_wp",
        name="Audit Pawn",
        side="w",
        piece_type="P",
        rarity="common",
        value=100,
        asset={"fn": {"w": "base-wp"}},
    )
    db.add(d)
    await db.flush()
    return s.id, col.id, d.id


async def test_match_pair_vs_block_user_match_first_barrier(alice, bob) -> None:
    """Гонка №2 (сценарий A): _match_pair прошёл проверку блока и ждёт перед create_game,
    параллельный block_user пытается заблокировать пару.
    На e85fc2d block_user коммитится, затем create_game создаёт партию между заблокированными.
    После фикса block_user ждёт lock_social_user до завершения _match_pair; партия создаётся
    до коммита блокировки (не задним числом отменяется), дедлока нет.
    """
    alice_id = await _user_id(alice)
    bob_id = await _user_id(bob)
    r1 = await alice.post("/api/v1/matchmaking/queue", json={"time_control": "3+2", "mode": "dep"})
    r2 = await bob.post("/api/v1/matchmaking/queue", json={"time_control": "3+2", "mode": "dep"})
    assert r1.status_code == 202 and r2.status_code == 202

    a_ticket = await redis_client.get(f"mm:ticket:{alice_id}")
    b_ticket = await redis_client.get(f"mm:ticket:{bob_id}")
    entered_create = asyncio.Event()
    release_create = asyncio.Event()
    holder_pid: list[int] = []
    real_create_game = matchmaking.create_game

    async def gated_create_game(db, *args, **kwargs):
        holder_pid.append(await _backend_pid(db))
        entered_create.set()
        await asyncio.wait_for(release_create.wait(), timeout=5.0)
        return await real_create_game(db, *args, **kwargs)

    async def run_match():
        with patch.object(matchmaking, "create_game", side_effect=gated_create_game):
            return await matchmaking._match_pair(
                str(alice_id),
                str(bob_id),
                "3+2",
                clock_module.now(),
                "mm:queue:3+2",
                mode="dep",
                a_ticket=a_ticket,
                b_ticket=b_ticket,
            )

    async def run_block():
        await asyncio.wait_for(entered_create.wait(), timeout=5.0)
        async with SessionLocal() as db:
            async with db.begin():
                await social_settings.block_user(db, bob_id, "alice")

    match_task = asyncio.create_task(run_match())
    block_task = asyncio.create_task(run_block())

    await asyncio.wait_for(entered_create.wait(), timeout=5.0)
    # Детерминированно ждём, пока block_task упрётся в lock_social_user, удерживаемый holder_pid.
    await _wait_for_blocked_by(holder_pid[0])
    block_finished_while_match_held = block_task.done()
    release_create.set()

    match_res, _ = await asyncio.wait_for(asyncio.gather(match_task, block_task), timeout=5.0)
    assert match_res is True

    # После фикса block_user НЕ может завершиться, пока _match_pair держит lock_social_user.
    assert not block_finished_while_match_held, (
        "block_user прошёл мимо lock_social_user во время _match_pair!"
    )

    async with SessionLocal() as db:
        block = await db.scalar(
            select(UserBlock).where(UserBlock.blocker_id == bob_id, UserBlock.blocked_id == alice_id)
        )
        games_count = await db.scalar(select(func.count()).select_from(Game))
    assert block is not None
    # Партия создана ДО блокировки (задним числом не отменяется).
    assert games_count == 1


async def test_match_pair_vs_block_user_block_first_barrier(alice, bob) -> None:
    """Гонка №2 (сценарий B): block_user зашёл внутрь транзакции и держит lock_social_user
    перед записью UserBlock; _match_pair стартует одновременно.
    После фикса _match_pair ждёт lock_social_user, видит UserBlock, НЕ создаёт партию
    и сохраняет обе актуальные заявки в очереди.
    """
    alice_id = await _user_id(alice)
    bob_id = await _user_id(bob)
    r1 = await alice.post("/api/v1/matchmaking/queue", json={"time_control": "3+2", "mode": "dep"})
    r2 = await bob.post("/api/v1/matchmaking/queue", json={"time_control": "3+2", "mode": "dep"})
    assert r1.status_code == 202 and r2.status_code == 202

    a_ticket = await redis_client.get(f"mm:ticket:{alice_id}")
    b_ticket = await redis_client.get(f"mm:ticket:{bob_id}")
    low_id, high_id = sorted((alice_id, bob_id))
    block_holding_locks = asyncio.Event()
    release_block = asyncio.Event()
    holder_pid: list[int] = []
    real_lock_social = social_settings.lock_social_user
    lock_calls = 0

    async def gated_lock_social(db, uid):
        nonlocal lock_calls
        await real_lock_social(db, uid)
        lock_calls += 1
        if lock_calls == 2:
            holder_pid.append(await _backend_pid(db))
            block_holding_locks.set()
            await asyncio.wait_for(release_block.wait(), timeout=5.0)

    async def run_block():
        with patch.object(social_settings, "lock_social_user", side_effect=gated_lock_social):
            async with SessionLocal() as db:
                async with db.begin():
                    await social_settings.block_user(db, bob_id, "alice")

    async def run_match():
        await asyncio.wait_for(block_holding_locks.wait(), timeout=5.0)
        return await matchmaking._match_pair(
            str(alice_id),
            str(bob_id),
            "3+2",
            clock_module.now(),
            "mm:queue:3+2",
            mode="dep",
            a_ticket=a_ticket,
            b_ticket=b_ticket,
        )

    block_task = asyncio.create_task(run_block())
    await asyncio.wait_for(block_holding_locks.wait(), timeout=5.0)
    # Имитируем _pop_live: перед _match_pair заявки сняты из списка, но mm:user/mm:ticket живы.
    await redis_client.lrem("mm:queue:3+2", 0, str(alice_id))
    await redis_client.lrem("mm:queue:3+2", 0, str(bob_id))

    match_task = asyncio.create_task(run_match())
    await _wait_for_blocked_by(holder_pid[0])
    match_bypassed_block = match_task.done()
    release_block.set()

    _, match_res = await asyncio.wait_for(asyncio.gather(block_task, match_task), timeout=5.0)
    assert match_res is True
    assert not match_bypassed_block, "_match_pair не стал ждать lock_social_user!"

    async with SessionLocal() as db:
        games_count = await db.scalar(select(func.count()).select_from(Game))
    assert games_count == 0
    assert await redis_client.get(f"mm:user:{alice_id}") == "3+2"
    assert await redis_client.get(f"mm:user:{bob_id}") == "3+2"
    queued = await redis_client.lrange("mm:queue:3+2", 0, -1)
    assert set(queued) == {str(alice_id), str(bob_id)}


async def test_history_pagination_tie_breaker_and_cursors(alice, bob) -> None:
    """№3: одинаковые finished_at, несколько страниц, ровно limit, пустая история,
    совместимость с before без before_id, отсутствие пропусков и дублей для обоих маршрутов.
    """
    alice_id = await _user_id(alice)
    bob_id = await _user_id(bob)

    # Пустая история
    for path in ("/api/v1/me/games", "/api/v1/users/alice/games"):
        resp = await alice.get(f"{path}?limit=2")
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["items"] == []
        assert data["next_before"] is None
        assert data["next_before_id"] is None

    # 4 партии с одинаковым finished_at и 1 более старая
    same_ts = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    older_ts = same_ts - timedelta(seconds=10)
    created_ids: list[uuid.UUID] = []
    async with SessionLocal() as db:
        async with db.begin():
            for idx in range(5):
                ts = same_ts if idx < 4 else older_ts
                gid = uuid.uuid4()
                created_ids.append(gid)
                db.add(
                    Game(
                        id=gid,
                        status="finished",
                        mode="dep",
                        time_control="3+2",
                        base_ms=180_000,
                        inc_ms=2_000,
                        white_id=alice_id,
                        black_id=bob_id,
                        fen="8/8/8/8/8/8/8/K6k w - - 0 1",
                        ply=2,
                        repetition={},
                        white_ms=180_000,
                        black_ms=180_000,
                        turn_started_at=ts,
                        clock_running=False,
                        white_elo_before=1200,
                        black_elo_before=1200,
                        white_elo_after=1200,
                        black_elo_after=1200,
                        white_loadout={},
                        black_loadout={},
                        result="draw",
                        end_reason="agreement",
                        created_at=ts - timedelta(minutes=1),
                        finished_at=ts,
                        version=2,
                    )
                )

    expected_order = [
        str(g)
        for g in sorted(created_ids[:4], reverse=True)
    ] + [str(created_ids[4])]

    for path in ("/api/v1/me/games", "/api/v1/users/alice/games"):
        collected: list[str] = []
        before = None
        before_id = None
        pages = 0
        while True:
            params = {"limit": 2}
            if before is not None:
                params["before"] = before
            if before_id is not None:
                params["before_id"] = before_id
            resp = await alice.get(path, params=params)
            assert resp.status_code == 200, resp.text
            page = resp.json()
            pages += 1
            collected.extend(it["id"] for it in page["items"])
            before = page["next_before"]
            before_id = page["next_before_id"]
            if before is None:
                assert before_id is None
                break
            assert before_id is not None
            assert pages <= 5
        assert collected == expected_order, f"{path}: {collected} != {expected_order}"

        # Ровно limit (5 элементов, limit=5) => оба курсора None
        exact = (await alice.get(path, params={"limit": 5})).json()
        assert len(exact["items"]) == 5
        assert exact["next_before"] is None
        assert exact["next_before_id"] is None

        # Совместимость: запрос только с before без before_id возвращает только более старые
        only_before = (
            await alice.get(path, params={"before": same_ts.isoformat(), "limit": 10})
        ).json()
        assert [it["id"] for it in only_before["items"]] == [str(created_ids[4])]
        assert only_before["next_before"] is None
        assert only_before["next_before_id"] is None


async def test_grant_item_vs_retire_set_serialized(admin, alice) -> None:
    """№10: grant_item обязан брать _lock_catalog(db) до чтения статуса набора."""
    alice_id = await _user_id(alice)
    admin_id = await _user_id(admin)
    async with SessionLocal() as db:
        async with db.begin():
            set_id, _col_id, def_id = await _make_released_set_and_def(db, "race_set")

    retire_locked = asyncio.Event()
    release_retire = asyncio.Event()
    holder_pid: list[int] = []
    real_lock_set = catalog_admin._lock_set

    async def gated_lock_set(db, sid):
        row = await real_lock_set(db, sid)
        holder_pid.append(await _backend_pid(db))
        retire_locked.set()
        await asyncio.wait_for(release_retire.wait(), timeout=5.0)
        return row

    async def run_retire():
        with patch.object(catalog_admin, "_lock_set", side_effect=gated_lock_set):
            async with SessionLocal() as db:
                async with db.begin():
                    adm = await db.get(User, admin_id)
                    await catalog_admin.retire_set(db, adm, set_id, clock_module.now())

    async def run_grant():
        await asyncio.wait_for(retire_locked.wait(), timeout=5.0)
        async with SessionLocal() as db:
            async with db.begin():
                adm = await db.get(User, admin_id)
                await catalog_admin.grant_item(
                    db, adm, alice_id, def_id, None, clock_module.now()
                )

    retire_task = asyncio.create_task(run_retire())
    await asyncio.wait_for(retire_locked.wait(), timeout=5.0)
    grant_task = asyncio.create_task(run_grant())
    await _wait_for_blocked_by(holder_pid[0])
    grant_bypassed_lock = grant_task.done()
    release_retire.set()

    await retire_task
    with pytest.raises(AppError) as exc_info:
        await grant_task
    assert not grant_bypassed_lock, "grant_item не дождался _lock_catalog!"
    assert exc_info.value.code == "ITEM_DEF_NOT_AVAILABLE"

    async with SessionLocal() as db:
        granted = await db.scalar(
            select(func.count())
            .select_from(InventoryItem)
            .where(InventoryItem.user_id == alice_id, InventoryItem.item_def_id == def_id)
        )
    assert granted == 0


async def test_grant_item_preserves_restrictions_and_off_sale_case(admin, alice) -> None:
    alice_id = await _user_id(alice)
    admin_id = await _user_id(admin)
    async with SessionLocal() as db:
        async with db.begin():
            s_draft = ItemSet(code="draft_s", name="Draft", description="", status="draft", is_base=False)
            db.add(s_draft)
            await db.flush()
            c_draft = Collection(set_id=s_draft.id, code="draft_c", name="DraftC", description="")
            db.add(c_draft)
            await db.flush()
            d_draft = ItemDef(
                kind="piece",
                set_id=s_draft.id,
                collection_id=c_draft.id,
                code="draft_wp",
                name="Draft Pawn",
                side="w",
                piece_type="P",
                rarity="common",
                value=10,
                asset={"fn": {"w": "base-wp"}},
            )
            db.add(d_draft)
            case_draft = Case(
                kind="set",
                code="draft_case_code",
                set_id=s_draft.id,
                name="Draft Case",
                price=100,
                status="draft",
            )
            case_off = Case(
                kind="custom",
                code="off_sale_case_code",
                name="Off Sale Case",
                price=100,
                status="off_sale",
            )
            db.add_all([case_draft, case_off])
            await db.flush()
            draft_def_id, draft_case_id, off_case_id = d_draft.id, case_draft.id, case_off.id
            base_def_id = await db.scalar(
                select(ItemDef.id).join(ItemSet, ItemSet.id == ItemDef.set_id).where(ItemSet.is_base.is_(True)).limit(1)
            )

    async with SessionLocal() as db:
        adm = await db.get(User, admin_id)
        # Базовый предмет
        with pytest.raises(AppError) as e1:
            await catalog_admin.grant_item(db, adm, alice_id, base_def_id, None, clock_module.now())
        assert e1.value.code == "ITEM_DEF_NOT_AVAILABLE"
        # Невыпущенный набор
        with pytest.raises(AppError) as e2:
            await catalog_admin.grant_item(db, adm, alice_id, draft_def_id, None, clock_module.now())
        assert e2.value.code == "ITEM_DEF_NOT_AVAILABLE"
        # Черновой кейс
        with pytest.raises(AppError) as e3:
            await catalog_admin.grant_item(db, adm, alice_id, None, draft_case_id, clock_module.now())
        assert e3.value.code == "ITEM_DEF_NOT_AVAILABLE"
        # off_sale кейс разрешён
        item_id = await catalog_admin.grant_item(db, adm, alice_id, None, off_case_id, clock_module.now())
        assert item_id > 0
        await db.commit()


async def test_gift_to_login_strip_and_validation(alice, bob) -> None:
    async with SessionLocal() as db:
        code = await db.scalar(
            select(ItemDef.code)
            .join(ItemSet, ItemSet.id == ItemDef.set_id)
            .where(ItemSet.is_base.is_(False))
            .limit(1)
        )
    item_id = (await give_items("alice", [code]))[0]

    # Пустая строка после strip -> 422
    r_empty = await alice.post(
        "/api/v1/gifts", json={"item_id": item_id, "to_login": "   ", "note": "hi"}
    )
    assert r_empty.status_code == 422, r_empty.text

    # NUL -> 422
    r_nul = await alice.post(
        "/api/v1/gifts", json={"item_id": item_id, "to_login": " bob\x00 ", "note": "hi"}
    )
    assert r_nul.status_code == 422, r_nul.text

    # После strip длина 64 проходит валидацию схемы (возвращается 404, не 422),
    # а 65 символов — отклоняется 422.
    r_64 = await alice.post(
        "/api/v1/gifts", json={"item_id": item_id, "to_login": "  " + ("z" * 64) + "  "}
    )
    assert r_64.status_code == 404, r_64.text
    r_65 = await alice.post(
        "/api/v1/gifts", json={"item_id": item_id, "to_login": "  " + ("z" * 65) + "  "}
    )
    assert r_65.status_code == 422, r_65.text

    # Пробелы по краям нормализуются перед проверкой длины/поиском
    r_ok = await alice.post(
        "/api/v1/gifts", json={"item_id": item_id, "to_login": "  bob  ", "note": "Держи!"}
    )
    assert r_ok.status_code == 201, r_ok.text
    gifts = (await bob.get("/api/v1/me/gifts?direction=in")).json()["items"]
    assert len(gifts) == 1
    assert gifts[0]["note"] == "Держи!"


async def test_apply_delta_balance_overflow(alice) -> None:
    alice_id = await _user_id(alice)
    max_balance = 2**63 - 1
    await set_balance("alice", max_balance - 10)

    # Точная граница проходит
    async with SessionLocal() as db:
        async with db.begin():
            new_bal = await economy.apply_delta(db, alice_id, 10, "admin_adjust", ref="exact")
            assert new_bal == max_balance

    async with SessionLocal() as db:
        before_ledger = await db.scalar(
            select(func.count()).select_from(Ledger).where(Ledger.user_id == alice_id)
        )

    # Превышение возвращает BALANCE_OVERFLOW без частичной записи
    with pytest.raises(AppError) as exc_info:
        async with SessionLocal() as db:
            async with db.begin():
                await economy.apply_delta(db, alice_id, 1, "admin_adjust", ref="overflow")
    assert exc_info.value.status == 400
    assert exc_info.value.code == "BALANCE_OVERFLOW"

    async with SessionLocal() as db:
        u = await db.get(User, alice_id)
        after_ledger = await db.scalar(
            select(func.count()).select_from(Ledger).where(Ledger.user_id == alice_id)
        )
    assert u.balance == max_balance
    assert after_ledger == before_ledger
