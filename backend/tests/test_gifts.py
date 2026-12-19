from datetime import datetime, timedelta

from sqlalchemy import select

import pytest

import app.core.clock as clock
from app.core.security import hash_password
from app.db import SessionLocal
from app.models import InventoryItem, User
from tests.conftest import give_cases, give_items


async def _user_id(login: str) -> int:
    async with SessionLocal() as db:
        return await db.scalar(select(User.id).where(User.login == login))


async def test_gift_flow(alice, bob) -> None:
    ids = await give_items("alice", ["genesis-wn"])
    item_id = ids[0]
    resp = await alice.put("/api/v1/loadout/wN", json={"inventory_item_id": item_id})
    assert resp.status_code == 200, resp.text

    inv_before = (await alice.get("/api/v1/inventory")).json()
    old_acquired = next(
        i["acquired_at"] for i in inv_before if i["id"] == item_id
    )

    resp = await alice.post(
        "/api/v1/gifts",
        json={
            "item_id": item_id,
            "to_login": "bob",
            "note": "с днём рождения",
        },
    )
    assert resp.status_code == 201, resp.text

    # Слот пуст.
    loadout = (await alice.get("/api/v1/loadout")).json()
    assert loadout["wN"]["bound"] is True

    # Предмет у bob, acquired_at обновлён.
    bob_id = await _user_id("bob")
    async with SessionLocal() as db:
        item = await db.get(InventoryItem, item_id)
        assert item is not None
        assert item.user_id == bob_id
        assert item.status == "owned"
        assert item.acquired_at > datetime.fromisoformat(old_acquired)

    # Непросмотренный подарок: unseen-count = 1.
    resp = await bob.get("/api/v1/me/gifts/unseen-count")
    assert resp.status_code == 200
    assert resp.json()["count"] == 1

    # Список входящих: seen=false, записка совпадает.
    resp = await bob.get("/api/v1/me/gifts?direction=in")
    assert resp.status_code == 200, resp.text
    items = resp.json()["items"]
    assert len(items) == 1
    gift = items[0]
    assert gift["item"]["id"] == item_id
    assert gift["from_login"] == "alice"
    assert gift["to_login"] == "bob"
    assert gift["note"] == "с днём рождения"
    assert gift["seen"] is False

    # Повторное чтение помечает seen; значение в первом ответе было «до».
    resp = await bob.get("/api/v1/me/gifts?direction=in")
    assert resp.json()["items"][0]["seen"] is True

    resp = await bob.get("/api/v1/me/gifts/unseen-count")
    assert resp.json()["count"] == 0

    # У отправителя — один исходящий.
    resp = await alice.get("/api/v1/me/gifts?direction=out")
    assert len(resp.json()["items"]) == 1


async def test_gift_errors(alice, bob, db) -> None:
    ids = await give_items("alice", ["genesis-wp"])

    # Себе.
    resp = await alice.post(
        "/api/v1/gifts", json={"item_id": ids[0], "to_login": "alice"}
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "CANNOT_GIFT_SELF"

    # Неизвестный логин.
    resp = await alice.post(
        "/api/v1/gifts", json={"item_id": ids[0], "to_login": "nobody"}
    )
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "USER_NOT_FOUND"

    # Забаненный получатель.
    async with SessionLocal() as ban_db:
        async with ban_db.begin():
            eve = User(
                login="eve",
                email="eve@example.com",
                password_hash=hash_password("password123"),
                is_banned=True,
            )
            ban_db.add(eve)
            await ban_db.flush()
    resp = await alice.post(
        "/api/v1/gifts", json={"item_id": ids[0], "to_login": "eve"}
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "RECIPIENT_BANNED"

    # Выставленный предмет.
    resp = await alice.post(
        "/api/v1/market/listings", json={"item_id": ids[0], "price": 10}
    )
    assert resp.status_code == 201, resp.text
    resp = await alice.post(
        "/api/v1/gifts", json={"item_id": ids[0], "to_login": "bob"}
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "ITEM_NOT_OWNED"

    # Записка 141 символ.
    resp = await alice.post(
        "/api/v1/gifts",
        json={"item_id": ids[0], "to_login": "bob", "note": "а" * 141},
    )
    assert resp.status_code == 422


async def test_gift_resets_trade_hold(alice, bob, frozen) -> None:
    from tests.conftest import set_setting

    await set_setting("trade_hold_hours", 24)
    ids = await give_items("alice", ["genesis-wp"])
    # Предмет получен alice двое суток назад.
    async with SessionLocal() as db:
        async with db.begin():
            item = await db.get(InventoryItem, ids[0])
            assert item is not None
            item.acquired_at = clock.now() - timedelta(days=2)

    resp = await alice.post(
        "/api/v1/gifts", json={"item_id": ids[0], "to_login": "bob"}
    )
    assert resp.status_code == 201, resp.text

    # bob сразу выставить не может: acquired_at обновлён при дарении.
    resp = await bob.post(
        "/api/v1/market/listings", json={"item_id": ids[0], "price": 10}
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "TRADE_HOLD"


async def test_gift_case(alice, bob) -> None:
    (case_item_id,) = await give_cases("alice", [1])
    resp = await alice.post(
        "/api/v1/gifts", json={"item_id": case_item_id, "to_login": "bob"}
    )
    assert resp.status_code == 201, resp.text

    # Кейс-предмет в инвентаре bob.
    resp = await bob.get("/api/v1/inventory?kind=case")
    assert resp.status_code == 200, resp.text
    inv = resp.json()
    assert len(inv) == 1
    assert inv[0]["id"] == case_item_id
    assert inv[0]["case"]["id"] == 1

    # В списке подарков лот-кейс.
    assert (await bob.get("/api/v1/notifications/unread-count")).json()["count"] >= 1
    resp = await bob.get("/api/v1/me/gifts?direction=in")
    assert resp.status_code == 200, resp.text
    assert (await bob.get("/api/v1/notifications/unread-count")).json()["count"] == 0
    items = resp.json()["items"]
    assert len(items) == 1
    gift = items[0]
    assert gift["item"]["id"] == case_item_id
    assert gift["item"]["kind"] == "case"
    assert gift["item"]["case"]["id"] == 1
    assert gift["item"]["def"] is None


async def test_gift_base_item(alice, bob) -> None:
    inv = (await alice.get("/api/v1/inventory")).json()
    base_id = next(i["id"] for i in inv if i["source"] == "base" and i["bound"] is True)
    resp = await alice.post(
        "/api/v1/gifts", json={"item_id": base_id, "to_login": "bob"}
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "ITEM_BOUND"


async def test_read_all_marks_gifts_seen_and_sales_seen(alice, bob) -> None:
    from tests.conftest import set_balance

    gift_ids = await give_items("alice", ["genesis-wp"])
    sale_ids = await give_items("alice", ["genesis-bp"])
    assert (
        await alice.post("/api/v1/gifts", json={"item_id": gift_ids[0], "to_login": "bob"})
    ).status_code == 201
    assert (await bob.get("/api/v1/me/gifts/unseen-count")).json()["count"] == 1

    assert (await bob.post("/api/v1/notifications/read-all")).status_code == 204
    assert (await bob.get("/api/v1/me/gifts/unseen-count")).json()["count"] == 0

    listing = await alice.post("/api/v1/market/listings", json={"item_id": sale_ids[0], "price": 100})
    assert listing.status_code == 201
    await set_balance("bob", 1000)
    assert (await bob.post(f"/api/v1/market/listings/{listing.json()['id']}/buy")).status_code == 200
    assert (await alice.post("/api/v1/notifications/read-all")).status_code == 204
    assert (await alice.get("/api/v1/me/sales/unseen")).json()["sales"] == []


async def test_gifts_pagination_does_not_mark_newer_unseen(alice, bob) -> None:
    ids = await give_items("alice", ["genesis-wp", "genesis-bp"])
    r1 = await alice.post("/api/v1/gifts", json={"item_id": ids[0], "to_login": "bob", "note": "old"})
    assert r1.status_code == 201, r1.text
    r2 = await alice.post("/api/v1/gifts", json={"item_id": ids[1], "to_login": "bob", "note": "new"})
    assert r2.status_code == 201, r2.text
    out_items = (await alice.get("/api/v1/me/gifts?direction=out")).json()["items"]
    newer_id = next(g["id"] for g in out_items if g["note"] == "new")

    # Запрашиваем старую страницу (before_id = newer_id): возвращается только первый подарок.
    page_old = await bob.get(f"/api/v1/me/gifts?direction=in&before_id={newer_id}&limit=10")
    assert page_old.status_code == 200, page_old.text
    assert [g["note"] for g in page_old.json()["items"]] == ["old"]

    # Новый подарок и его уведомление остаются непросмотренными/непрочитанными.
    assert (await bob.get("/api/v1/me/gifts/unseen-count")).json()["count"] == 1
    assert (await bob.get("/api/v1/notifications/unread-count")).json()["count"] == 1

    # Первая страница (before_id=None) помечает оставшийся новый подарок и уведомление.
    page_new = await bob.get("/api/v1/me/gifts?direction=in&limit=1")
    assert page_new.status_code == 200, page_new.text
    assert [g["note"] for g in page_new.json()["items"]] == ["new"]
    assert (await bob.get("/api/v1/me/gifts/unseen-count")).json()["count"] == 0
    assert (await bob.get("/api/v1/notifications/unread-count")).json()["count"] == 0
