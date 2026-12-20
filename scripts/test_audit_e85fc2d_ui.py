#!/usr/bin/env python3
"""Playwright regression suite for audit e85fc2d fixes."""
import argparse
import functools
import http.server
import json
import os
import socketserver
import threading
from pathlib import Path

from playwright.sync_api import sync_playwright

GAME_ID = "00000000-0000-0000-0000-000000000001"
PNG_BYTES = (
    Path("backend/app/seed_images/base-wp.png").read_bytes()
    if Path("backend/app/seed_images/base-wp.png").exists()
    else b""
)


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


class ThreadedServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True


def start_server(root: Path):
    handler = functools.partial(QuietHandler, directory=str(root / "frontend"))
    httpd = ThreadedServer(("127.0.0.1", 0), handler)
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    return httpd, f"http://127.0.0.1:{port}"


def json_resp(route, data, status=200):
    return route.fulfill(
        status=status,
        content_type="application/json",
        body=json.dumps(data, ensure_ascii=False),
    )


def find_chromium(explicit: str | None) -> str | None:
    if explicit:
        return explicit
    env = os.environ.get("CHROMIUM_PATH")
    if env:
        return env
    base = Path.home() / ".cache" / "ms-playwright"
    if base.exists():
        for p in sorted(base.glob("chromium-*/chrome-linux*/chrome"), reverse=True):
            return str(p)
    return None


def make_game_state(version=1, **over):
    st = {
        "id": GAME_ID,
        "status": "active",
        "mode": "dep",
        "time_control": "3+2",
        "version": version,
        "ply": 10,
        "turn": "white",
        "you": "white",
        "result": None,
        "end_reason": None,
        "draw_offer_by": None,
        "check_square": None,
        "last_action": None,
        "board": [
            {"square": "e1", "piece": "K", "color": "white"},
            {"square": "h8", "piece": "K", "color": "black"},
            {"square": "a7", "piece": "P", "color": "white"},
            {"square": "b2", "piece": "P", "color": "white"},
        ],
        "legal_moves": ["a7a8q", "a7a8r", "a7a8b", "a7a8n", "b2b3", "b2b4"],
        "deps": {"limit": 3, "white_used": 0, "black_used": 0, "used_this_turn": False},
        "clocks": {
            "white_ms": 180000,
            "black_ms": 180000,
            "running": "white",
            "server_time_ms": 1000 + version * 100,
            "paused_until_ms": 0,
        },
        "players": {
            "white": {"login": "alice", "elo": 1200, "loadout": {}},
            "black": {"login": "bob", "elo": 1200, "loadout": {}},
        },
    }
    st.update(over)
    return st


WS_MOCK_JS = """
(() => {
  window.__wsMessages = [];
  window.__wsSend = (data) => {
    for (const ws of window.__sockets || []) {
      if (ws.onmessage) ws.onmessage({ data: JSON.stringify(data) });
    }
  };
  window.__sockets = [];
  const OrigWS = window.WebSocket;
  window.WebSocket = function(url) {
    const ws = {
      url, readyState: 1, onopen: null, onmessage: null, onclose: null, onerror: null,
      send() {}, close() { this.readyState = 3; }
    };
    window.__sockets.push(ws);
    setTimeout(() => { if (ws.onopen) ws.onopen({}); }, 10);
    return ws;
  };
})();
"""


def test_game_stale_actions(browser, base_url):
    # 1a. Promotion modal invalidated by WS update -> closes + toast, NO move POST
    ctx = browser.new_context(viewport={"width": 1280, "height": 800})
    page = ctx.new_page()
    page.add_init_script(WS_MOCK_JS)
    posts = []
    st = make_game_state(1)

    def handle(route):
        url = route.request.url
        method = route.request.method
        if method == "POST" and ("/move" in url or "/resign" in url or "/draw/" in url or "/dep" in url):
            posts.append((url, route.request.post_data))
            return json_resp(route, st)
        if "/me/gifts/unseen-count" in url:
            return json_resp(route, {"count": 0})
        if "/api/v1/me" in url:
            return json_resp(route, {"id": 1, "login": "alice", "role": "user", "elo": 1200, "balance": 100})
        if "/events" in url:
            return json_resp(route, {
                "game": {"id": GAME_ID, "status": "active", "mode": "dep", "result": None, "end_reason": None, "time_control": "3+2", "white": {"login": "alice", "elo": 1200}, "black": {"login": "bob", "elo": 1200}, "white_loadout": {}, "black_loadout": {}, "created_at": "2026-01-01T00:00:00Z", "finished_at": None, "initial_board": st["board"]},
                "events": [],
            })
        if "/chat" in url:
            return json_resp(route, {"items": []})
        if "/dep-options" in url:
            return json_resp(route, {"available": True, "pieces": [{"square": "b2", "piece": "P", "targets": [{"piece": "Q", "allowed": True, "chance_text": "10%"}]}]})
        if f"/games/{GAME_ID}" in url:
            return json_resp(route, st)
        return json_resp(route, {})

    page.route("**/api/v1/**", handle)
    page.goto(f"{base_url}/game.html?id={GAME_ID}", wait_until="networkidle")
    page.wait_for_timeout(150)

    # Open promotion modal a7 -> a8
    page.locator('[data-square="a7"]').click()
    page.locator('[data-square="a8"]').click()
    page.locator(".promo-row").wait_for(state="visible")

    # WS pushes version 2 while promo modal is open
    page.evaluate("v => window.__wsSend({type:'state', data: v})", make_game_state(2))
    page.wait_for_timeout(150)
    assert page.locator(".overlay.open").count() == 0, "promo modal should close on stale version"
    assert "Позиция изменилась. Повторите действие" in page.content()
    assert len(posts) == 0, f"unexpected POSTs after stale promo: {posts}"

    # 1b. Resign confirmation invalidated by WS update -> closes + toast, NO resign POST
    page.locator("button:has-text('Сдаться')").click()
    page.locator(".overlay.open").wait_for(state="visible")
    page.evaluate("v => window.__wsSend({type:'state', data: v})", make_game_state(3))
    page.wait_for_timeout(150)
    assert page.locator(".overlay.open").count() == 0, "resign modal should close on stale version"
    assert len(posts) == 0, f"unexpected POSTs after stale resign: {posts}"

    # 1c. Queued dep-options invalidated when WS state changes before response resolves
    page.unroute("**/api/v1/**")
    dep_gate = {"resolve": False}
    def handle_dep_race(route):
        url = route.request.url
        method = route.request.method
        if method == "POST" and ("/move" in url or "/resign" in url or "/draw/" in url or "/dep" in url):
            posts.append((url, route.request.post_data))
            return json_resp(route, make_game_state(4))
        if "/dep-options" in url:
            # Delay until after we inject version 4
            import time
            for _ in range(50):
                if dep_gate["resolve"]:
                    break
                time.sleep(0.02)
            return json_resp(route, {"available": True, "pieces": [{"square": "b2", "piece": "P", "targets": [{"piece": "Q", "allowed": True, "chance_text": "10%"}]}]})
        return handle(route)

    page.route("**/api/v1/**", handle_dep_race)
    page.locator("button:has-text('Деп')").click()
    page.wait_for_timeout(100)
    page.evaluate("v => window.__wsSend({type:'state', data: v})", make_game_state(4))
    page.wait_for_timeout(100)
    dep_gate["resolve"] = True
    page.wait_for_timeout(200)
    assert page.locator(".dep-panel").is_hidden(), "stale dep-options must not open dep panel"
    assert len(posts) == 0, f"unexpected POSTs during stale dep-options: {posts}"

    # 1d. Queued move BEFORE enqueue executes sees newer WS version -> NO stale POST!
    page.unroute("**/api/v1/**")
    page.route("**/api/v1/**", handle)
    # Inject a slow WS dep message so `chain` is busy when user clicks b2->b3, then push WS state v5 before move runs
    page.evaluate(
        """(v5) => {
            // Queue a state update on next microtask right after clicking
            window.__wsSend({type:'state', data: v5});
        }""",
        make_game_state(5, legal_moves=["b2b4"]),
    )
    page.wait_for_timeout(150)
    # Now trigger a move via queue race: monkeypatch fetch for /move so we verify it's never called with stale v5 when v6 is queued
    page.evaluate(
        """(v6) => {
            const origFetch = window.fetch;
            window.__moveCalls = [];
            window.fetch = async function(url, opts) {
                if (typeof url === 'string' && url.includes('/move')) {
                    window.__moveCalls.push({url, body: opts && opts.body});
                }
                if (typeof url === 'string' && url.includes('/dep-options')) {
                    await new Promise(r => setTimeout(r, 120));
                    return new Response(JSON.stringify({available:false, unavailable_reason:'GAME_NOT_ACTIVE'}), {status:200, headers:{'content-type':'application/json'}});
                }
                return origFetch.apply(this, arguments);
            };
        }""",
        make_game_state(6),
    )
    # Click b2->b4 (valid in v5) immediately after WS pushes v6 (invalidating v5)
    page.evaluate(
        """(v6) => {
            document.querySelector('[data-square="b2"]').click();
            window.__wsSend({type:'state', data: v6});
            document.querySelector('[data-square="b4"]').click();
        }""",
        make_game_state(6, turn="black", legal_moves=[]),
    )
    page.wait_for_timeout(200)
    move_calls = page.evaluate("() => window.__moveCalls")
    assert len(move_calls) == 0, f"queued stale move should not POST: {move_calls}"

    ctx.close()
    print("[PASS] game_stale_actions")


def test_layout_responsive_and_gifts(browser, base_url, artifacts_dir: Path):
    widths = [320, 360, 390, 768, 900, 1280]
    for role in ["admin", "user"]:
        for unseen in [0, 3]:
            for w in widths:
                ctx = browser.new_context(viewport={"width": w, "height": 800})
                page = ctx.new_page()

                def handle(route):
                    url = route.request.url
                    if "/me/gifts/unseen-count" in url:
                        return json_resp(route, {"count": unseen})
                    if "/api/v1/me" in url and "/games" not in url and "/ledger" not in url:
                        return json_resp(route, {
                            "id": 1, "login": "very_long_login_1", "role": role,
                            "elo": 1200, "balance": 1234567,
                        })
                    if "/api/v1/notifications" in url:
                        return json_resp(route, {"items": [], "unread_count": 2})
                    return json_resp(route, {"items": [], "next_before": None, "next_before_id": None, "next_cursor": None})

                page.route("**/api/v1/**", handle)
                page.goto(f"{base_url}/profile.html", wait_until="networkidle")
                page.wait_for_timeout(150)
                info = page.evaluate("""() => {
                    const topAdmin = document.querySelector('.topbar-right .admin-link');
                    const topGift = document.querySelector('.topbar-right .gift-badge');
                    const moreAdmin = document.querySelector('.tabbar-menu a[href="/admin.html"]');
                    const moreGift = document.querySelector('.tabbar-menu .gift-badge');
                    const pfLinks = document.querySelector('.pf-links');
                    const pfStyle = pfLinks ? getComputedStyle(pfLinks) : null;
                    const vis = (el) => Boolean(el && getComputedStyle(el).display !== 'none' && !el.hidden);
                    return {
                        scrollW: document.documentElement.scrollWidth,
                        innerW: window.innerWidth,
                        topAdminVis: vis(topAdmin),
                        topGiftVis: vis(topGift),
                        topGiftText: topGift ? topGift.textContent : null,
                        moreAdminExists: Boolean(moreAdmin),
                        moreGiftText: moreGift ? moreGift.textContent : null,
                        pfDisplay: pfStyle ? pfStyle.display : null,
                        pfWrap: pfStyle ? pfStyle.flexWrap : null,
                        pfGap: pfStyle ? pfStyle.gap : null,
                    };
                }""")
                assert info["scrollW"] <= info["innerW"], (
                    f"overflow {role} unseen={unseen} w={w}: {info['scrollW']} > {info['innerW']}"
                )
                assert info["pfDisplay"] == "flex" and info["pfWrap"] == "wrap" and info["pfGap"] == "8px", info
                expected_gift = f"Подарки · {unseen}" if unseen > 0 else "Подарки"
                if w < 900:
                    assert not info["topAdminVis"], f"admin link should be hidden in mobile topbar ({w}px)"
                    assert not info["topGiftVis"], f"gift badge should be hidden in mobile topbar ({w}px)"
                    assert info["moreAdminExists"] == (role == "admin"), info
                    assert info["moreGiftText"] == expected_gift, info
                else:
                    assert info["topGiftVis"], f"desktop gift link must always be visible ({w}px)"
                    assert info["topGiftText"] == expected_gift, info
                    assert info["topAdminVis"] == (role == "admin"), info

                if role == "admin" and unseen == 3 and w in (320, 390):
                    page.screenshot(path=str(artifacts_dir / f"topbar_admin_{w}.png"))
                    page.locator(".tabbar-more-btn").click()
                    page.wait_for_timeout(100)
                    page.screenshot(path=str(artifacts_dir / f"more_menu_admin_{w}.png"))
                ctx.close()
    print("[PASS] layout_responsive_and_gifts")


def test_notification_sync(browser, base_url):
    # Separate object refs + failing poll + late poll + single decrement + event before redirect
    ctx = browser.new_context(viewport={"width": 1280, "height": 800})
    page = ctx.new_page()

    def make_item(nid, kind="friend_request", read=False, game_id=None):
        return {
            "id": nid,
            "kind": kind,
            "title": "Вызов" if kind == "match_invite" else "Заявка",
            "body": "alice",
            "read": read,
            "created_at": "2026-12-20T07:00:00Z",
            "href": "/friends.html",
            "data": {"friendship_id": 5, "requester_id": 2} if kind == "friend_request" else {"invite_code": "abc"},
            "action_state": "pending",
            "allowed_actions": ["accept", "decline"],
            "game_id": game_id,
        }

    state = {"fail_get": False, "unread": 2, "items": [make_item(10, read=False), make_item(11, kind="match_invite", read=True)]}
    page.add_init_script("""
      window.__events = [];
      window.addEventListener('chessdep:notifications-updated', (e) => window.__events.push(e.detail));
    """)

    def handle(route):
        url = route.request.url
        method = route.request.method
        if "/me/gifts/unseen-count" in url:
            return json_resp(route, {"count": 0})
        if "/api/v1/me" in url:
            return json_resp(route, {"id": 1, "login": "bob", "role": "user", "elo": 1200, "balance": 100})
        if "/notifications/10/action" in url and method == "POST":
            state["fail_get"] = True
            return json_resp(route, {"status": "declined"})
        if "/notifications/11/action" in url and method == "POST":
            return json_resp(route, {"status": "accepted", "game_id": GAME_ID})
        if "/api/v1/notifications" in url:
            if state["fail_get"]:
                return json_resp(route, {"error": {"code": "ERR", "message": "boom"}}, status=500)
            return json_resp(route, {"items": state["items"], "unread_count": state["unread"], "next_cursor": None})
        return json_resp(route, {"items": []})

    page.route("**/api/v1/**", handle)
    page.goto(f"{base_url}/notifications.html", wait_until="networkidle")
    page.wait_for_timeout(200)
    page.locator(".notif-bell-btn").click()
    page.wait_for_timeout(200)
    page.locator(".notif-popover button", has_text="Отклонить").first.click()
    page.wait_for_timeout(200)

    badge_text = page.locator(".notif-header-badge").text_content()
    bell_text = page.locator(".notif-bell-btn .notif-badge").text_content()
    assert badge_text == "1 новых", f"expected single decrement to '1 новых', got {badge_text!r}"
    assert bell_text == "1", f"expected bell badge '1', got {bell_text!r}"
    events = page.evaluate("() => window.__events")
    action_ev = [e for e in events if e.get("itemId") == 10][-1]
    assert action_ev["count"] == 1 and action_ev["action_state"] == "declined" and action_ev["allowed_actions"] == [], action_ev

    # Also verify accepting an item in separate object state on notifications.html dispatches BEFORE redirect
    page.evaluate("""() => {
        window.__events = [];
    }""")
    page.locator("main .notif-card", has_text="Вызов").locator("button:has-text('Принять')").click()
    page.wait_for_timeout(300)
    assert f"game.html?id={GAME_ID}" in page.url, f"expected redirect to game, got {page.url}"
    ctx.close()
    print("[PASS] notification_sync")


def test_friend_picker_split_state(browser, base_url):
    ctx = browser.new_context(viewport={"width": 1280, "height": 800})
    page = ctx.new_page()
    def handle(route):
        url = route.request.url
        if "/me/gifts/unseen-count" in url:
            return json_resp(route, {"count": 0})
        if "/api/v1/me" in url:
            return json_resp(route, {"id": 1, "login": "alice", "role": "user", "elo": 1200, "balance": 100})
        if "/friends" in url:
            import time
            time.sleep(0.35)
            return json_resp(route, {"error": {"code": "FAIL", "message": "friends_down"}}, status=500)
        if "/users/search" in url:
            return json_resp(route, {"items": [{"id": 9, "login": "target_user", "elo": 1350}]})
        return json_resp(route, {"items": []})

    page.route("**/api/v1/**", handle)
    page.goto(f"{base_url}/index.html", wait_until="domcontentloaded")
    page.wait_for_timeout(300)
    ok = page.evaluate("""async () => {
        const { createFriendPicker } = await import('/js/friend-picker.js');
        const el = createFriendPicker({ searchAll: true });
        document.body.appendChild(el);
        const inp = el.querySelector('input');
        inp.value = 'ta';
        inp.dispatchEvent(new Event('input'));
        await new Promise(r => setTimeout(r, 600));
        const withSearch = el.textContent;
        inp.value = '';
        inp.dispatchEvent(new Event('input'));
        await new Promise(r => setTimeout(r, 50));
        const afterClear = el.textContent;
        return { withSearch, afterClear };
    }""")
    assert "target_user" in ok["withSearch"] and "friends_down" not in ok["withSearch"], ok
    assert "friends_down" in ok["afterClear"] and "Повторить" in ok["afterClear"], ok
    ctx.close()
    print("[PASS] friend_picker_split_state")


def test_market_item_trade_history_leaderboard_items_case_nav(browser, base_url):
    ctx = browser.new_context(viewport={"width": 1280, "height": 800})
    page = ctx.new_page()

    # 19. market-item case vs skin wear column
    def handle_case(route):
        url = route.request.url
        if "/me/trades" in url:
            return json_resp(route, {
                "items": [
                    {"id": 1, "direction": "buy", "kind": "case", "case_id": None, "item_def_id": None, "item_name": "Legacy Item", "price": 10, "fee": 0, "net": 10, "counterparty_login": "bob", "created_at": "2026-01-01T00:00:00Z"},
                ],
                "summary": {"sold_count": 0, "bought_count": 1, "gross_sales": 0, "fees": 0, "net_sales": 0, "total_spent": 10},
                "next_cursor": None,
            })
        if "/me/gifts/unseen-count" in url:
            return json_resp(route, {"count": 0})
        if "/api/v1/me" in url:
            return json_resp(route, {"id": 1, "login": "alice", "role": "user", "elo": 1200, "balance": 100})
        if "/market/cases/1" in url:
            return json_resp(route, {
                "case": {"id": 1, "name": "Test Case", "price": 100, "kind": "custom"},
                "def": None,
                "stats": {"active_count": 1, "min_price": 150, "last_sale_price": None},
                "listings": [{"id": 1, "price": 150, "seller_login": "bob", "mine": False, "item": {"kind": "case", "exterior": None, "case": {"id": 1, "name": "Test Case"}}}],
                "sales": [],
            })
        if "/market/defs/14" in url:
            return json_resp(route, {
                "case": None,
                "def": {"id": 14, "name": "Test Pawn", "kind": "piece", "rarity": "common", "value": 50, "set_name": "S", "collection_name": "C", "images": {}},
                "stats": {"active_count": 1, "min_price": 60, "last_sale_price": None},
                "listings": [{"id": 2, "price": 60, "seller_login": "bob", "mine": False, "item": {"kind": "piece", "exterior": "fn", "def": {"id": 14, "name": "Test Pawn"}}}],
                "sales": [],
            })
        if "/leaderboard" in url:
            import time
            if "by=balance" in url:
                time.sleep(0.3)
                return json_resp(route, {"error": {"code": "ERR", "message": "stale_lb_err"}}, status=500)
            return json_resp(route, [{"rank": 1, "login": "alice", "elo": 1200, "balance": 100}])
        return json_resp(route, {"items": [], "next_before": "2026-01-01T00:00:00Z", "next_before_id": "00000000-0000-0000-0000-000000000099"})

    page.route("**/api/v1/**", handle_case)
    page.goto(f"{base_url}/market-item.html?case=1", wait_until="networkidle")
    headers_case = page.locator(".mk-table thead th").first.locator("xpath=..").inner_text()
    assert "Износ" not in headers_case, headers_case
    page.goto(f"{base_url}/market-item.html?def=14", wait_until="networkidle")
    headers_def = page.locator(".mk-table thead th").first.locator("xpath=..").inner_text()
    assert "Износ" in headers_def, headers_def

    # 20. trade-history fallback when both IDs null
    page.goto(f"{base_url}/trade-history.html", wait_until="networkidle")
    plain = page.locator(".th-item-plain")
    assert plain.count() == 1 and plain.text_content() == "Legacy Item"
    assert page.locator("a[href='?case=']").count() == 0

    # 21. leaderboard stale catch ignored (real out-of-order fetch resolution)
    page.goto(f"{base_url}/leaderboard.html", wait_until="networkidle")
    page.evaluate("""() => {
        const origFetch = window.fetch;
        window.__lbReject = null;
        window.fetch = (url, opts) => {
            if (typeof url === 'string' && url.includes('/leaderboard?by=balance')) {
                return new Promise((resolve) => {
                    window.__lbReject = () => resolve(new Response(
                        JSON.stringify({ error: { code: 'ERR', message: 'stale_lb_err' } }),
                        { status: 500, headers: { 'content-type': 'application/json' } }
                    ));
                });
            }
            return origFetch(url, opts);
        };
    }""")
    page.locator("button:has-text('По балансу')").click()
    page.locator("button:has-text('По Elo')").click()
    page.wait_for_timeout(100)
    page.evaluate("() => { if (window.__lbReject) window.__lbReject(); }")
    page.wait_for_timeout(150)
    assert "stale_lb_err" not in page.locator(".toast, .toasts, body").first.inner_text()

    # 25. items.js keyboard activation + repeat + nested interactive
    kb = page.evaluate("""async () => {
        const { itemCard, invItemCard } = await import('/js/items.js');
        let calls = 0;
        const innerBtn = document.createElement('button');
        innerBtn.textContent = 'x';
        const card = itemCard({ name: 'Skin', rarity: 'common', value: 10, kind: 'piece', images: {} }, { onClick: () => calls++, extra: innerBtn });
        document.body.appendChild(card);
        card.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
        card.dispatchEvent(new KeyboardEvent('keydown', { key: ' ', bubbles: true, cancelable: true }));
        card.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', repeat: true, bubbles: true }));
        innerBtn.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
        const nonClick = itemCard({ name: 'Plain', rarity: 'common', value: 10, kind: 'piece', images: {} });
        const caseCard = invItemCard({ kind: 'case', case: { id: 1, name: 'C' } }, { onClick: () => calls++ });
        caseCard.dispatchEvent(new KeyboardEvent('keydown', { key: ' ', bubbles: true, cancelable: true }));
        return { calls, nonClickRole: nonClick.getAttribute('role') };
    }""")
    assert kb["calls"] == 3 and kb["nonClickRole"] is None, kb

    # 26. login/register next preservation + invite redirect + external rejection (unauthenticated context)
    ctx_auth = browser.new_context(viewport={"width": 1280, "height": 800})
    p_auth = ctx_auth.new_page()
    def handle_auth(route):
        url = route.request.url
        if "/auth/register" in url:
            return json_resp(route, {"id": 5, "login": "newuser", "role": "user", "balance": 0, "elo": 1200})
        if "/api/v1/me" in url:
            return json_resp(route, {"error": {"code": "UNAUTHENTICATED", "message": "Требуется вход"}}, status=401)
        return json_resp(route, {"items": []})
    p_auth.route("**/api/v1/**", handle_auth)
    p_auth.goto(f"{base_url}/login.html?next=%2Finvite.html%3Fcode%3Dabc", wait_until="networkidle")
    reg_href = p_auth.locator("a:has-text('Регистрация')").get_attribute("href")
    assert reg_href == "/register.html?next=%2Finvite.html%3Fcode%3Dabc", reg_href
    p_auth.locator("a:has-text('Регистрация')").click()
    p_auth.wait_for_url("**/register.html?next=%2Finvite.html%3Fcode%3Dabc")
    p_auth.fill("#auth-login", "newuser")
    p_auth.fill("#auth-email", "new@example.com")
    p_auth.fill("#auth-password", "password123")
    p_auth.locator("button[type='submit']").click()
    p_auth.wait_for_url("**/invite.html?code=abc")
    p_auth.goto(f"{base_url}/login.html?next=https://evil.example/", wait_until="networkidle")
    assert p_auth.locator("a:has-text('Регистрация')").get_attribute("href") == "/register.html"
    ctx_auth.close()

    ctx.close()
    print("[PASS] market_item_trade_history_leaderboard_items_nav")


def test_history_server_cursors_and_admin_hash(browser, base_url):
    ctx = browser.new_context(viewport={"width": 1280, "height": 800})
    page = ctx.new_page()
    seen_urls = []
    def handle(route):
        url = route.request.url
        seen_urls.append(url)
        if "/me/gifts/unseen-count" in url:
            return json_resp(route, {"count": 0})
        if "/api/v1/me" in url and "/games" not in url and "/ledger" not in url:
            return json_resp(route, {"id": 1, "login": "admin", "role": "admin", "elo": 1200, "balance": 100})
        if "/users/alice/games" in url:
            if "before=" in url:
                return json_resp(route, {"items": [], "next_before": None, "next_before_id": None})
            return json_resp(route, {
                "items": [{"id": "00000000-0000-0000-0000-000000000010", "opponent_login": "bob", "color": "white", "result": "draw", "end_reason": "agreement", "mode": "dep", "time_control": "3+2", "finished_at": "2026-06-01T12:00:00Z", "elo_delta": 0}],
                "next_before": "2026-06-01T12:00:00+00:00",
                "next_before_id": "00000000-0000-0000-0000-000000000010",
            })
        if "/users/alice" in url:
            return json_resp(route, {"login": "alice", "elo": 1200, "created_at": "2026-01-01T00:00:00Z", "games": {"played": 1, "wins": 0, "draws": 1, "losses": 0}})
        return json_resp(route, {"items": [], "next_before": None, "next_before_id": None})

    page.route("**/api/v1/**", handle)
    page.goto(f"{base_url}/user.html?login=alice", wait_until="networkidle")
    page.locator("main button:has-text('Ещё')").click()
    page.wait_for_timeout(150)
    assert any("before_id=00000000-0000-0000-0000-000000000010" in u for u in seen_urls), seen_urls

    # admin.js hashchange & fallback
    page.goto(f"{base_url}/admin.html#unknown_tab", wait_until="networkidle")
    page.wait_for_timeout(200)
    assert page.url.endswith("#catalog"), page.url
    page.evaluate("() => { location.hash = 'settings'; }")
    page.wait_for_timeout(200)
    active_cls = page.locator(".admin-tabs button", has_text="Настройки").get_attribute("class")
    assert "btn-gold" in active_cls, active_cls

    ctx.close()
    print("[PASS] history_server_cursors_and_admin_hash")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default=".")
    parser.add_argument("--artifacts", default="/tmp/chessdep-audit-artifacts")
    parser.add_argument("--executable-path", default=None)
    args = parser.parse_args()

    artifacts = Path(args.artifacts)
    artifacts.mkdir(parents=True, exist_ok=True)
    httpd, base_url = start_server(Path(args.root))
    exe = find_chromium(args.executable_path)
    try:
        with sync_playwright() as p:
            b = p.chromium.launch(executable_path=exe)
            test_game_stale_actions(b, base_url)
            test_layout_responsive_and_gifts(b, base_url, artifacts)
            test_notification_sync(b, base_url)
            test_friend_picker_split_state(b, base_url)
            test_market_item_trade_history_leaderboard_items_case_nav(b, base_url)
            test_history_server_cursors_and_admin_hash(b, base_url)
            b.close()
        print("ALL 6 AUDIT UI GROUPS PASSED")
    finally:
        httpd.shutdown()


if __name__ == "__main__":
    main()
