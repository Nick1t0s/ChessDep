"""Browser regression tests for audit fixes A2, A3, B1-B7."""

import argparse
import functools
import json
import os
import threading
from datetime import datetime, timedelta, timezone
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from playwright.sync_api import sync_playwright


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        pass


def start_server(frontend_dir: Path):
    handler = functools.partial(QuietHandler, directory=str(frontend_dir))
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    return httpd, port


def finished_game_state(game_id: str, you: str = "black"):
    return {
        "id": game_id,
        "version": 5,
        "status": "finished",
        "mode": "dep",
        "time_control": "3+2",
        "you": you,
        "turn": "white",
        "ply": 6,
        "board": [],
        "legal_moves": [],
        "check_square": None,
        "last_action": None,
        "clocks": {
            "white_ms": 175000,
            "black_ms": 170000,
            "running": None,
            "server_time_ms": int(datetime.now(timezone.utc).timestamp() * 1000),
            "paused_until_ms": None,
        },
        "deps": {"limit": 10, "white_used": 0, "black_used": 0, "used_this_turn": False},
        "draw_offer_by": None,
        "result": "white",
        "end_reason": "resign",
        "players": {
            "white": {"login": "playerA", "elo": 1200, "loadout": {}},
            "black": {"login": "playerB", "elo": 1200, "loadout": {}},
        },
    }


def active_game_state(game_id: str, version: int = 1, white_ms: int = 180000):
    return {
        "id": game_id,
        "version": version,
        "status": "active",
        "mode": "dep",
        "time_control": "3+2",
        "you": "white",
        "turn": "white",
        "ply": 0,
        "board": [{"square": "e2", "color": "white", "piece": "P"}],
        "legal_moves": ["e2e4"],
        "check_square": None,
        "last_action": None,
        "clocks": {
            "white_ms": white_ms,
            "black_ms": 180000,
            "running": "white",
            "server_time_ms": int(datetime.now(timezone.utc).timestamp() * 1000),
            "paused_until_ms": None,
        },
        "deps": {"limit": 10, "white_used": 0, "black_used": 0, "used_this_turn": False},
        "draw_offer_by": None,
        "result": None,
        "end_reason": None,
        "players": {
            "white": {"login": "playerB", "elo": 1200, "loadout": {}},
            "black": {"login": "playerA", "elo": 1200, "loadout": {}},
        },
    }


def common_me_routes(route, role: str = "user", balance: int = 500):
    url = route.request.url
    if "/api/v1/me/social-settings" in url:
        route.fulfill(status=200, content_type="application/json", body=json.dumps({
            "presence_mode": "online", "match_invites": "all",
            "notifications": {
                "friend_request": True, "friend_accepted": True,
                "match_invite": True, "market_sale": True, "gift": True,
            },
        }))
        return True
    if "/api/v1/me/gifts/unseen-count" in url:
        route.fulfill(status=200, content_type="application/json", body=json.dumps({"count": 0}))
        return True
    if "/api/v1/me/presence" in url:
        route.fulfill(status=200, content_type="application/json", body=json.dumps({"presence": "online"}))
        return True
    if url.endswith("/api/v1/me") or "/api/v1/me?" in url:
        route.fulfill(status=200, content_type="application/json", body=json.dumps({
            "id": 2, "login": "playerB", "email": "b@t.local", "role": role,
            "balance": balance, "elo": 1200, "is_banned": False,
        }))
        return True
    if "/api/v1/users/" in url:
        route.fulfill(status=200, content_type="application/json", body=json.dumps({
            "id": 1, "login": "playerA", "relationship": "none",
            "blocked_by_me": False, "presence": "online", "game_id": None,
        }))
        return True
    return False


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default=".")
    parser.add_argument("--artifacts", required=True)
    parser.add_argument("--executable-path", default=os.environ.get("CHROMIUM_PATH"))
    args = parser.parse_args()

    artifacts = Path(args.artifacts)
    artifacts.mkdir(parents=True, exist_ok=True)
    httpd, port = start_server(Path(args.root) / "frontend")
    base = f"http://127.0.0.1:{port}"
    gid = "00000000-0000-0000-0000-000000000001"
    next_gid = "00000000-0000-0000-0000-000000000002"

    results = []
    with sync_playwright() as p:
        browser = (
            p.chromium.launch(executable_path=args.executable_path)
            if args.executable_path
            else p.chromium.launch()
        )

        def new_ctx(w=1280, h=800):
            return browser.new_context(viewport={"width": w, "height": h})

        # --- A2: Incoming rematch inside game-over modal + screenshots ---
        ctx = new_ctx(1280, 800)
        page = ctx.new_page()
        page_errors = []
        page.on("pageerror", lambda e: page_errors.append(str(e)))
        state = {"incoming": {
            "code": "rematch001",
            "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
            "from_login": "playerA",
            "time_control": "3+2",
            "mode": "dep",
            "notification_id": 50,
        }, "decline_calls": 0, "accept_calls": 0}

        def handle_a2(route):
            url = route.request.url
            if common_me_routes(route):
                return
            if f"/api/v1/games/{gid}/rematch/incoming" in url:
                return route.fulfill(status=200, content_type="application/json", body=json.dumps({"invite": state["incoming"]}))
            if f"/api/v1/games/{gid}/events" in url:
                return route.fulfill(status=200, content_type="application/json", body=json.dumps({"events": []}))
            if f"/api/v1/games/{gid}/chat" in url:
                return route.fulfill(status=200, content_type="application/json", body=json.dumps({"items": [], "next_cursor": None}))
            if f"/api/v1/games/{gid}" in url:
                return route.fulfill(status=200, content_type="application/json", body=json.dumps(finished_game_state(gid)))
            if "/api/v1/invites/rematch001/decline" in url:
                state["decline_calls"] += 1
                state["incoming"] = None
                return route.fulfill(status=204)
            if "/api/v1/invites/rematch002/accept" in url:
                state["accept_calls"] += 1
                return route.fulfill(status=200, content_type="application/json", body=json.dumps({"game_id": next_gid}))
            if f"/api/v1/games/{next_gid}" in url:
                return route.fulfill(status=200, content_type="application/json", body=json.dumps(active_game_state(next_gid)))
            if "/api/v1/notifications" in url:
                return route.fulfill(status=200, content_type="application/json", body=json.dumps({"items": [], "next_cursor": None, "unread_count": 0}))
            return route.fulfill(status=200, content_type="application/json", body="{}")

        page.route("**/api/v1/**", handle_a2)
        page.route_web_socket("**/ws/**", lambda ws: ws.send(json.dumps({"type": "state", "data": finished_game_state(gid)})))
        page.goto(f"{base}/game.html?id={gid}")
        page.wait_for_selector(".incoming-rematch:not([hidden])", timeout=5000)
        assert "Соперник предлагает реванш" in page.locator(".incoming-rematch-title").inner_text()
        page.screenshot(path=str(artifacts / "a2_rematch_1280x800.png"))
        page.set_viewport_size({"width": 390, "height": 844})
        page.wait_for_timeout(150)
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1"), "horizontal overflow 390"
        page.screenshot(path=str(artifacts / "a2_rematch_390x844.png"))
        page.set_viewport_size({"width": 320, "height": 568})
        page.wait_for_timeout(150)
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1"), "horizontal overflow 320"
        page.screenshot(path=str(artifacts / "a2_rematch_320x568.png"))

        # Decline hides block
        page.locator(".incoming-rematch-decline").click()
        page.wait_for_selector(".incoming-rematch[hidden]", state="attached", timeout=5000)
        assert state["decline_calls"] == 1

        # Arriving after open via notifications event + accept
        state["incoming"] = {
            "code": "rematch002",
            "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
            "from_login": "playerA",
            "time_control": "3+2",
            "mode": "dep",
            "notification_id": 51,
        }
        page.evaluate("window.dispatchEvent(new CustomEvent('chessdep:notifications-polled', { detail: { items: [], count: 0 } }))")
        page.wait_for_selector(".incoming-rematch:not([hidden])", timeout=5000)
        page.locator(".incoming-rematch-accept").click()
        page.wait_for_url(f"**/game.html?id={next_gid}", timeout=5000)
        assert state["accept_calls"] == 1
        assert not page_errors, page_errors
        results.append("A2_rematch_open_arrive_decline_accept_viewports: PASS")
        ctx.close()

        # --- A2b: Spectator sees no incoming rematch ---
        ctx = new_ctx(1280, 800)
        page = ctx.new_page()
        spec_calls = {"incoming": 0}
        def handle_spec(route):
            url = route.request.url
            if common_me_routes(route):
                return
            if "/rematch/incoming" in url:
                spec_calls["incoming"] += 1
                return route.fulfill(status=404, content_type="application/json", body="{}")
            if "/events" in url:
                return route.fulfill(status=200, content_type="application/json", body=json.dumps({"events": []}))
            if "/chat" in url:
                return route.fulfill(status=200, content_type="application/json", body=json.dumps({"items": [], "next_cursor": None}))
            if f"/api/v1/games/{gid}" in url:
                return route.fulfill(status=200, content_type="application/json", body=json.dumps(finished_game_state(gid, you="spectator")))
            if "/api/v1/notifications" in url:
                return route.fulfill(status=200, content_type="application/json", body=json.dumps({"items": [], "next_cursor": None, "unread_count": 0}))
            return route.fulfill(status=200, content_type="application/json", body="{}")
        page.route("**/api/v1/**", handle_spec)
        page.route_web_socket("**/ws/**", lambda ws: ws.send(json.dumps({"type": "state", "data": finished_game_state(gid, you="spectator")})))
        page.goto(f"{base}/game.html?id={gid}")
        page.wait_for_selector(".overlay.open", timeout=5000)
        page.wait_for_timeout(300)
        assert page.locator(".incoming-rematch").count() == 0
        assert spec_calls["incoming"] == 0
        results.append("A2_spectator_no_rematch: PASS")
        ctx.close()

        # --- A3 (synthetic PageTransitionEvent): game.html, live.html, index.html ---
        ctx = new_ctx(1280, 800)
        page = ctx.new_page()
        counts = {"game_get": 0, "ws_open": 0, "live_get": 0, "notif_get": 0}
        def handle_a3_game(route):
            url = route.request.url
            if common_me_routes(route):
                return
            if "/api/v1/notifications" in url:
                counts["notif_get"] += 1
                return route.fulfill(status=200, content_type="application/json", body=json.dumps({"items": [], "next_cursor": None, "unread_count": 0}))
            if "/events" in url:
                return route.fulfill(status=200, content_type="application/json", body=json.dumps({"events": []}))
            if "/chat" in url:
                return route.fulfill(status=200, content_type="application/json", body=json.dumps({"items": [], "next_cursor": None}))
            if f"/api/v1/games/{gid}" in url:
                counts["game_get"] += 1
                return route.fulfill(status=200, content_type="application/json", body=json.dumps(active_game_state(gid, version=counts["game_get"])))
            return route.fulfill(status=200, content_type="application/json", body="{}")
        def ws_a3(ws):
            counts["ws_open"] += 1
            ws.send(json.dumps({"type": "state", "data": active_game_state(gid, version=counts["game_get"])}))
        page.route("**/api/v1/**", handle_a3_game)
        page.route_web_socket("**/ws/**", ws_a3)
        page.goto(f"{base}/game.html?id={gid}")
        page.wait_for_selector(".board", timeout=5000)
        page.wait_for_timeout(200)
        n_before = counts["notif_get"]
        g_before = counts["game_get"]
        w_before = counts["ws_open"]
        for _ in range(2):
            page.evaluate("window.dispatchEvent(new PageTransitionEvent('pagehide', { persisted: true }))")
            page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true }))")
            page.wait_for_timeout(250)
        assert counts["game_get"] == g_before + 2, counts
        assert counts["ws_open"] == w_before + 2, counts
        # B5: exactly 1 GET /notifications per pageshow (not 2)
        assert counts["notif_get"] == n_before + 2, counts
        results.append("A3_synthetic_game_restore_and_B5_single_notif_get: PASS")
        ctx.close()

        # live.html synthetic pageshow
        ctx = new_ctx(1280, 800)
        page = ctx.new_page()
        live_gets = {"n": 0}
        def handle_live(route):
            url = route.request.url
            if common_me_routes(route):
                return
            if "/api/v1/games/live" in url:
                live_gets["n"] += 1
                return route.fulfill(status=200, content_type="application/json", body=json.dumps([]))
            if "/api/v1/notifications" in url:
                return route.fulfill(status=200, content_type="application/json", body=json.dumps({"items": [], "next_cursor": None, "unread_count": 0}))
            return route.fulfill(status=200, content_type="application/json", body="{}")
        page.route("**/api/v1/**", handle_live)
        page.goto(f"{base}/live.html")
        page.wait_for_selector(".lv-empty", timeout=5000)
        b_live = live_gets["n"]
        page.evaluate("window.dispatchEvent(new PageTransitionEvent('pagehide', { persisted: true }))")
        page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true }))")
        page.wait_for_timeout(200)
        assert live_gets["n"] == b_live + 1, live_gets
        results.append("A3_synthetic_live_restore: PASS")
        ctx.close()

        # --- B1: ALREADY_IN_GAME fallback when GET /me/active-game fails ---
        ctx = new_ctx(1280, 800)
        page = ctx.new_page()
        b1_errors = []
        page.on("pageerror", lambda e: b1_errors.append(str(e)))
        b1_state = {"active_status": 200, "active_body": {"game_id": None}}
        def handle_b1(route):
            url = route.request.url
            if common_me_routes(route):
                return
            if "/api/v1/config" in url:
                return route.fulfill(status=200, content_type="application/json", body=json.dumps({"time_controls": ["3+2"], "dep_limit": 10}))
            if "/api/v1/matchmaking/status" in url:
                return route.fulfill(status=200, content_type="application/json", body=json.dumps({"status": "idle"}))
            if "/api/v1/matchmaking/queue" in url:
                return route.fulfill(status=409, content_type="application/json", body=json.dumps({"error": {"code": "ALREADY_IN_GAME", "message": "Уже в партии"}}))
            if "/api/v1/invites" in url and route.request.method == "POST":
                return route.fulfill(status=409, content_type="application/json", body=json.dumps({"error": {"code": "ALREADY_IN_GAME", "message": "Уже в партии"}}))
            if "/api/v1/me/active-game" in url:
                return route.fulfill(status=b1_state["active_status"], content_type="application/json", body=json.dumps(b1_state["active_body"]))
            if "/api/v1/me/daily-reward" in url:
                return route.fulfill(status=200, content_type="application/json", body=json.dumps({"wins_today": 0, "wins_required": 3, "claimed_today": False, "available": False}))
            if "/api/v1/notifications" in url:
                return route.fulfill(status=200, content_type="application/json", body=json.dumps({"items": [], "next_cursor": None, "unread_count": 0}))
            return route.fulfill(status=200, content_type="application/json", body="{}")
        page.route("**/api/v1/**", handle_b1)
        page.goto(f"{base}/index.html")
        page.wait_for_selector(".online-tc-grid .btn-tc", timeout=5000)
        b1_state["active_status"] = 500
        b1_state["active_body"] = {"error": {"code": "INTERNAL", "message": "Ошибка сервера"}}
        page.locator(".online-tc-grid .btn-tc").first.click()
        page.wait_for_timeout(200)
        assert not page.locator(".online-tc-grid .btn-tc").first.is_disabled()
        b1_state["active_status"] = 200
        b1_state["active_body"] = {"game_id": None}
        page.locator(".friend-tc-grid .btn-tc").first.click()
        page.wait_for_timeout(200)
        assert not page.locator(".friend-tc-grid .btn-tc").first.is_disabled()
        assert not b1_errors, b1_errors
        results.append("B1_already_in_game_fallback_no_rejection: PASS")
        ctx.close()

        # --- B2: notifications.html preserves DOM node identity & focus ---
        ctx = new_ctx(1280, 800)
        page = ctx.new_page()
        n_items = [
            {"id": 200, "kind": "friend_accepted", "title": "A", "body": "Body A", "href": "/friends.html", "read": False, "created_at": "2026-12-20T09:00:00Z", "data": {}, "action_state": None, "allowed_actions": [], "game_id": None},
            {"id": 150, "kind": "friend_accepted", "title": "B", "body": "Body B", "href": "/friends.html", "read": True, "created_at": "2026-12-20T08:00:00Z", "data": {}, "action_state": None, "allowed_actions": [], "game_id": None},
        ]
        def handle_b2(route):
            url = route.request.url
            if common_me_routes(route):
                return
            if "/api/v1/notifications?" in url and "before_id=200" in url:
                return route.fulfill(status=200, content_type="application/json", body=json.dumps({
                    "items": [{"id": 100, "kind": "friend_accepted", "title": "Old", "body": "Old body", "href": "/friends.html", "read": True, "created_at": "2026-12-20T07:00:00Z", "data": {}, "action_state": None, "allowed_actions": [], "game_id": None}],
                    "next_cursor": None, "unread_count": 1,
                }))
            if "/api/v1/notifications" in url:
                return route.fulfill(status=200, content_type="application/json", body=json.dumps({"items": n_items, "next_cursor": 200, "unread_count": 1}))
            return route.fulfill(status=200, content_type="application/json", body="{}")
        page.route("**/api/v1/**", handle_b2)
        page.goto(f"{base}/notifications.html")
        page.wait_for_selector('.notif-card[data-notif-id="200"]', timeout=5000)
        page.evaluate("window.__c200 = document.querySelector('.notif-card[data-notif-id=\"200\"]'); window.__c150 = document.querySelector('.notif-card[data-notif-id=\"150\"]');")
        page.locator('.notif-card[data-notif-id="200"] .notif-mark-read-btn').focus()
        # Identical poll preserves DOM nodes & focus
        page.evaluate("""(items) => {
            window.dispatchEvent(new CustomEvent('chessdep:notifications-polled', { detail: { items, count: 1 } }));
        }""", n_items)
        assert page.evaluate("window.__c200 === document.querySelector('.notif-card[data-notif-id=\"200\"]')")
        assert page.evaluate("window.__c150 === document.querySelector('.notif-card[data-notif-id=\"150\"]')")
        assert page.evaluate("document.activeElement && document.activeElement.classList.contains('notif-mark-read-btn')")
        # Load page 2, then poll with new item 250 + changed item 200 -> keeps 150 and 100
        page.locator("button", has_text="Загрузить ещё").click()
        page.wait_for_selector('.notif-card[data-notif-id="100"]', timeout=5000)
        updated_poll = [
            {"id": 250, "kind": "friend_accepted", "title": "New", "body": "New body", "href": "/friends.html", "read": False, "created_at": "2026-12-20T10:00:00Z", "data": {}, "action_state": None, "allowed_actions": [], "game_id": None},
            {**n_items[0], "read": True},
        ]
        page.evaluate("""(items) => {
            window.dispatchEvent(new CustomEvent('chessdep:notifications-polled', { detail: { items, count: 1 } }));
        }""", updated_poll)
        ids = page.evaluate("[...document.querySelectorAll('.notif-card')].map(el => el.getAttribute('data-notif-id'))")
        assert ids == ["250", "200", "150", "100"], ids
        assert page.evaluate("window.__c150 === document.querySelector('.notif-card[data-notif-id=\"150\"]')")
        results.append("B2_notifications_dom_preserved_and_patched: PASS")
        ctx.close()

        # --- B3: market.html buy error isolation ---
        ctx = new_ctx(1280, 800)
        page = ctx.new_page()
        m_state = {"me_status": 200, "list_status": 200, "buy_calls": 0}
        sample_listing = {
            "id": 77,
            "price": 100,
            "seller_login": "playerA",
            "mine": False,
            "item": {
                "kind": "case",
                "case": {"id": 1, "code": "genesis", "name": "Genesis", "kind": "set", "price": 100, "image": None},
            },
        }
        def handle_b3(route):
            url = route.request.url
            if "/api/v1/me/social-settings" in url or "/api/v1/me/gifts" in url or "/api/v1/me/presence" in url:
                common_me_routes(route)
                return
            if url.endswith("/api/v1/me"):
                if m_state["buy_calls"] > 0 and m_state["me_status"] != 200:
                    return route.fulfill(status=500, content_type="application/json", body=json.dumps({"error": {"code": "INTERNAL", "message": "boom"}}))
                return route.fulfill(status=200, content_type="application/json", body=json.dumps({
                    "id": 2, "login": "playerB", "email": "b@t.local", "role": "user", "balance": 500, "elo": 1200, "is_banned": False,
                }))
            if "/api/v1/market/listings/77/buy" in url:
                m_state["buy_calls"] += 1
                return route.fulfill(status=200, content_type="application/json", body=json.dumps({"status": "ok"}))
            if "/api/v1/market?" in url:
                if m_state["buy_calls"] > 0 and m_state["list_status"] != 200:
                    return route.fulfill(status=500, content_type="application/json", body=json.dumps({"error": {"code": "INTERNAL", "message": "boom"}}))
                return route.fulfill(status=200, content_type="application/json", body=json.dumps({
                    "items": [sample_listing] if m_state["buy_calls"] == 0 else [],
                    "total": 1 if m_state["buy_calls"] == 0 else 0,
                }))
            if "/api/v1/notifications" in url:
                return route.fulfill(status=200, content_type="application/json", body=json.dumps({"items": [], "next_cursor": None, "unread_count": 0}))
            return route.fulfill(status=200, content_type="application/json", body="{}")
        page.route("**/api/v1/**", handle_b3)
        page.goto(f"{base}/market.html")
        page.wait_for_selector(".mk-row .btn-gold", timeout=5000)
        m_state["me_status"] = 500
        m_state["list_status"] = 500
        page.locator(".mk-row .btn-gold").click()
        page.wait_for_selector(".overlay.open .btn-gold", timeout=5000)
        page.locator(".overlay.open .btn-gold").click()
        page.wait_for_timeout(300)
        assert m_state["buy_calls"] == 1
        assert page.locator(".mk-row .btn-gold").is_disabled()
        assert page.locator(".mk-row .btn-gold").inner_text() == "Куплено"
        results.append("B3_market_buy_error_isolation: PASS")
        ctx.close()

        # --- B6 & B7: admin.html mobile active highlight & manual drops grouping ---
        ctx = new_ctx(390, 844)
        page = ctx.new_page()
        def handle_admin(route):
            url = route.request.url
            if common_me_routes(route, role="admin"):
                return
            if "/api/v1/notifications" in url:
                return route.fulfill(status=200, content_type="application/json", body=json.dumps({"items": [], "next_cursor": None, "unread_count": 0}))
            if "/api/v1/admin/cases" in url:
                return route.fulfill(status=200, content_type="application/json", body=json.dumps([
                    {"id": 1, "code": "c1", "name": "Test Case", "kind": "custom", "set": None, "collection": None, "price": 10, "sort": 0, "status": "draft", "sold_count": 0, "stock_limit": None, "sale_starts_at": None, "sale_ends_at": None, "on_sale_now": False, "drops": []}
                ]))
            if "/api/v1/admin/item-defs" in url:
                return route.fulfill(status=200, content_type="application/json", body=json.dumps([
                    {"id": 1, "code": "d1", "name": "P1", "kind": "piece", "side": "w", "piece_type": "P", "rarity": "common", "value": 10, "asset": {"type": "png", "image": "x.png", "exteriors": {}}, "set": {"code": "s1", "name": "Set 1"}, "collection": {"code": "col1", "name": "Coll 1"}},
                    {"id": 2, "code": "b1", "name": "Board 1", "kind": "board", "side": None, "piece_type": None, "rarity": "common", "value": 10, "asset": {"type": "png", "image": "x.png", "exteriors": {}}, "set": {"code": "s1", "name": "Set 1"}, "collection": None},
                    {"id": 3, "code": "d2", "name": "P2", "kind": "piece", "side": "b", "piece_type": "P", "rarity": "common", "value": 10, "asset": {"type": "png", "image": "x.png", "exteriors": {}}, "set": {"code": "s1", "name": "Set 1"}, "collection": {"code": "col1", "name": "Coll 1"}},
                    {"id": 4, "code": "b2", "name": "Board 2", "kind": "board", "side": None, "piece_type": None, "rarity": "common", "value": 10, "asset": {"type": "png", "image": "x.png", "exteriors": {}}, "set": {"code": "s1", "name": "Set 1"}, "collection": None},
                ]))
            if "/api/v1/admin/sets" in url:
                return route.fulfill(status=200, content_type="application/json", body=json.dumps([
                    {"id": 1, "code": "s1", "name": "Set 1", "description": "", "status": "released", "is_base": False, "created_at": "2026-01-01T00:00:00Z", "released_at": "2026-01-01T00:00:00Z", "retired_at": None, "collections_count": 1, "boards_count": 2, "collections": [{"id": 1, "code": "col1", "name": "Coll 1", "description": "", "items": []}]}
                ]))
            if "/api/v1/admin/daily-reward-pool" in url:
                return route.fulfill(status=200, content_type="application/json", body=json.dumps([]))
            return route.fulfill(status=200, content_type="application/json", body="{}")
        page.route("**/api/v1/**", handle_admin)
        page.goto(f"{base}/admin.html")
        page.wait_for_selector(".admin-tabs", timeout=5000)
        assert page.locator(".tabbar-more-btn.active").count() == 1
        assert page.locator('.tabbar-menu a[href="/admin.html"].active').count() == 1
        # Open Cases tab -> manual drops modal
        page.locator(".admin-tabs button", has_text="Кейсы").click()
        page.wait_for_selector("button:has-text('Дропы вручную')", timeout=5000)
        page.locator("button:has-text('Дропы вручную')").click()
        page.wait_for_selector(".overlay.open .admin-table", timeout=5000)
        headers = page.evaluate("[...document.querySelectorAll('.overlay.open .admin-muted td')].map(el => el.textContent)")
        assert headers == ["Coll 1", "Доски"], headers
        results.append("B6_admin_active_and_B7_drops_grouped: PASS")
        ctx.close()

        # --- B4: notification-actions terminal error refreshes, refresh failure keeps disabled ---
        ctx = new_ctx(1280, 800)
        page = ctx.new_page()
        b4_items = [
            {"id": 301, "kind": "match_invite", "title": "Inv1", "body": "3+2", "href": "/invite.html?code=abc1", "read": False, "created_at": "2026-12-20T09:00:00Z", "data": {"invite_code": "abc1"}, "action_state": "pending", "allowed_actions": ["accept", "decline"], "game_id": None},
            {"id": 302, "kind": "match_invite", "title": "Inv2", "body": "3+2", "href": "/invite.html?code=abc2", "read": False, "created_at": "2026-12-20T08:59:00Z", "data": {"invite_code": "abc2"}, "action_state": "pending", "allowed_actions": ["accept", "decline"], "game_id": None},
        ]
        def handle_b4(route):
            url = route.request.url
            if common_me_routes(route):
                return
            if "/api/v1/notifications/301/action" in url:
                return route.fulfill(status=400, content_type="application/json", body=json.dumps({"error": {"code": "INVITE_EXPIRED", "message": "Инвайт истёк"}}))
            if "/api/v1/notifications/302/action" in url:
                return route.fulfill(status=400, content_type="application/json", body=json.dumps({"error": {"code": "INVITE_EXPIRED", "message": "Инвайт истёк"}}))
            if "before_id=302&limit=1" in url:
                return route.fulfill(status=200, content_type="application/json", body=json.dumps({
                    "items": [{**b4_items[0], "action_state": "expired", "allowed_actions": []}],
                    "next_cursor": None, "unread_count": 2,
                }))
            if "before_id=303&limit=1" in url:
                return route.fulfill(status=500, content_type="application/json", body=json.dumps({"error": {"code": "INTERNAL", "message": "boom"}}))
            if "/api/v1/notifications" in url:
                return route.fulfill(status=200, content_type="application/json", body=json.dumps({"items": b4_items, "next_cursor": None, "unread_count": 2}))
            return route.fulfill(status=200, content_type="application/json", body="{}")
        page.route("**/api/v1/**", handle_b4)
        page.goto(f"{base}/notifications.html")
        page.wait_for_selector('.notif-card[data-notif-id="301"] .notif-action-accept', timeout=5000)
        page.locator('.notif-card[data-notif-id="301"] .notif-action-accept').click()
        page.wait_for_selector('.notif-card[data-notif-id="301"] .notif-status-expired', timeout=5000)
        assert "Истекло" in page.locator('.notif-card[data-notif-id="301"] .notif-status-expired').inner_text()
        # When refresh fails (500), stale buttons remain disabled (not re-enabled, status not invented)
        page.locator('.notif-card[data-notif-id="302"] .notif-action-accept').click()
        page.wait_for_timeout(300)
        assert page.locator('.notif-card[data-notif-id="302"] .notif-action-accept').is_disabled()
        assert page.locator('.notif-card[data-notif-id="302"] .notif-action-status').count() == 0
        results.append("B4_stale_notification_action_refresh_and_fail_safe: PASS")
        ctx.close()

        browser.close()
    httpd.shutdown()
    for r in results:
        print(r)


if __name__ == "__main__":
    main()
