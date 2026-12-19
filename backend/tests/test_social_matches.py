import uuid
from datetime import timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import select

import app.core.clock as clock
from app.models import ActivePlayer, Game, Invite, User
from app.models.social import Friendship, InviteDelivery, Notification
from app.services.social_matches import notification_action_info
from tests.conftest import start_game


@pytest.mark.asyncio
async def test_rematch_and_targeted_invite_lifecycle(
    alice: AsyncClient, bob: AsyncClient, carol: AsyncClient, db, rng, frozen
):
    # 1. Play real game via start_game fixture and resign
    game_id = await start_game(alice, bob, rng, "3+2")
    resp_resign = await bob.post(f"/api/v1/games/{game_id}/resign")
    assert resp_resign.status_code == 200

    # Ensure finished game
    game = await db.get(Game, uuid.UUID(game_id))
    assert game.status == "finished"

    # Non-participant (Carol) cannot request rematch
    resp = await carol.post(f"/api/v1/games/{game_id}/rematch")
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "GAME_NOT_FOUND"

    # Alice requests rematch -> 200
    resp_rematch = await alice.post(f"/api/v1/games/{game_id}/rematch")
    assert resp_rematch.status_code == 200, resp_rematch.text
    data = resp_rematch.json()
    code = data["code"]
    assert data["status"] == "sent"

    # Idempotent repeated live request
    resp_repeat = await alice.post(f"/api/v1/games/{game_id}/rematch")
    assert resp_repeat.status_code == 200
    assert resp_repeat.json()["code"] == code

    # Targeted rematch cannot be claimed by third party (Carol)
    resp_carol = await carol.post(f"/api/v1/invites/{code}/accept")
    assert resp_carol.status_code == 403
    assert resp_carol.json()["error"]["code"] == "FORBIDDEN"

    bob_user = (await db.scalars(select(User).where(User.login == "bob"))).one()
    notif = (
        await db.scalars(
            select(Notification).where(
                Notification.user_id == bob_user.id, Notification.kind == "match_invite"
            )
        )
    ).first()
    assert notif is not None
    info = await notification_action_info(db, bob_user.id, notif)
    assert info["action_state"] == "pending"
    assert "accept" in info["allowed_actions"]
    assert "decline" in info["allowed_actions"]

    # Bob declines rematch invite
    resp_dec = await bob.post(f"/api/v1/invites/{code}/decline")
    assert resp_dec.status_code == 204

    # Now Bob cannot accept declined invite
    resp_acc = await bob.post(f"/api/v1/invites/{code}/accept")
    assert resp_acc.status_code == 400
    assert resp_acc.json()["error"]["code"] == "INVITE_DECLINED"

    info_after_decline = await notification_action_info(db, bob_user.id, notif)
    assert info_after_decline["action_state"] == "declined"
    assert info_after_decline["allowed_actions"] == []


@pytest.mark.asyncio
async def test_rematch_acceptance_copies_time_control_and_opponent(
    alice: AsyncClient, bob: AsyncClient, db, rng, frozen
):
    game_id = await start_game(alice, bob, rng, "5+0")
    await alice.post(f"/api/v1/games/{game_id}/resign")

    resp = await bob.post(f"/api/v1/games/{game_id}/rematch")
    assert resp.status_code == 200
    code = resp.json()["code"]

    alice_user = (await db.scalars(select(User).where(User.login == "alice"))).one()
    bob_user = (await db.scalars(select(User).where(User.login == "bob"))).one()

    # Alice accepts
    resp_acc = await alice.post(f"/api/v1/invites/{code}/accept")
    assert resp_acc.status_code == 200
    new_game_id = resp_acc.json()["game_id"]

    new_game = await db.get(Game, uuid.UUID(new_game_id))
    assert new_game.time_control == "5+0"
    assert set([new_game.white_id, new_game.black_id]) == set([alice_user.id, bob_user.id])


@pytest.mark.asyncio
async def test_rematch_active_denied_and_abort_disabled(
    alice: AsyncClient, bob: AsyncClient, db, rng
):
    # Active game rematch denied
    game_id = await start_game(alice, bob, rng, "3+2")
    resp = await alice.post(f"/api/v1/games/{game_id}/rematch")
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "GAME_NOT_FINISHED"

    # Abort disabled
    resp_abort_call = await alice.post(f"/api/v1/games/{game_id}/abort")
    assert resp_abort_call.status_code == 400
    assert resp_abort_call.json()["error"]["code"] == "ABORT_NOT_ALLOWED"

    # Resign finishes game
    assert (await alice.post(f"/api/v1/games/{game_id}/resign")).status_code == 200
    game = await db.get(Game, uuid.UUID(game_id))
    assert game.status == "finished"


@pytest.mark.asyncio
async def test_notification_ownership_and_stale_requests(
    alice: AsyncClient, bob: AsyncClient, carol: AsyncClient, db, frozen
):
    alice_user = (await db.scalars(select(User).where(User.login == "alice"))).one()
    bob_user = (await db.scalars(select(User).where(User.login == "bob"))).one()

    # Alice creates a notification for Bob
    notif = Notification(
        user_id=bob_user.id,
        kind="friend_request",
        title="Запрос в друзья",
        body="alice хочет в друзья",
        href="/friends.html",
        data={"actor_id": alice_user.id},
        read=False,
        created_at=clock.now(),
    )
    db.add(notif)
    await db.commit()

    # 1. Carol cannot act on Bob's notification (ownership check)
    resp = await carol.post(f"/api/v1/notifications/{notif.id}/action", json={"action": "accept"})
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "NOTIFICATION_NOT_FOUND"

    # 2. Bob cannot accept when no actual friendship exists (stale notification)
    resp_stale = await bob.post(f"/api/v1/notifications/{notif.id}/action", json={"action": "accept"})
    assert resp_stale.status_code == 400
    assert resp_stale.json()["error"]["code"] == "ACTION_NOT_ALLOWED"


@pytest.mark.asyncio
async def test_notification_actions_used_and_expired(
    alice: AsyncClient, bob: AsyncClient, db, frozen
):
    bob_user = (await db.scalars(select(User).where(User.login == "bob"))).one()
    alice_user = (await db.scalars(select(User).where(User.login == "alice"))).one()

    resp = await alice.post("/api/v1/invites", json={"time_control": "3+2"})
    code = resp.json()["code"]

    notif = Notification(
        user_id=bob_user.id,
        kind="match_invite",
        title="Приглашение",
        body="приглашение",
        href=f"/invite.html?code={code}",
        data={"actor_id": alice_user.id, "invite_code": code},
        read=False,
        created_at=clock.now(),
    )
    db.add(notif)
    await db.commit()

    # Expire invite
    frozen.advance(601)
    info = await notification_action_info(db, bob_user.id, notif)
    assert info["action_state"] == "expired"
    assert info["allowed_actions"] == []

    # Attempt to act on expired invite
    resp_act = await bob.post(f"/api/v1/notifications/{notif.id}/action", json={"action": "accept"})
    assert resp_act.status_code == 400
    assert resp_act.json()["error"]["code"] == "ACTION_NOT_ALLOWED"


@pytest.mark.asyncio
async def test_rematch_rollback_on_notify_failure(
    alice: AsyncClient, bob: AsyncClient, db, rng, monkeypatch
):
    game_id = await start_game(alice, bob, rng, "3+2")
    await bob.post(f"/api/v1/games/{game_id}/resign")

    from app.services import social_matches

    async def fail_notify(*args, **kwargs):
        raise RuntimeError("Notify broker unavailable")

    monkeypatch.setattr(social_matches, "notify", fail_notify)

    with pytest.raises(RuntimeError, match="Notify broker unavailable"):
        await alice.post(f"/api/v1/games/{game_id}/rematch")

    # Ensure transaction rolled back
    invites = (
        await db.scalars(select(Invite).where(Invite.source_game_id == uuid.UUID(game_id)))
    ).all()
    assert len(invites) == 0


@pytest.mark.asyncio
async def test_rematch_muted_notifications_succeeds(
    alice: AsyncClient, bob: AsyncClient, db, rng, monkeypatch
):
    game_id = await start_game(alice, bob, rng, "3+2")
    await bob.post(f"/api/v1/games/{game_id}/resign")

    from app.services import social_matches

    async def muted_notify(*args, **kwargs):
        return None

    monkeypatch.setattr(social_matches, "notify", muted_notify)

    resp = await alice.post(f"/api/v1/games/{game_id}/rematch")
    assert resp.status_code == 200
    assert resp.json()["status"] == "sent"


async def test_old_friend_notification_cannot_accept_recreated_request(alice, bob):
    await alice.post('/api/v1/friends/requests', json={'login': 'bob'})
    old = (await bob.get('/api/v1/notifications')).json()['items'][0]
    actor_id = old['data']['actor_id']
    await bob.delete(f'/api/v1/friends/requests/{actor_id}')
    await alice.post('/api/v1/friends/requests', json={'login': 'bob'})
    response = await bob.post(f"/api/v1/notifications/{old['id']}/action", json={'action': 'accept'})
    assert response.status_code == 400, response.text
    assert response.json()['error']['code'] == 'ACTION_NOT_ALLOWED'
    assert (await bob.get('/api/v1/friends')).json()['items'] == []
    assert len((await bob.get('/api/v1/friends/requests')).json()['incoming']) == 1


@pytest.mark.asyncio
async def test_social_regressions_invites_rematch_blocks_and_bounds(
    alice: AsyncClient, bob: AsyncClient, carol: AsyncClient, rng
):
    # 1. POST /invites возвращает time_control; повторный send после decline -> 400 INVITE_DECLINED.
    await alice.post("/api/v1/friends/requests", json={"login": "bob"})
    alice_id = (await alice.get("/api/v1/me")).json()["id"]
    await bob.post(f"/api/v1/friends/requests/{alice_id}/accept")
    # Принятие через /friends помечает уведомление friend_request прочитанным.
    assert (await bob.get("/api/v1/notifications/unread-count")).json()["count"] == 0

    inv = await alice.post("/api/v1/invites", json={"time_control": "5+0", "mode": "classic"})
    assert inv.status_code == 200
    assert inv.json()["time_control"] == "5+0"
    code = inv.json()["code"]
    bob_id = (await bob.get("/api/v1/me")).json()["id"]
    assert (await alice.post(f"/api/v1/invites/{code}/send", json={"friend_id": bob_id})).status_code == 200
    assert (await bob.post(f"/api/v1/invites/{code}/decline")).status_code == 204
    resend = await alice.post(f"/api/v1/invites/{code}/send", json={"friend_id": bob_id})
    assert resend.status_code == 400
    assert resend.json()["error"]["code"] == "INVITE_DECLINED"

    # 2. Rematch проверяет блокировку до ALREADY_IN_GAME (нет оракула приватности).
    game_id = await start_game(alice, bob, rng, "3+2")
    await bob.post(f"/api/v1/games/{game_id}/resign")
    await bob.post("/api/v1/me/blocks", json={"login": "alice"})
    await start_game(bob, carol, rng, "3+2")
    rem = await alice.post(f"/api/v1/games/{game_id}/rematch")
    assert rem.status_code == 403
    assert rem.json()["error"]["code"] == "CONTACT_BLOCKED"

    # 3. Выход за int64/int32 или наивный datetime -> 422, а не 500.
    assert (await alice.post("/api/v1/notifications/99999999999999999999/read")).status_code == 422
    assert (await alice.get(f"/api/v1/games/{game_id}/events?after_seq=3000000000")).status_code == 422
    assert (await alice.get("/api/v1/me/games?before=2026-01-01T00:00:00")).status_code == 422
    assert (await alice.post("/api/v1/invites/abc%00/accept")).status_code == 404
    assert (await alice.get("/api/v1/users/bob%00")).status_code == 404
    assert (await alice.get("/api/v1/market?def_id=3000000000")).status_code == 422
    assert (await alice.get("/api/v1/market?set=%00")).status_code == 422


@pytest.mark.asyncio
async def test_mutual_rematch_closes_other_and_cancel_clears_unread(
    alice: AsyncClient, bob: AsyncClient, rng
):
    await alice.post("/api/v1/friends/requests", json={"login": "bob"})
    alice_id = (await alice.get("/api/v1/me")).json()["id"]
    bob_id = (await bob.get("/api/v1/me")).json()["id"]
    await bob.post(f"/api/v1/friends/requests/{alice_id}/accept")

    # M15: отмена инвайта помечает непрочитанные уведомления прочитанными.
    inv = await alice.post("/api/v1/invites", json={"time_control": "3+2"})
    assert inv.status_code == 200
    inv_code = inv.json()["code"]
    assert (await alice.post(f"/api/v1/invites/{inv_code}/send", json={"friend_id": bob_id})).status_code == 200
    assert (await bob.get("/api/v1/notifications/unread-count")).json()["count"] == 1
    assert (await alice.delete(f"/api/v1/invites/{inv_code}")).status_code == 204
    assert (await bob.get("/api/v1/notifications/unread-count")).json()["count"] == 0

    # M14: взаимный реванш создаёт 2 инвайта, принятие одного закрывает второй.
    game1 = await start_game(alice, bob, rng)
    await bob.post(f"/api/v1/games/{game1}/resign")
    r_a = await alice.post(f"/api/v1/games/{game1}/rematch")
    r_b = await bob.post(f"/api/v1/games/{game1}/rematch")
    assert r_a.status_code == 200 and r_b.status_code == 200
    code_a = r_a.json()["code"]
    code_b = r_b.json()["code"]
    acc = await alice.post(f"/api/v1/invites/{code_b}/accept")
    assert acc.status_code == 200
    game2 = acc.json()["game_id"]
    await bob.post(f"/api/v1/games/{game2}/resign")
    stale = await bob.post(f"/api/v1/invites/{code_a}/accept")
    assert stale.status_code == 400
    assert stale.json()["error"]["code"] == "INVITE_EXPIRED"


@pytest.mark.asyncio
async def test_block_invalidates_pending_invite_and_dnd_persists_in_game(
    alice: AsyncClient, bob: AsyncClient, rng
):
    from app.db import SessionLocal
    from app.redis import redis_client
    from app.services.social_settings import batch_get_presence

    alice_id = (await alice.get("/api/v1/me")).json()["id"]
    bob_id = (await bob.get("/api/v1/me")).json()["id"]
    await alice.post("/api/v1/friends/requests", json={"login": "bob"})
    await bob.post(f"/api/v1/friends/requests/{alice_id}/accept")

    inv = await alice.post("/api/v1/invites", json={"time_control": "3+2"})
    code = inv.json()["code"]
    assert (await alice.post(f"/api/v1/invites/{code}/send", json={"friend_id": bob_id})).status_code == 200
    assert (await bob.get("/api/v1/notifications/unread-count")).json()["count"] >= 1

    # H6: блок отменяет инвайт (нельзя принять даже после разблокировки) и чистит unread-count.
    assert (await bob.post("/api/v1/me/blocks", json={"login": "alice"})).status_code == 204
    assert (await bob.get("/api/v1/notifications/unread-count")).json()["count"] == 0
    assert (await bob.delete(f"/api/v1/me/blocks/{alice_id}")).status_code == 204
    stale = await bob.post(f"/api/v1/invites/{code}/accept")
    assert stale.status_code == 400
    assert stale.json()["error"]["code"] in ("INVITE_DECLINED", "INVITE_EXPIRED")

    # M13: DND сохраняется при активной игре даже без Redis heartbeat.
    await alice.patch("/api/v1/me/social-settings", json={"presence_mode": "dnd"})
    game_id = await start_game(alice, bob, rng)
    await redis_client.delete(f"presence:{alice_id}")
    async with SessionLocal() as db:
        pres = await batch_get_presence(db, [alice_id])
    assert pres[alice_id] == ("dnd", game_id)


@pytest.mark.asyncio
async def test_banned_blocked_profile_and_invite_rate_limit(
    alice: AsyncClient, bob: AsyncClient, admin: AsyncClient
):
    bob_id = (await bob.get("/api/v1/me")).json()["id"]
    assert (await alice.post("/api/v1/me/blocks", json={"login": "bob"})).status_code == 204
    assert (await admin.post(f"/api/v1/admin/users/{bob_id}/ban", json={"reason": "t"})).status_code == 200

    # L8: blocked_by_me остаётся True для забаненного пользователя.
    prof = await alice.get("/api/v1/users/bob/social")
    assert prof.status_code == 200
    assert prof.json()["blocked_by_me"] is True
    assert prof.json()["relationship"] == "unavailable"

    # L2: POST /invites ограничен 20/мин.
    statuses = [(await alice.post("/api/v1/invites", json={"time_control": "3+2"})).status_code for _ in range(21)]
    assert statuses[:20] == [200] * 20
    assert statuses[20] == 429


@pytest.mark.asyncio
async def test_concurrent_block_with_decline_and_cancel_public_invite(
    alice: AsyncClient, bob: AsyncClient
):
    import asyncio
    from app.api.invites import cancel_invite
    from app.db import SessionLocal
    from app.models import User
    from app.services.social_matches import decline_invite_domain
    from app.services.social_settings import block_user
    from sqlalchemy import select

    alice_id = (await alice.get("/api/v1/me")).json()["id"]
    bob_id = (await bob.get("/api/v1/me")).json()["id"]
    await alice.post("/api/v1/friends/requests", json={"login": "bob"})
    await bob.post(f"/api/v1/friends/requests/{alice_id}/accept")

    async with SessionLocal() as db:
        alice_u = await db.get(User, alice_id)
        bob_u = await db.get(User, bob_id)
        assert alice_u is not None and bob_u is not None

    # 1. block_user + decline_invite_domain на публичном инвайте с InviteDelivery
    inv1 = await alice.post("/api/v1/invites", json={"time_control": "3+2"})
    code1 = inv1.json()["code"]
    assert (await alice.post(f"/api/v1/invites/{code1}/send", json={"friend_id": bob_id})).status_code == 200

    async def do_block():
        async with SessionLocal() as db:
            async with db.begin():
                await block_user(db, bob_id, "alice")

    async def do_decline():
        async with SessionLocal() as db:
            async with db.begin():
                try:
                    await decline_invite_domain(db, code1, bob_u)
                except Exception as exc:
                    assert getattr(exc, "code", None) in ("INVITE_EXPIRED", "INVITE_ALREADY_HANDLED")

    await asyncio.gather(do_block(), do_decline())

    # 2. block_user + cancel_invite на публичном инвайте с InviteDelivery
    assert (await bob.delete(f"/api/v1/me/blocks/{alice_id}")).status_code == 204
    await alice.post("/api/v1/friends/requests", json={"login": "bob"})
    await bob.post(f"/api/v1/friends/requests/{alice_id}/accept")
    inv2 = await alice.post("/api/v1/invites", json={"time_control": "3+2"})
    code2 = inv2.json()["code"]
    assert (await alice.post(f"/api/v1/invites/{code2}/send", json={"friend_id": bob_id})).status_code == 200

    async def do_cancel():
        async with SessionLocal() as db:
            async with db.begin():
                await cancel_invite(code2, alice_u, db)

    await asyncio.gather(do_block(), do_cancel())


@pytest.mark.asyncio
async def test_stale_user_banned_rejected_in_send_invite_and_rematch(
    alice: AsyncClient, bob: AsyncClient, rng
):
    import uuid
    from app.api.invites import SendInviteIn, send_invite
    from app.core.errors import AppError
    from app.db import SessionLocal
    from app.models import User
    from app.services.social_matches import create_rematch_domain

    alice_id = (await alice.get("/api/v1/me")).json()["id"]
    bob_id = (await bob.get("/api/v1/me")).json()["id"]
    await alice.post("/api/v1/friends/requests", json={"login": "bob"})
    await bob.post(f"/api/v1/friends/requests/{alice_id}/accept")

    game_id = await start_game(alice, bob, rng)
    await bob.post(f"/api/v1/games/{game_id}/resign")

    inv = await alice.post("/api/v1/invites", json={"time_control": "3+2"})
    code = inv.json()["code"]

    # Снимаем объект alice (is_banned=False) и баним напрямую в БД.
    stale_alice = User(
        id=alice_id,
        login="alice",
        email="alice@example.com",
        password_hash="x",
        is_banned=False,
    )
    async with SessionLocal() as db:
        async with db.begin():
            u = await db.get(User, alice_id)
            assert u is not None
            u.is_banned = True

    async with SessionLocal() as db:
        async with db.begin():
            with pytest.raises(AppError) as exc_inv:
                await send_invite(code, SendInviteIn(friend_id=bob_id), stale_alice, db)
            assert exc_inv.value.status == 403
            assert exc_inv.value.code == "USER_BANNED"

    async with SessionLocal() as db:
        async with db.begin():
            with pytest.raises(AppError) as exc_rem:
                await create_rematch_domain(db, uuid.UUID(game_id), stale_alice)
            assert exc_rem.value.status == 403
            assert exc_rem.value.code == "USER_BANNED"


@pytest.mark.asyncio
async def test_rate_limit_applies_to_failing_invite_and_rematch_requests(
    alice: AsyncClient, bob: AsyncClient
):
    import uuid

    bob_id = (await bob.get("/api/v1/me")).json()["id"]
    # send_invite на несуществующий код -> первые 20 дают 404, 21-й даёт 429.
    send_statuses = [
        (await alice.post("/api/v1/invites/nosuchcode/send", json={"friend_id": bob_id})).status_code
        for _ in range(21)
    ]
    assert send_statuses[:20] == [404] * 20
    assert send_statuses[20] == 429

    # create_rematch на несуществующую партию -> первые 10 дают 404, 11-й даёт 429.
    missing_gid = str(uuid.uuid4())
    rematch_statuses = [
        (await alice.post(f"/api/v1/games/{missing_gid}/rematch")).status_code
        for _ in range(11)
    ]
    assert rematch_statuses[:10] == [404] * 10
    assert rematch_statuses[10] == 429
