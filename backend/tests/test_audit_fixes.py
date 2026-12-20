import asyncio
import uuid
from datetime import timedelta
from unittest.mock import patch

import chess
import pytest
from httpx import AsyncClient
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core import clock
from app.core.errors import AppError
from app.db import SessionLocal, engine
from app.models import (
    ActivePlayer,
    Case,
    CaseDrop,
    Collection,
    Game,
    GameEvent,
    InventoryItem,
    Invite,
    InviteDelivery,
    ItemDef,
    ItemSet,
    ItemTransfer,
    MarketListing,
    Notification,
    User,
)
from app.seed_data import GENESIS_WEIGHTS
from app.services import admin_users, cases, catalog_admin, games, gifts, market, matchmaking, notifications, social_matches
from app.services.economy import lock_user_lifecycle
from app.services.items import ensure_loadout_complete, grant_base_items
from app.services.settings import get_setting


async def _make_user(db, login: str, role: str = "user") -> User:
    u = User(login=login, email=f"{login}@t.local", password_hash="x", role=role, balance=100)
    db.add(u)
    await db.flush()
    await grant_base_items(db, u.id, clock.now())
    return u


async def _wait_for_pid_blocked_by(
    session_factory: async_sessionmaker,
    waiter_pid: int,
    blocker_pid: int,
    timeout_s: float = 5.0,
) -> bool:
    deadline = asyncio.get_running_loop().time() + timeout_s
    while asyncio.get_running_loop().time() < deadline:
        async with session_factory() as probe:
            blocking = await probe.scalar(
                text("SELECT pg_blocking_pids(:pid)"),
                {"pid": waiter_pid},
            )
            if blocking and blocker_pid in blocking:
                return True
        await asyncio.sleep(0.02)
    return False


async def _seed_sale_and_gift(db, user_id: int, other_id: int):
    now = clock.now()
    item_def = await db.scalar(select(ItemDef).limit(1))
    assert item_def is not None
    inv_sale = InventoryItem(
        user_id=user_id, item_def_id=item_def.id, wear=0.1, source="admin_grant", acquired_at=now
    )
    inv_gift = InventoryItem(
        user_id=user_id, item_def_id=item_def.id, wear=0.2, source="admin_grant", acquired_at=now
    )
    db.add_all([inv_sale, inv_gift])
    await db.flush()
    listing = MarketListing(
        item_id=inv_sale.id,
        item_def_id=item_def.id,
        seller_id=user_id,
        buyer_id=other_id,
        price=100,
        fee=5,
        status="sold",
        seller_seen=False,
        created_at=now,
        closed_at=now,
    )
    transfer = ItemTransfer(
        item_id=inv_gift.id,
        from_user_id=other_id,
        to_user_id=user_id,
        kind="gift",
        seen=False,
        created_at=now,
    )
    db.add_all([listing, transfer])
    await db.flush()
    n_sale = Notification(
        user_id=user_id,
        kind="market_sale",
        title="Продажа",
        body="Лот продан",
        read=False,
        data={"listing_id": listing.id},
        created_at=now,
    )
    n_gift = Notification(
        user_id=user_id,
        kind="gift",
        title="Подарок",
        body="Получен подарок",
        read=False,
        data={"transfer_id": transfer.id},
        created_at=now,
    )
    db.add_all([n_sale, n_gift])
    await db.commit()
    return listing.id, transfer.id, n_sale.id, n_gift.id


# ---------- A1: deadlock-free notification read / sales / gifts ----------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("notif_op", "other_op"),
    [
        ("mark_read_sale", "take_unseen_sales"),
        ("mark_all_read", "list_gifts"),
        ("mark_read_gift", "list_gifts"),
        ("mark_all_read", "take_unseen_sales"),
    ],
)
async def test_a1_no_deadlock_concurrent_notifications_and_seen(notif_op: str, other_op: str) -> None:
    from sqlalchemy import event
    from sqlalchemy.util.concurrency import await_only

    async with SessionLocal() as db:
        user = await _make_user(db, f"a1u_{uuid.uuid4().hex[:6]}")
        other = await _make_user(db, f"a1o_{uuid.uuid4().hex[:6]}")
        listing_id, transfer_id, n_sale_id, n_gift_id = await _seed_sale_and_gift(db, user.id, other.id)
        user_id = user.id

    sm = async_sessionmaker(engine, expire_on_commit=False)
    target_tables = (
        {"notifications", "market_listings"}
        if other_op == "take_unseen_sales"
        else {"notifications", "item_transfers"}
    )
    first_update_done = asyncio.Event()
    pid2_ready = asyncio.Event()
    release = asyncio.Event()
    pids: dict[str, int | None] = {"t1": None, "t2": None}
    hook_state = {"paused": False, "first_table": None}

    async def run_notif():
        async with sm() as db:
            conn = await db.connection()
            sync_conn = conn.sync_connection
            pids["t1"] = await db.scalar(text("SELECT pg_backend_pid()"))

            def on_after_exec(c, cursor, statement, parameters, context, executemany):
                if hook_state["paused"]:
                    return
                sql = statement.lstrip().upper()
                if not sql.startswith("UPDATE "):
                    return
                parts = sql.split(None, 2)
                if len(parts) < 2:
                    return
                table = parts[1].strip('"').lower()
                if table not in target_tables:
                    return
                hook_state["paused"] = True
                hook_state["first_table"] = table
                first_update_done.set()
                await_only(asyncio.wait_for(release.wait(), timeout=5.0))

            event.listen(sync_conn, "after_cursor_execute", on_after_exec)
            try:
                if notif_op == "mark_read_sale":
                    await notifications.mark_read(db, user_id, n_sale_id)
                elif notif_op == "mark_read_gift":
                    await notifications.mark_read(db, user_id, n_gift_id)
                else:
                    await notifications.mark_all_read(db, user_id)
                await db.commit()
            finally:
                event.remove(sync_conn, "after_cursor_execute", on_after_exec)
                first_update_done.set()
                release.set()

    async def run_other():
        try:
            await asyncio.wait_for(first_update_done.wait(), timeout=5.0)
            async with sm() as db:
                pids["t2"] = await db.scalar(text("SELECT pg_backend_pid()"))
                pid2_ready.set()
                u = await db.get(User, user_id)
                if other_op == "take_unseen_sales":
                    await market.take_unseen_sales(db, u)
                else:
                    await gifts.list_gifts(db, u, "in", None, 20)
                await db.commit()
        finally:
            pid2_ready.set()

    t1 = asyncio.create_task(run_notif())
    t2 = asyncio.create_task(run_other())
    try:
        await asyncio.wait_for(first_update_done.wait(), timeout=5.0)
        assert hook_state["paused"] is True, "listener did not pause on first target UPDATE"
        await asyncio.wait_for(pid2_ready.wait(), timeout=5.0)
        assert pids["t1"] is not None and pids["t2"] is not None
        blocked = await _wait_for_pid_blocked_by(sm, pids["t2"], pids["t1"], timeout_s=5.0)
        assert blocked, f"pid2={pids['t2']} never waited on pid1={pids['t1']} (first_table={hook_state['first_table']})"
    finally:
        release.set()

    results = await asyncio.wait_for(asyncio.gather(t1, t2, return_exceptions=True), timeout=10.0)
    assert all(r is None for r in results), f"unexpected errors: {results}"

    async with SessionLocal() as db:
        n_sale = await db.get(Notification, n_sale_id)
        n_gift = await db.get(Notification, n_gift_id)
        listing = await db.get(MarketListing, listing_id)
        transfer = await db.get(ItemTransfer, transfer_id)
        if notif_op == "mark_all_read":
            assert n_sale.read is True and n_gift.read is True
            assert listing.seller_seen is True and transfer.seen is True
        elif notif_op == "mark_read_sale":
            assert n_sale.read is True and listing.seller_seen is True
        elif notif_op == "mark_read_gift":
            assert n_gift.read is True and transfer.seen is True


@pytest.mark.asyncio
async def test_a1_mark_read_edge_cases_and_foreign_notification() -> None:
    async with SessionLocal() as db:
        u1 = await _make_user(db, f"a1e1_{uuid.uuid4().hex[:6]}")
        u2 = await _make_user(db, f"a1e2_{uuid.uuid4().hex[:6]}")
        n_no_data = Notification(
            user_id=u1.id, kind="gift", title="Legacy", body="No transfer_id", read=False, data={}
        )
        n_sale_no_id = Notification(
            user_id=u1.id, kind="market_sale", title="Legacy", body="No listing_id", read=False, data={}
        )
        n_u2 = Notification(
            user_id=u2.id, kind="friend_accepted", title="U2", body="x", read=False, data={}
        )
        db.add_all([n_no_data, n_sale_no_id, n_u2])
        await db.commit()

        await notifications.mark_read(db, u1.id, n_no_data.id)
        await db.commit()
        # Повторная отметка идемпотентна
        await notifications.mark_read(db, u1.id, n_no_data.id)
        await db.commit()

        with pytest.raises(AppError) as exc:
            await notifications.mark_read(db, u1.id, n_u2.id)
        assert exc.value.status == 404
        assert exc.value.code == "NOTIFICATION_NOT_FOUND"

        await notifications.mark_all_read(db, u1.id)
        await db.commit()
        refreshed_1 = await db.get(Notification, n_no_data.id)
        refreshed_2 = await db.get(Notification, n_sale_no_id.id)
        refreshed_u2 = await db.get(Notification, n_u2.id)
        assert refreshed_1.read is True
        assert refreshed_2.read is True
        assert refreshed_u2.read is False


# ---------- A2: incoming rematch endpoint ----------


@pytest.mark.asyncio
async def test_a2_incoming_rematch_filtering(client: AsyncClient) -> None:
    now = clock.now()
    async with SessionLocal() as db:
        a = await _make_user(db, f"rm_a_{uuid.uuid4().hex[:6]}")
        b = await _make_user(db, f"rm_b_{uuid.uuid4().hex[:6]}")
        c = await _make_user(db, f"rm_c_{uuid.uuid4().hex[:6]}")
        await ensure_loadout_complete(db, a.id)
        await ensure_loadout_complete(db, b.id)

        g1 = Game(
            id=uuid.uuid4(),
            white_id=a.id,
            black_id=b.id,
            mode="dep",
            time_control="3+2",
            base_ms=180000,
            inc_ms=2000,
            status="finished",
            result="white",
            end_reason="resign",
            fen=chess.STARTING_FEN,
            white_ms=180000,
            black_ms=170000,
            turn_started_at=now,
            finished_at=now,
            white_elo_before=1200,
            black_elo_before=1200,
        )
        g2 = Game(
            id=uuid.uuid4(),
            white_id=a.id,
            black_id=b.id,
            mode="dep",
            time_control="3+2",
            base_ms=180000,
            inc_ms=2000,
            status="finished",
            result="black",
            end_reason="resign",
            fen=chess.STARTING_FEN,
            white_ms=180000,
            black_ms=170000,
            turn_started_at=now,
            finished_at=now,
            white_elo_before=1200,
            black_elo_before=1200,
        )
        db.add_all([g1, g2])
        await db.flush()

        # Обычное приглашение от A к B (не реванш)
        normal = Invite(
            code="norminv123",
            creator_id=a.id,
            target_user_id=b.id,
            source_game_id=None,
            time_control="3+2",
            mode="dep",
            created_at=now,
            expires_at=now + timedelta(minutes=10),
        )
        # Реванш на другую партию g2
        other_rematch = Invite(
            code="otherrm123",
            creator_id=a.id,
            target_user_id=b.id,
            source_game_id=g2.id,
            time_control="3+2",
            mode="dep",
            created_at=now,
            expires_at=now + timedelta(minutes=10),
        )
        db.add_all([normal, other_rematch])
        await db.commit()

        # До создания реванша на g1 — пусто
        res_empty = await social_matches.get_incoming_rematch_domain(db, g1.id, b, now=now)
        assert res_empty == {"invite": None}

        # Зритель/посторонний получает 404
        with pytest.raises(AppError) as exc:
            await social_matches.get_incoming_rematch_domain(db, g1.id, c, now=now)
        assert exc.value.status == 404

        # A отправляет реванш на g1
        rematch = await social_matches.create_rematch_domain(db, g1.id, a, now=now)
        await db.commit()

        res_b = await social_matches.get_incoming_rematch_domain(db, g1.id, b, now=now)
        assert res_b["invite"] is not None
        assert res_b["invite"]["code"] == rematch["code"]
        assert res_b["invite"]["from_login"] == a.login
        assert res_b["invite"]["notification_id"] is not None

        # A не видит свой исходящий реванш как входящий
        res_a = await social_matches.get_incoming_rematch_domain(db, g1.id, a, now=now)
        assert res_a == {"invite": None}


# ---------- C1: auto_weights exact arithmetic ----------


@pytest.mark.asyncio
async def test_c1_auto_weights_genesis_and_edge_cases() -> None:
    async with SessionLocal() as db:
        genesis_set = await db.scalar(select(ItemSet).where(ItemSet.code == "genesis"))
        assert genesis_set is not None
        genesis_defs = list(
            (await db.scalars(select(ItemDef).where(ItemDef.set_id == genesis_set.id))).all()
        )
        rw = await get_setting(db, "rarity_weights")
        w = cases.auto_weights(genesis_defs, rw)
        assert sum(w.values()) == 10_000_000
        for d in genesis_defs:
            assert w[d.id] == GENESIS_WEIGHTS[d.rarity]

    # 1001 предмет одной редкости с весом 1 -> все сохранены с положительным весом
    defs_1001 = [ItemDef(id=i, rarity="common") for i in range(1, 1002)]
    w_1001 = cases.auto_weights(defs_1001, {"common": 1, "rare": 0})
    assert len(w_1001) == 1001
    assert all(val == 1 for val in w_1001.values())

    # Нулевой вес исключает редкость
    defs_zero = [ItemDef(id=1, rarity="common"), ItemDef(id=2, rarity="mythic")]
    w_zero = cases.auto_weights(defs_zero, {"common": 100, "mythic": 0})
    assert w_zero == {1: 100_000}

    # Экстремальное соотношение 10_000_000 (n=1) к 1 (n=1000) не представимо точно в int32
    defs_extreme = [ItemDef(id=1, rarity="common")] + [
        ItemDef(id=i, rarity="mythic") for i in range(2, 1002)
    ]
    with pytest.raises(AppError) as exc:
        cases.auto_weights(defs_extreme, {"common": 10_000_000, "mythic": 1})
    assert exc.value.status == 400
    assert exc.value.code == "AUTO_WEIGHTS_UNREPRESENTABLE"


@pytest.mark.asyncio
async def test_c1_auto_drops_failure_preserves_existing_drops() -> None:
    async with SessionLocal() as db:
        admin = await _make_user(db, f"c1ad_{uuid.uuid4().hex[:6]}", role="admin")
        s = ItemSet(code=f"c1-{uuid.uuid4().hex[:6]}", name="C1", description="", status="draft")
        db.add(s)
        await db.flush()
        cs = Case(code=f"cc1-{uuid.uuid4().hex[:6]}", name="Case", kind="set", set_id=s.id, price=10)
        d1 = ItemDef(
            kind="board",
            set_id=s.id,
            code=f"b1-{uuid.uuid4().hex[:6]}",
            name="B1",
            rarity="common",
            value=10,
            asset={"type": "png", "image": "x.png", "exteriors": {}},
        )
        db.add_all([cs, d1])
        await db.flush()
        db.add(CaseDrop(case_id=cs.id, item_def_id=d1.id, weight=777))
        await db.commit()

        with patch("app.services.catalog_admin.auto_weights", side_effect=cases.AUTO_WEIGHTS_UNREPRESENTABLE):
            with pytest.raises(AppError) as exc:
                await catalog_admin.auto_drops(db, admin, cs.id, [], [])
            assert exc.value.code == "AUTO_WEIGHTS_UNREPRESENTABLE"

        drops = list((await db.scalars(select(CaseDrop).where(CaseDrop.case_id == cs.id))).all())
        assert [(d.item_def_id, d.weight) for d in drops] == [(d1.id, 777)]


# ---------- C2: disallow draft case for retired set ----------


@pytest.mark.asyncio
async def test_c2_create_case_rejects_retired_set_and_collection() -> None:
    from app.schemas.items import CaseCreateIn

    async with SessionLocal() as db:
        admin = await _make_user(db, f"c2ad_{uuid.uuid4().hex[:6]}", role="admin")
        ret = ItemSet(code=f"ret-{uuid.uuid4().hex[:6]}", name="Ret", description="", status="retired")
        dr = ItemSet(code=f"dr-{uuid.uuid4().hex[:6]}", name="Dr", description="", status="draft")
        db.add_all([ret, dr])
        await db.flush()
        coll = Collection(set_id=ret.id, code=f"rc-{uuid.uuid4().hex[:6]}", name="RC", description="")
        db.add(coll)
        await db.commit()

        with pytest.raises(AppError) as e1:
            await catalog_admin.create_case(
                db, admin, CaseCreateIn(code=f"cs1-{uuid.uuid4().hex[:6]}", name="S", kind="set", set_id=ret.id, price=10)
            )
        assert e1.value.status == 400 and e1.value.code == "DROP_ITEM_NOT_AVAILABLE"

        with pytest.raises(AppError) as e2:
            await catalog_admin.create_case(
                db, admin, CaseCreateIn(code=f"cs2-{uuid.uuid4().hex[:6]}", name="C", kind="collection", collection_id=coll.id, price=10)
            )
        assert e2.value.status == 400 and e2.value.code == "DROP_ITEM_NOT_AVAILABLE"

        ok_draft = await catalog_admin.create_case(
            db, admin, CaseCreateIn(code=f"cs3-{uuid.uuid4().hex[:6]}", name="D", kind="set", set_id=dr.id, price=10)
        )
        ok_custom = await catalog_admin.create_case(
            db, admin, CaseCreateIn(code=f"cs4-{uuid.uuid4().hex[:6]}", name="X", kind="custom", price=10)
        )
        assert ok_draft.status == "draft"
        assert ok_custom.status == "draft"


# ---------- C3 & C4: legacy clock settlement and neutral TIME_EXPIRED ----------


@pytest.mark.asyncio
async def test_c3_legacy_clock_settlement_and_idempotency() -> None:
    now = clock.now()
    async with SessionLocal() as db:
        w = await _make_user(db, f"c3w_{uuid.uuid4().hex[:6]}")
        b = await _make_user(db, f"c3b_{uuid.uuid4().hex[:6]}")
        g = Game(
            id=uuid.uuid4(),
            white_id=w.id,
            black_id=b.id,
            mode="dep",
            time_control="3+2",
            base_ms=180000,
            inc_ms=2000,
            status="active",
            fen=chess.STARTING_FEN,
            white_ms=180000,
            black_ms=180000,
            clock_running=False,
            turn_started_at=now - timedelta(seconds=30),
            white_elo_before=1200,
            black_elo_before=1200,
        )
        db.add(g)
        await db.commit()

        await games.forfeit(db, g, "white", now)
        await db.commit()
        assert g.white_ms == 150000
        ev = await db.scalar(
            select(GameEvent).where(GameEvent.game_id == g.id, GameEvent.kind == "game_over")
        )
        assert ev is not None and ev.white_ms == 150000

        # Аналогичный сценарий для принятия ничьей (do_draw_accept)
        g_draw = Game(
            id=uuid.uuid4(),
            white_id=w.id,
            black_id=b.id,
            mode="dep",
            time_control="3+2",
            base_ms=180000,
            inc_ms=2000,
            status="active",
            fen=chess.STARTING_FEN,
            white_ms=180000,
            black_ms=180000,
            clock_running=False,
            draw_offer_by="black",
            turn_started_at=now - timedelta(seconds=30),
            white_elo_before=1200,
            black_elo_before=1200,
        )
        db.add(g_draw)
        await db.commit()
        await games.do_draw_accept(db, w, g_draw.id, None, now)
        await db.commit()
        assert g_draw.white_ms == 150000
        ev_draw = await db.scalar(
            select(GameEvent).where(GameEvent.game_id == g_draw.id, GameEvent.kind == "game_over")
        )
        assert ev_draw is not None and ev_draw.white_ms == 150000

    # Проверка отсутствия двойного списания и сохранения паузы депа
    g_pause = Game(
        id=uuid.uuid4(),
        white_id=1,
        black_id=2,
        status="active",
        fen=chess.STARTING_FEN,
        white_ms=180000,
        black_ms=180000,
        clock_running=True,
        turn_started_at=now + timedelta(seconds=2),
    )
    games._settle_active_clock(g_pause, now)
    games._settle_active_clock(g_pause, now)
    assert g_pause.white_ms == 180000

    g_twice = Game(
        id=uuid.uuid4(),
        white_id=1,
        black_id=2,
        status="active",
        fen=chess.STARTING_FEN,
        white_ms=180000,
        black_ms=180000,
        clock_running=False,
        turn_started_at=now - timedelta(seconds=30),
    )
    games._settle_active_clock(g_twice, now)
    games._settle_active_clock(g_twice, now)
    assert g_twice.white_ms == 150000


@pytest.mark.asyncio
async def test_c4_time_expired_neutral_message_for_both_players() -> None:
    now = clock.now()
    async with SessionLocal() as db:
        w = await _make_user(db, f"c4w_{uuid.uuid4().hex[:6]}")
        b = await _make_user(db, f"c4b_{uuid.uuid4().hex[:6]}")
        g = Game(
            id=uuid.uuid4(),
            white_id=w.id,
            black_id=b.id,
            mode="dep",
            time_control="3+2",
            base_ms=180000,
            inc_ms=2000,
            status="active",
            fen=chess.STARTING_FEN,
            white_ms=100,
            black_ms=180000,
            clock_running=True,
            turn_started_at=now - timedelta(seconds=10),
            white_elo_before=1200,
            black_elo_before=1200,
        )
        db.add(g)
        await db.commit()

        for uid in (w.id, b.id):
            with pytest.raises(AppError) as exc:
                await games._guard_action(db, uid, g.id, None, now)
            assert exc.value.status == 400
            assert exc.value.code == "TIME_EXPIRED"
            assert exc.value.message == "Время одного из игроков вышло, дождитесь результата"


# ---------- C6: declined invite preserved after creator cancels ----------


@pytest.mark.asyncio
async def test_c6_decline_then_cancel_preserves_declined(client: AsyncClient) -> None:
    from app.core.sessions import create_session
    from app.config import settings as cfg

    now = clock.now()
    async with SessionLocal() as db:
        creator = await _make_user(db, f"c6c_{uuid.uuid4().hex[:6]}")
        recip = await _make_user(db, f"c6r_{uuid.uuid4().hex[:6]}")
        stranger = await _make_user(db, f"c6s_{uuid.uuid4().hex[:6]}")

        inv_decl = Invite(
            code="decl123456",
            creator_id=creator.id,
            target_user_id=recip.id,
            time_control="3+2",
            mode="dep",
            created_at=now,
            expires_at=now + timedelta(minutes=10),
        )
        inv_pend = Invite(
            code="pend123456",
            creator_id=creator.id,
            target_user_id=recip.id,
            time_control="3+2",
            mode="dep",
            created_at=now,
            expires_at=now + timedelta(minutes=10),
        )
        db.add_all([inv_decl, inv_pend])
        await db.flush()
        db.add_all([
            InviteDelivery(code=inv_decl.code, recipient_id=recip.id, status="pending", created_at=now),
            InviteDelivery(code=inv_pend.code, recipient_id=recip.id, status="pending", created_at=now),
        ])
        n_decl = Notification(
            user_id=recip.id,
            kind="match_invite",
            title="Inv1",
            body="x",
            href=f"/invite.html?code={inv_decl.code}",
            data={"invite_code": inv_decl.code},
            created_at=now,
        )
        n_pend = Notification(
            user_id=recip.id,
            kind="match_invite",
            title="Inv2",
            body="x",
            href=f"/invite.html?code={inv_pend.code}",
            data={"invite_code": inv_pend.code},
            created_at=now,
        )
        n_stranger = Notification(
            user_id=stranger.id,
            kind="match_invite",
            title="Other",
            body="x",
            href="/invite.html?code=othercode1",
            data={"invite_code": "othercode1"},
            created_at=now,
        )
        db.add_all([n_decl, n_pend, n_stranger])
        await db.flush()

        await social_matches.decline_invite_domain(db, inv_decl.code, recip, now=now)
        tok = await create_session(db, creator.id, None, None)
        await db.commit()
        n_decl_id, n_pend_id, n_stranger_id, recip_id = n_decl.id, n_pend.id, n_stranger.id, recip.id

    r1 = await client.delete(
        "/api/v1/invites/decl123456",
        headers={"Origin": "http://test"},
        cookies={cfg.cookie_name: tok},
    )
    r2 = await client.delete(
        "/api/v1/invites/pend123456",
        headers={"Origin": "http://test"},
        cookies={cfg.cookie_name: tok},
    )
    assert r1.status_code == 204 and r2.status_code == 204

    async with SessionLocal() as db:
        nd = await db.get(Notification, n_decl_id)
        np = await db.get(Notification, n_pend_id)
        ns = await db.get(Notification, n_stranger_id)
        info_decl = await social_matches.notification_action_info(db, recip_id, nd)
        info_pend = await social_matches.notification_action_info(db, recip_id, np)
        assert info_decl["action_state"] == "declined"
        assert info_decl["allowed_actions"] == []
        assert info_pend["action_state"] == "cancelled"
        assert info_pend["allowed_actions"] == []
        assert ns.data.get("invite_status") is None


# ---------- C7: create_invite synchronized with ban_user ----------


@pytest.mark.asyncio
async def test_c7_create_invite_race_with_ban(client: AsyncClient) -> None:
    from app.config import settings as cfg
    from app.core.sessions import create_session

    async with SessionLocal() as db:
        admin = await _make_user(db, f"c7ad_{uuid.uuid4().hex[:6]}", role="admin")
        victim = await _make_user(db, f"c7v_{uuid.uuid4().hex[:6]}")
        await ensure_loadout_complete(db, victim.id)
        tok = await create_session(db, victim.id, None, None)
        await db.commit()
        admin_id, victim_id = admin.id, victim.id

    async def do_ban():
        async with SessionLocal() as db:
            adm = await db.get(User, admin_id)
            await admin_users.ban_user(db, adm, victim_id, "test ban", clock.now())
            await db.commit()

    async def do_create():
        return await client.post(
            "/api/v1/invites",
            json={"time_control": "3+2", "mode": "dep"},
            headers={"Origin": "http://test"},
            cookies={cfg.cookie_name: tok},
        )

    ban_res, create_res = await asyncio.gather(do_ban(), do_create(), return_exceptions=True)
    assert not isinstance(ban_res, Exception), ban_res
    assert not isinstance(create_res, Exception), create_res
    assert create_res.status_code in (200, 401, 403)

    # Инвариант: после завершения бана у пользователя не остаётся живых инвайтов.
    now = clock.now()
    async with SessionLocal() as db:
        live_count = await db.scalar(
            select(text("COUNT(*)")).select_from(Invite).where(
                Invite.creator_id == victim_id,
                Invite.game_id.is_(None),
                Invite.expires_at > now,
            )
        )
        assert (live_count or 0) == 0


# ---------- C5: matchmaking requeue order (b before a for LPUSH) ----------


@pytest.mark.asyncio
@pytest.mark.parametrize("err_code", ["LOADOUT_INCOMPLETE", "USER_BANNED", "ALREADY_IN_GAME"])
async def test_c5_matchmaking_requeue_preserves_order(err_code: str) -> None:
    requeued: list[str] = []

    async def fake_requeue_front(queue_key, user_id, queue_val, ticket):
        requeued.append(str(user_id))

    async def fake_create_game(*args, **kwargs):
        raise AppError(400, err_code, err_code)

    async def fake_false(*args, **kwargs):
        return False

    async def fake_true(*args, **kwargs):
        return True

    async def fake_empty(*args, **kwargs):
        return set()

    async def fake_gen(*args, **kwargs):
        return 0

    with (
        patch("app.services.matchmaking._is_ticket_live", side_effect=fake_true),
        patch("app.services.matchmaking._user_games_count", side_effect=fake_gen),
        patch("app.services.matchmaking._is_blocked_pair", side_effect=fake_false),
        patch("app.services.matchmaking.create_game", side_effect=fake_create_game),
        patch("app.services.matchmaking.loadout_complete", side_effect=fake_true),
        patch("app.services.matchmaking._banned_ids", side_effect=fake_empty),
        patch("app.services.matchmaking._in_game_ids", side_effect=fake_empty),
        patch("app.services.matchmaking._requeue_front", side_effect=fake_requeue_front),
    ):
        handled = await matchmaking._match_pair(
            "10", "20", "3+2", clock.now(), "mm:queue:3+2:dep", "dep", a_ticket="10:0", b_ticket="20:0"
        )
    assert handled is True
    # LPUSH: сначала b (20), затем a (10), чтобы a остался впереди b.
    assert requeued == ["20", "10"]


# ---------- A1: mark_all_read consistency under concurrent new gift ----------


@pytest.mark.asyncio
async def test_a1_mark_all_read_does_not_read_concurrent_unseen_gift() -> None:
    async with SessionLocal() as db:
        user = await _make_user(db, f"a1c_{uuid.uuid4().hex[:6]}")
        other = await _make_user(db, f"a1co_{uuid.uuid4().hex[:6]}")
        listing_id, old_tr_id, old_ns_id, old_ng_id = await _seed_sale_and_gift(db, user.id, other.id)
        item_def = await db.scalar(select(ItemDef).limit(1))
        user_id, other_id, item_def_id = user.id, other.id, item_def.id

    # Перехватываем реальный mark_all_read прямо перед UPDATE notifications,
    # чтобы вставить новый подарок в независимой сессии.
    nonlocal_flag = {"done": False, "new_ng_id": None}

    async def run_real_test():
        sm = async_sessionmaker(engine, expire_on_commit=False)
        async with sm() as db:
            orig_exec = db.execute

            async def wrapped_exec(stmt, *args, **kwargs):
                sql_str = str(stmt)
                if "UPDATE notifications" in sql_str and not nonlocal_flag["done"]:
                    nonlocal_flag["done"] = True
                    async with sm() as side_db:
                        now = clock.now()
                        new_inv = InventoryItem(
                            user_id=user_id,
                            item_def_id=item_def_id,
                            wear=0.3,
                            source="admin_grant",
                            acquired_at=now,
                        )
                        side_db.add(new_inv)
                        await side_db.flush()
                        new_tr = ItemTransfer(
                            item_id=new_inv.id,
                            from_user_id=other_id,
                            to_user_id=user_id,
                            kind="gift",
                            seen=False,
                            created_at=now,
                        )
                        side_db.add(new_tr)
                        await side_db.flush()
                        new_ng = Notification(
                            user_id=user_id,
                            kind="gift",
                            title="Новый подарок",
                            body="Только что",
                            read=False,
                            data={"transfer_id": new_tr.id},
                            created_at=now,
                        )
                        side_db.add(new_ng)
                        await side_db.commit()
                        nonlocal_flag["new_ng_id"] = new_ng.id
                return await orig_exec(stmt, *args, **kwargs)

            db.execute = wrapped_exec
            await notifications.mark_all_read(db, user_id)
            await db.commit()

    await run_real_test()
    assert nonlocal_flag["done"] is True
    new_ng_id = nonlocal_flag["new_ng_id"]
    assert new_ng_id is not None

    async with SessionLocal() as db:
        assert (await db.get(Notification, old_ng_id)).read is True
        assert (await db.get(Notification, old_ns_id)).read is True
        assert (await db.get(Notification, new_ng_id)).read is False
