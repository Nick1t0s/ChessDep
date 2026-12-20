#!/usr/bin/env python3
"""Playwright regression suite for audit e85fc2d fixes + follow-up review fixes."""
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
  window.__wsSend = (data) => {
    for (const ws of window.__sockets || []) {
      if (ws.onmessage) ws.onmessage({ data: JSON.stringify(data) });
    }
  };
  window.__sockets = [];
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
        if f"/games/{GAME_ID}" in url:
            return json_resp(route, st)
        return json_resp(route, {})

    page.route("**/api/v1/**", handle)
    page.goto(f"{base_url}/game.html?id={GAME_ID}", wait_until="networkidle")
    page.wait_for_timeout(100)

    # 1a. Promotion modal invalidated by WS update
    page.locator('[data-square="a7"]').click()
    page.locator('[data-square="a8"]').click()
    page.locator(".promo-row").wait_for(state="visible")
    page.evaluate("v => window.__wsSend({type:'state', data: v})", make_game_state(2))
    page.wait_for_timeout(100)
    assert page.locator(".overlay.open").count() == 0
    assert "Позиция изменилась. Повторите действие" in page.content()
    assert len(posts) == 0

    # 1b. Resign confirmation invalidated by WS update
    page.locator("button:has-text('Сдаться')").click()
    page.locator(".overlay.open").wait_for(state="visible")
    page.evaluate("v => window.__wsSend({type:'state', data: v})", make_game_state(3))
    page.wait_for_timeout(100)
    assert page.locator(".overlay.open").count() == 0
    assert len(posts) == 0

    # 1c. Controlled Promise for dep-options: prove exact order start -> WS v4 -> resolve
    page.evaluate("""() => {
        window.__order = [];
        window.__resolveDepOpts = null;
        const origFetch = window.fetch;
        window.fetch = (url, opts) => {
            if (typeof url === 'string' && url.includes('/dep-options')) {
                window.__order.push('dep_options_started');
                return new Promise((resolve) => {
                    window.__resolveDepOpts = () => {
                        window.__order.push('dep_options_resolved');
                        resolve(new Response(JSON.stringify({
                            available: true,
                            pieces: [{ square: 'b2', piece: 'P', targets: [{ piece: 'Q', allowed: true, chance_text: '10%' }] }],
                        }), { status: 200, headers: { 'content-type': 'application/json' } }));
                    };
                });
            }
            return origFetch(url, opts);
        };
    }""")
    page.locator("button:has-text('Деп')").click()
    page.wait_for_function("() => typeof window.__resolveDepOpts === 'function'")
    page.evaluate("v => { window.__order.push('ws_v4'); window.__wsSend({type:'state', data: v}); }", make_game_state(4))
    page.evaluate("() => window.__resolveDepOpts()")
    page.wait_for_timeout(150)
    order = page.evaluate("() => window.__order")
    assert order == ["dep_options_started", "ws_v4", "dep_options_resolved"], order
    assert page.locator(".dep-panel").is_hidden()
    assert len(posts) == 0

    # 1d. Queued move invalidated by WS state arriving before queued task runs
    page.evaluate("""() => {
        window.__moveCalls = [];
        const origFetch = window.fetch;
        window.fetch = async (url, opts) => {
            if (typeof url === 'string' && url.includes('/move')) {
                window.__moveCalls.push({ url, body: opts && opts.body });
            }
            return origFetch(url, opts);
        };
    }""")
    page.evaluate(
        """(v5) => {
            document.querySelector('[data-square="b2"]').click();
            window.__wsSend({type:'state', data: v5});
            document.querySelector('[data-square="b4"]').click();
        }""",
        make_game_state(5, turn="black", legal_moves=[]),
    )
    page.wait_for_timeout(150)
    assert page.evaluate("() => window.__moveCalls.length") == 0
    ctx.close()
    print("[PASS] game_stale_actions")


def test_layout_responsive_landscape_and_narrow_tabbar(browser, base_url, artifacts_dir: Path):
    # Test desktop/tablet/mobile/landscape viewports for admin & user
    viewports = [
        (320, 568),
        (360, 640),
        (390, 844),
        (568, 320),
        (667, 375),
        (844, 390),
        (768, 1024),
        (900, 800),
        (1280, 800),
    ]
    for role in ["admin", "user"]:
        for unseen in [0, 3]:
            for w, h in viewports:
                ctx = browser.new_context(viewport={"width": w, "height": h})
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
                page.wait_for_timeout(80)
                info = page.evaluate("""() => {
                    const vis = (el) => Boolean(el && getComputedStyle(el).display !== 'none' && !el.hidden);
                    const topAdmin = document.querySelector('.topbar-right .admin-link');
                    const topGift = document.querySelector('.topbar-right .gift-badge');
                    const moreAdmin = document.querySelector('.tabbar-menu a[href="/admin.html"]');
                    const moreGift = document.querySelector('.tabbar-menu .gift-badge');
                    const tabMarket = document.querySelector('.tabbar .tabbar-market');
                    const moreMarket = document.querySelector('.tabbar-menu .tabbar-more-market');
                    const tabLinks = [...document.querySelectorAll('.tabbar a')].filter(vis);
                    const pfLinks = document.querySelector('.pf-links');
                    const pfStyle = pfLinks ? getComputedStyle(pfLinks) : null;
                    return {
                        scrollW: document.documentElement.scrollWidth,
                        innerW: window.innerWidth,
                        topAdminVis: vis(topAdmin),
                        topGiftVis: vis(topGift),
                        topGiftText: topGift ? topGift.textContent : null,
                        moreAdminExists: Boolean(moreAdmin),
                        moreGiftText: moreGift ? moreGift.textContent : null,
                        tabMarketVis: vis(tabMarket),
                        moreMarketVis: vis(moreMarket),
                        tabLinkCount: tabLinks.length,
                        pfDisplay: pfStyle ? pfStyle.display : null,
                        pfWrap: pfStyle ? pfStyle.flexWrap : null,
                        pfGap: pfStyle ? pfStyle.gap : null,
                    };
                }""")
                assert info["scrollW"] <= info["innerW"], f"overflow {role} {unseen} {w}x{h}: {info}"
                assert info["pfDisplay"] == "flex" and info["pfWrap"] == "wrap" and info["pfGap"] == "8px", info
                expected_gift = f"Подарки · {unseen}" if unseen > 0 else "Подарки"
                is_mobile = w < 900 or h <= 500
                if is_mobile:
                    assert not info["topAdminVis"]
                    assert not info["topGiftVis"]
                    assert info["moreAdminExists"] == (role == "admin")
                    assert info["moreGiftText"] == expected_gift
                    if w <= 389:
                        assert not info["tabMarketVis"] and info["tabLinkCount"] == 4, info
                    else:
                        assert info["tabMarketVis"] and info["tabLinkCount"] == 5, info
                else:
                    assert info["topGiftVis"] and info["topGiftText"] == expected_gift
                    assert info["topAdminVis"] == (role == "admin")

                # Real scroll + click first/last item in .tabbar-menu on landscape & narrow portrait
                if is_mobile and role == "admin" and unseen == 3 and (w, h) in [(320, 568), (360, 640), (390, 844), (568, 320), (667, 375), (844, 390)]:
                    page.locator(".tabbar-more-btn").click()
                    page.wait_for_timeout(80)
                    menu_geo = page.evaluate("""() => {
                        const menu = document.querySelector('.tabbar-menu');
                        const r = menu.getBoundingClientRect();
                        const st = getComputedStyle(menu);
                        const moreMarket = menu.querySelector('.tabbar-more-market');
                        const tabMarket = document.querySelector('.tabbar .tabbar-market');
                        const vis = (el) => Boolean(el && getComputedStyle(el).display !== 'none' && !el.hidden);
                        const visibleItems = [...menu.children].filter(vis);
                        return {
                            top: r.top,
                            bottom: r.bottom,
                            scrollHeight: menu.scrollHeight,
                            clientHeight: menu.clientHeight,
                            overflowY: st.overflowY,
                            moreMarketVis: vis(moreMarket),
                            tabMarketVis: vis(tabMarket),
                            visibleCount: visibleItems.length,
                            firstMinH: parseFloat(getComputedStyle(visibleItems[0]).minHeight),
                            lastText: visibleItems[visibleItems.length - 1].textContent,
                        };
                    }""")
                    assert menu_geo["top"] >= 0, f".tabbar-menu top < 0 on {w}x{h}: {menu_geo}"
                    assert menu_geo["overflowY"] == "auto", menu_geo
                    assert menu_geo["firstMinH"] >= 44, menu_geo
                    # No duplicate visible Маркет link
                    assert menu_geo["moreMarketVis"] != menu_geo["tabMarketVis"], f"dup market on {w}x{h}: {menu_geo}"

                    page.screenshot(path=str(artifacts_dir / f"more_menu_admin_{w}x{h}.png"))

                    # Scroll to top and click first visible item, verifying it's within menu viewport
                    menu_el = page.locator(".tabbar-menu")
                    menu_el.evaluate("el => { el.scrollTop = 0; }")
                    first_item = page.evaluate("""() => {
                        const m = document.querySelector('.tabbar-menu');
                        const items = [...m.children].filter(e => getComputedStyle(e).display !== 'none');
                        const mr = m.getBoundingClientRect();
                        const ir = items[0].getBoundingClientRect();
                        return { text: items[0].textContent, inView: ir.top >= mr.top - 1 && ir.bottom <= mr.bottom + 1 };
                    }""")
                    assert first_item["inView"], f"first item not visible after scroll top on {w}x{h}: {first_item}"
                    menu_el.evaluate("el => { el.scrollTop = el.scrollHeight; }")
                    last_item = page.evaluate("""() => {
                        const m = document.querySelector('.tabbar-menu');
                        const items = [...m.children].filter(e => getComputedStyle(e).display !== 'none');
                        const mr = m.getBoundingClientRect();
                        const ir = items[items.length - 1].getBoundingClientRect();
                        return { text: items[items.length - 1].textContent, inView: ir.top >= mr.top - 1 && ir.bottom <= mr.bottom + 1 };
                    }""")
                    assert last_item["inView"], f"last item not visible after scroll bottom on {w}x{h}: {last_item}"

                    # Click first visible item (Смотреть or Маркет) & verify navigation works
                    menu_el.evaluate("el => { el.scrollTop = 0; }")
                    page.locator(".tabbar-menu a").filter(has_text=first_item["text"]).click()
                    page.wait_for_timeout(80)
                    assert "/market.html" in page.url or "/live.html" in page.url, page.url
                ctx.close()

    # Verify active highlight on /market.html at 320x568 highlights «Ещё» and menu's «Маркет»
    ctx = browser.new_context(viewport={"width": 320, "height": 568})
    page = ctx.new_page()
    def h_mk(route):
        u = route.request.url
        if "/me/gifts/unseen-count" in u: return json_resp(route, {"count": 0})
        if "/api/v1/me" in u: return json_resp(route, {"id": 1, "login": "user", "role": "user", "elo": 1200, "balance": 100})
        return json_resp(route, {"items": [], "sets": [], "cases": [], "listings": []})
    page.route("**/api/v1/**", h_mk)
    page.goto(f"{base_url}/market.html", wait_until="networkidle")
    more_color = page.evaluate("() => getComputedStyle(document.querySelector('.tabbar-more-btn')).color")
    assert page.locator(".tabbar-more-btn.tabbar-more-market-active").count() == 1
    page.locator(".tabbar-more-btn").click()
    assert "active" in (page.locator(".tabbar-menu .tabbar-more-market").get_attribute("class") or "")
    assert more_color != "", more_color
    ctx.close()
    print("[PASS] layout_responsive_landscape_and_narrow_tabbar")


def test_notification_double_decrement_and_read_all(browser, base_url):
    # Case 1a: /action delayed, /read triggered across interfaces -> MUST lock /read synchronously;
    # and even when both requests complete in either order (simulated via direct fetch + action),
    # unreadCount decrements EXACTLY once (2 -> 1).
    def make_pair():
        return [
            {"id": 10, "kind": "friend_request", "title": "Заявка 10", "body": "a", "read": False, "created_at": "2026-12-20T07:00:00Z", "href": "/friends.html", "data": {"friendship_id": 1, "requester_id": 2}, "action_state": "pending", "allowed_actions": ["accept", "decline"]},
            {"id": 11, "kind": "friend_request", "title": "Заявка 11", "body": "b", "read": False, "created_at": "2026-12-20T06:00:00Z", "href": "/friends.html", "data": {"friendship_id": 2, "requester_id": 3}, "action_state": "pending", "allowed_actions": ["accept", "decline"]},
        ]

    # (a) Cross-UI busy lock: start /action from popover, verify page's «Прочитать» and action buttons are disabled synchronously
    ctx = browser.new_context(viewport={"width": 1280, "height": 800})
    page = ctx.new_page()
    page.add_init_script("""
      const orig = window.fetch;
      window.__resolveAction = null;
      window.fetch = (u, o) => {
        if (typeof u === 'string' && u.includes('/notifications/10/action')) {
          return new Promise(r => { window.__resolveAction = () => r(new Response(JSON.stringify({status:'declined'}), {status:200, headers:{'content-type':'application/json'}})); });
        }
        return orig(u, o);
      };
    """)
    items = make_pair()
    def h_a(route):
        u = route.request.url
        if "/me/gifts/unseen-count" in u: return json_resp(route, {"count": 0})
        if "/api/v1/me" in u: return json_resp(route, {"id": 1, "login": "bob", "role": "user", "elo": 1200, "balance": 100})
        if "/api/v1/notifications" in u: return json_resp(route, {"items": items, "unread_count": 2, "next_cursor": None})
        return json_resp(route, {})
    page.route("**/api/v1/**", h_a)
    page.goto(f"{base_url}/notifications.html", wait_until="networkidle")
    page.locator(".notif-bell-btn").click()
    page.wait_for_timeout(100)
    page.locator(".notif-popover .notif-actions[data-notif-id='10'] button:has-text('Отклонить')").click()
    page.wait_for_function("() => typeof window.__resolveAction === 'function'")
    page_card_btns = page.locator("main .notif-card[data-notif-id='10'] button")
    assert page_card_btns.count() >= 3
    for i in range(page_card_btns.count()):
        assert page_card_btns.nth(i).is_disabled(), f"button {i} on page must be locked while popover action runs"
    page.evaluate("() => window.__resolveAction()")
    page.wait_for_timeout(100)
    assert page.locator(".notif-header-badge").inner_text() == "1 новых"
    assert page.locator(".notif-bell-btn .notif-badge").inner_text() == "1"
    ctx.close()

    # (b) Both completion orders on shared state module (commitRead -> commitAction AND commitAction -> commitRead)
    ctx = browser.new_context(viewport={"width": 1280, "height": 800})
    page = ctx.new_page()
    page.route("**/api/v1/**", lambda r: json_resp(r, {"id": 1, "login": "bob", "role": "user", "elo": 1200, "balance": 100}))
    page.goto(f"{base_url}/index.html", wait_until="domcontentloaded")
    both_ok = page.evaluate("""async () => {
        const s1 = await import('/js/notification-state.js?t=1');
        s1.syncUnreadFromServer(2, s1.getMutationRev());
        const item1 = { id: 10, read: false, action_state: 'pending', allowed_actions: ['accept', 'decline'] };
        s1.registerNotificationItem(item1);
        const r1 = s1.commitNotificationRead(item1);
        const a1 = s1.commitNotificationAction(item1, { action_state: 'declined', allowed_actions: [] });

        const s2 = await import('/js/notification-state.js?t=2');
        s2.syncUnreadFromServer(2, s2.getMutationRev());
        const item2 = { id: 10, read: false, action_state: 'pending', allowed_actions: ['accept', 'decline'] };
        s2.registerNotificationItem(item2);
        const a2 = s2.commitNotificationAction(item2, { action_state: 'declined', allowed_actions: [] });
        const r2 = s2.commitNotificationRead(item2);

        // (c) /action overlapping /read-all preserves action_state and keeps count === 0
        const s3 = await import('/js/notification-state.js?t=3');
        s3.syncUnreadFromServer(2, s3.getMutationRev());
        const item3 = { id: 10, read: false, action_state: 'pending', allowed_actions: ['accept', 'decline'] };
        s3.registerNotificationItem(item3);
        const ra = s3.commitNotificationReadAll([10, 11]);
        const a3 = s3.commitNotificationAction(item3, { action_state: 'declined', allowed_actions: [] });

        return {
            readThenAction: [r1.count, a1.count, a1.transitionedToRead],
            actionThenRead: [a2.count, r2.count, r2.transitionedToRead],
            readAllThenAction: [ra.count, a3.count, a3.action_state, a3.transitionedToRead],
        };
    }""")
    assert both_ok["readThenAction"] == [1, 1, False], both_ok
    assert both_ok["actionThenRead"] == [1, 1, False], both_ok
    assert both_ok["readAllThenAction"] == [0, 0, "declined", False], both_ok
    ctx.close()
    print("[PASS] notification_double_decrement_and_read_all")


def test_notification_stale_gets_and_accept_binding(browser, base_url):
    # Deterministic tests for ALL 3 delayed GETs:
    # 1. refreshUnreadStateQuietly (/notifications/unread-count) started BEFORE decline
    # 2. loadInitial (/notifications?limit=20) started BEFORE decline
    # 3. onLoadMore (/notifications?before_id=10) started BEFORE decline
    ctx = browser.new_context(viewport={"width": 1280, "height": 800})
    page = ctx.new_page()
    page.add_init_script("""
      const orig = window.fetch;
      window.__gates = { unread: null, initial: null, more: null, failedPoll: 0 };
      window.fetch = (u, o) => {
        if (typeof u === 'string' && u.includes('/notifications/unread-count')) {
          return new Promise(r => { window.__gates.unread = (cnt) => r(new Response(JSON.stringify({count:cnt}), {status:200, headers:{'content-type':'application/json'}})); });
        }
        if (typeof u === 'string' && u.includes('/notifications?before_id=10')) {
          return new Promise(r => { window.__gates.more = (payload) => r(new Response(JSON.stringify(payload), {status:200, headers:{'content-type':'application/json'}})); });
        }
        if (typeof u === 'string' && u.includes('/notifications?limit=20') && !window.__initialDone) {
          window.__initialDone = true;
          return new Promise(r => { window.__gates.initial = (payload) => r(new Response(JSON.stringify(payload), {status:200, headers:{'content-type':'application/json'}})); });
        }
        if (typeof u === 'string' && u.includes('/notifications?limit=10') && window.__failPoll) {
          window.__gates.failedPoll += 1;
          return Promise.resolve(new Response(JSON.stringify({error:{code:'ERR',message:'fail'}}), {status:500, headers:{'content-type':'application/json'}}));
        }
        return orig(u, o);
      };
    """)
    n10 = {"id": 10, "kind": "friend_request", "title": "Заявка 10", "body": "a", "read": False, "created_at": "2026-12-20T07:00:00Z", "href": "/friends.html", "data": {"friendship_id": 1, "requester_id": 2}, "action_state": "pending", "allowed_actions": ["accept", "decline"]}
    n12 = {"id": 12, "kind": "friend_request", "title": "Заявка 12", "body": "b", "read": False, "created_at": "2026-12-20T07:30:00Z", "href": "/friends.html", "data": {"friendship_id": 3, "requester_id": 4}, "action_state": "pending", "allowed_actions": ["accept", "decline"]}
    n5 = {"id": 5, "kind": "friend_request", "title": "Заявка 5", "body": "old", "read": False, "created_at": "2026-12-20T05:00:00Z", "href": "/friends.html", "data": {"friendship_id": 2, "requester_id": 3}, "action_state": "pending", "allowed_actions": ["accept", "decline"]}
    n11 = {"id": 11, "kind": "match_invite", "title": "Вызов 11", "body": "c", "read": False, "created_at": "2026-12-20T08:00:00Z", "href": "/friends.html", "data": {"invite_code": "abc"}, "action_state": "pending", "allowed_actions": ["accept", "decline"], "game_id": None}

    srv_state = {"unread": 2, "declined": set()}
    def h(route):
        u = route.request.url
        if "/me/gifts/unseen-count" in u: return json_resp(route, {"count": 0})
        if "/api/v1/me" in u: return json_resp(route, {"id": 1, "login": "bob", "role": "user", "elo": 1200, "balance": 100})
        if "/notifications/10/action" in u:
            srv_state["declined"].add(10)
            srv_state["unread"] = max(0, srv_state["unread"] - 1)
            return json_resp(route, {"status": "declined"})
        if "/notifications/12/action" in u:
            srv_state["declined"].add(12)
            srv_state["unread"] = max(0, srv_state["unread"] - 1)
            return json_resp(route, {"status": "declined"})
        if "/notifications/11/action" in u: return json_resp(route, {"status": "accepted", "game_id": GAME_ID})
        if "/api/v1/notifications?limit=10" in u:
            cur_items = [
                {**it, "read": True, "action_state": "declined", "allowed_actions": []}
                if it["id"] in srv_state["declined"] else it
                for it in (n12, n10)
            ]
            return json_resp(route, {"items": cur_items, "unread_count": srv_state["unread"], "next_cursor": None})
        return json_resp(route, {})

    page.route("**/api/v1/**", h)
    page.goto(f"{base_url}/notifications.html", wait_until="domcontentloaded")
    page.wait_for_function("() => typeof window.__gates.initial === 'function'")

    # While loadInitial is pending, open popover and decline item 10 (2 -> 1)!
    page.locator(".notif-bell-btn").click()
    page.wait_for_timeout(100)
    page.locator(".notif-popover .notif-actions[data-notif-id='10'] button:has-text('Отклонить')").click()
    page.wait_for_timeout(100)

    # Resolve delayed loadInitial (started BEFORE decline) with stale unread_count=2 and stale item 10 pending
    page.evaluate("p => window.__gates.initial(p)", {"items": [n12, n10], "unread_count": 2, "next_cursor": 10})
    page.wait_for_timeout(120)
    assert page.locator(".notif-header-badge").inner_text() == "1 новых", "stale loadInitial must not revert badge"
    assert page.locator(".notif-bell-btn .notif-badge").inner_text() == "1"
    assert "Отклонено" in page.locator("main .notif-card[data-notif-id='10']").inner_text()
    assert page.locator("main .notif-card[data-notif-id='10'] button:has-text('Принять')").count() == 0

    # Start refreshUnreadStateQuietly BEFORE declining item 12 (so it's genuinely stale!)
    page.evaluate("() => window.dispatchEvent(new Event('focus'))")
    page.wait_for_function("() => typeof window.__gates.unread === 'function'")
    page.locator(".notif-popover .notif-actions[data-notif-id='12'] button:has-text('Отклонить')").click()
    page.wait_for_timeout(100)
    assert page.locator(".notif-header-badge").is_hidden()
    page.evaluate("() => window.__gates.unread(1)")
    page.wait_for_timeout(120)
    assert page.locator(".notif-header-badge").is_hidden(), "stale unread-count GET must not revert badge"
    assert page.locator(".notif-bell-btn .notif-badge").is_hidden()

    # Test delayed onLoadMore (/notifications?before_id=10) appends new page WITHOUT reverting count
    # Also simulate a mutation overlapping onLoadMore by declining AFTER starting loadMore on a fresh 1-item page
    ctx3 = browser.new_context(viewport={"width": 1280, "height": 800})
    p3 = ctx3.new_page()
    p3.add_init_script("""
      const orig = window.fetch;
      window.__moreGate = null;
      window.fetch = (u, o) => {
        if (typeof u === 'string' && u.includes('/notifications?before_id=10')) {
          return new Promise(r => { window.__moreGate = (payload) => r(new Response(JSON.stringify(payload), {status:200, headers:{'content-type':'application/json'}})); });
        }
        return orig(u, o);
      };
    """)
    def h3(route):
        u = route.request.url
        if "/me/gifts/unseen-count" in u: return json_resp(route, {"count": 0})
        if "/api/v1/me" in u: return json_resp(route, {"id": 1, "login": "bob", "role": "user", "elo": 1200, "balance": 100})
        if "/notifications/10/action" in u: return json_resp(route, {"status": "declined"})
        if "/api/v1/notifications?limit=20" in u: return json_resp(route, {"items": [n10], "unread_count": 1, "next_cursor": 10})
        if "/api/v1/notifications?limit=10" in u: return json_resp(route, {"items": [n10], "unread_count": 1, "next_cursor": None})
        return json_resp(route, {})
    p3.route("**/api/v1/**", h3)
    p3.goto(f"{base_url}/notifications.html", wait_until="networkidle")
    p3.locator(".notif-load-more").click()
    p3.wait_for_function("() => typeof window.__moreGate === 'function'")
    p3.locator("main .notif-card[data-notif-id='10'] button:has-text('Отклонить')").click()
    p3.wait_for_timeout(100)
    assert p3.locator(".notif-header-badge").is_hidden()
    p3.evaluate("p => window.__moreGate(p)", {"items": [n5], "unread_count": 1, "next_cursor": 5})
    p3.wait_for_timeout(120)
    assert p3.locator("main .notif-card[data-notif-id='5']").count() == 1, "page item must be appended"
    assert p3.locator(".notif-header-badge").is_hidden(), "stale onLoadMore must not revert badge"
    assert p3.locator(".notif-load-more").is_visible(), "cursor must stay preserved"
    ctx3.close()

    # Explicitly trigger a failing GET poll and verify it actually happened without reverting state
    page.evaluate("() => { window.__failPoll = true; window.dispatchEvent(new Event('focus')); }")
    page.wait_for_function("() => window.__gates.failedPoll >= 1")
    page.wait_for_timeout(100)
    assert "Отклонено" in page.locator("main .notif-card[data-notif-id='10']").inner_text()
    assert page.locator(".notif-header-badge").is_hidden()

    # Verify accept match_invite dispatches event via binding BEFORE navigating to game
    ctx2 = browser.new_context(viewport={"width": 1280, "height": 800})
    p2 = ctx2.new_page()
    accept_events = []
    p2.expose_binding("recordAcceptEv", lambda source, payload: accept_events.append(payload))
    p2.add_init_script("window.addEventListener('chessdep:notifications-updated', (e) => window.recordAcceptEv(e.detail));")
    def h2(route):
        u = route.request.url
        if "/me/gifts/unseen-count" in u: return json_resp(route, {"count": 0})
        if "/api/v1/me" in u: return json_resp(route, {"id": 1, "login": "bob", "role": "user", "elo": 1200, "balance": 100})
        if "/notifications/11/action" in u: return json_resp(route, {"status": "accepted", "game_id": GAME_ID})
        if "/api/v1/notifications" in u: return json_resp(route, {"items": [n11], "unread_count": 1, "next_cursor": None})
        return json_resp(route, {})
    p2.route("**/api/v1/**", h2)
    p2.goto(f"{base_url}/notifications.html", wait_until="networkidle")
    p2.locator("main .notif-card[data-notif-id='11'] button:has-text('Принять')").click()
    p2.wait_for_url(f"**/game.html?id={GAME_ID}")
    matched = [ev for ev in accept_events if ev.get("itemId") == 11]
    assert matched, f"event not dispatched before redirect: {accept_events}"
    ev = matched[-1]
    assert ev["read"] is True and ev["count"] == 0 and ev["action_state"] == "accepted" and ev["allowed_actions"] == [] and ev["game_id"] == GAME_ID, ev
    ctx2.close()
    ctx.close()
    print("[PASS] notification_stale_gets_and_accept_binding")


def test_notification_review_3_defects(browser, base_url):
    def make_req(nid, title, read=False):
        return {
            "id": nid,
            "kind": "friend_request",
            "title": title,
            "body": "alice",
            "read": read,
            "created_at": "2026-12-20T07:00:00Z",
            "href": "/friends.html",
            "data": {"friendship_id": nid, "requester_id": nid + 100},
            "action_state": "pending",
            "allowed_actions": ["accept", "decline"],
        }

    # --- 1. Decline during delayed onLoadMore (both success and error) ---
    for fail_more in (False, True):
        ctx = browser.new_context(viewport={"width": 1280, "height": 800})
        page = ctx.new_page()
        action_posts = []
        n10 = make_req(10, "Заявка 10")
        n5 = make_req(5, "Заявка 5", read=False)
        page.add_init_script("""
          const orig = window.fetch;
          window.__moreGate = null;
          window.fetch = (u, o) => {
            if (typeof u === 'string' && u.includes('before_id=10')) {
              return new Promise(r => {
                window.__moreGate = (status, payload) => r(new Response(
                  JSON.stringify(payload),
                  { status, headers: { 'content-type': 'application/json' } }
                ));
              });
            }
            return orig(u, o);
          };
        """)

        def h1(route):
            u = route.request.url
            if "/me/gifts/unseen-count" in u: return json_resp(route, {"count": 0})
            if "/api/v1/me" in u: return json_resp(route, {"id": 1, "login": "bob", "role": "user", "elo": 1200, "balance": 100})
            if "/notifications/10/action" in u:
                action_posts.append(u)
                return json_resp(route, {"status": "declined"})
            if "/api/v1/notifications?limit=20" in u: return json_resp(route, {"items": [n10], "unread_count": 1, "next_cursor": 10})
            if "/api/v1/notifications?limit=10" in u: return json_resp(route, {"items": [n10], "unread_count": 1, "next_cursor": None})
            return json_resp(route, {})

        page.route("**/api/v1/**", h1)
        page.goto(f"{base_url}/notifications.html", wait_until="networkidle")
        page.locator(".notif-load-more").click()
        page.wait_for_function("() => typeof window.__moreGate === 'function'")

        # Decline item 10 via popover while loadMore is in flight
        page.locator(".notif-bell-btn").click()
        page.wait_for_timeout(80)
        page.locator(".notif-popover .notif-actions[data-notif-id='10'] button:has-text('Отклонить')").click()
        page.wait_for_timeout(80)

        # Card on main page MUST update IMMEDIATELY while loadMore is still pending!
        card10 = page.locator("main .notif-card[data-notif-id='10']")
        assert page.locator(".notif-header-badge").is_hidden()
        assert page.locator(".notif-bell-btn .notif-badge").is_hidden()
        assert "unread" not in (card10.get_attribute("class") or "").split()
        assert card10.locator("button:has-text('Принять')").count() == 0
        assert card10.locator("button:has-text('Отклонить')").count() == 0
        assert card10.locator("button:has-text('Прочитать')").count() == 0
        assert "Отклонено" in card10.inner_text()

        # Resolve delayed loadMore (success or HTTP 500)
        if fail_more:
            page.evaluate("() => window.__moreGate(500, { error: { code: 'ERR', message: 'more_fail' } })")
        else:
            page.evaluate("p => window.__moreGate(200, p)", {"items": [n5], "unread_count": 1, "next_cursor": 5})
        page.wait_for_timeout(120)

        assert page.locator(".notif-header-badge").is_hidden()
        assert page.locator(".notif-bell-btn .notif-badge").is_hidden()
        assert "unread" not in (card10.get_attribute("class") or "").split()
        assert card10.locator("button:has-text('Принять')").count() == 0
        assert card10.locator("button:has-text('Отклонить')").count() == 0
        assert card10.locator("button:has-text('Прочитать')").count() == 0
        assert "Отклонено" in card10.inner_text()
        assert page.locator(".notif-load-more").is_visible()
        if not fail_more:
            assert page.locator("main .notif-card[data-notif-id='5']").count() == 1
        assert len(action_posts) == 1
        ctx.close()

    # --- 2. read-all protects previously unknown item in delayed loadMore,
    #        while a fresh GET started AFTER read-all shows genuinely new unread item ---
    ctx = browser.new_context(viewport={"width": 1280, "height": 800})
    page = ctx.new_page()
    srv2 = {"unread": 2, "read_all_done": False}
    n10 = make_req(10, "Заявка 10")
    n5 = make_req(5, "Заявка 5")
    n99 = make_req(99, "Новая заявка 99", read=False)
    page.add_init_script("""
      const orig = window.fetch;
      window.__moreGate2 = null;
      window.fetch = (u, o) => {
        if (typeof u === 'string' && u.includes('before_id=10')) {
          return new Promise(r => {
            window.__moreGate2 = (payload) => r(new Response(JSON.stringify(payload), { status: 200, headers: { 'content-type': 'application/json' } }));
          });
        }
        return orig(u, o);
      };
    """)

    def h2(route):
        u = route.request.url
        if "/me/gifts/unseen-count" in u: return json_resp(route, {"count": 0})
        if "/api/v1/me" in u: return json_resp(route, {"id": 1, "login": "bob", "role": "user", "elo": 1200, "balance": 100})
        if "/notifications/read-all" in u:
            srv2["read_all_done"] = True
            srv2["unread"] = 0
            return json_resp(route, {"ok": True})
        if "/api/v1/notifications?limit=20" in u:
            return json_resp(route, {"items": [n10], "unread_count": srv2["unread"], "next_cursor": 10})
        if "/api/v1/notifications?limit=10" in u:
            if srv2["read_all_done"]:
                return json_resp(route, {"items": [n99, {**n10, "read": True}], "unread_count": 1, "next_cursor": None})
            return json_resp(route, {"items": [n10], "unread_count": srv2["unread"], "next_cursor": None})
        return json_resp(route, {})

    page.route("**/api/v1/**", h2)
    page.goto(f"{base_url}/notifications.html", wait_until="networkidle")
    page.locator(".notif-load-more").click()
    page.wait_for_function("() => typeof window.__moreGate2 === 'function'")
    page.locator(".notif-mark-all-btn").click()
    page.wait_for_timeout(120)
    assert page.locator(".notif-header-badge").is_hidden()
    assert page.locator(".notif-bell-btn .notif-badge").is_hidden()

    # Resolve stale loadMore containing previously UNKNOWN unread item n5
    page.evaluate("p => window.__moreGate2(p)", {"items": [n5], "unread_count": 2, "next_cursor": 5})
    page.wait_for_timeout(120)
    card5 = page.locator("main .notif-card[data-notif-id='5']")
    assert card5.count() == 1
    assert "unread" not in (card5.get_attribute("class") or "").split()
    assert card5.locator("button:has-text('Прочитать')").count() == 0
    assert card5.locator("button:has-text('Принять')").count() == 1  # action_state independent!
    assert page.locator(".notif-header-badge").is_hidden()
    assert page.locator(".notif-bell-btn .notif-badge").is_hidden()
    assert page.locator(".notif-load-more").is_visible()

    # Fresh GET started AFTER read-all MUST show genuinely new unread item n99 as unread!
    page.evaluate("() => window.dispatchEvent(new Event('focus'))")
    page.wait_for_timeout(150)
    card99 = page.locator("main .notif-card[data-notif-id='99']")
    assert card99.count() == 1
    assert "unread" in (card99.get_attribute("class") or "").split()
    assert card99.locator("button:has-text('Прочитать')").count() == 1
    assert page.locator(".notif-header-badge").inner_text() == "1 новых"
    assert page.locator(".notif-bell-btn .notif-badge").inner_text() == "1"
    ctx.close()

    # --- 3. HTTP 500 on /read-all from BOTH page AND popover preserves individual decline
    #        and blocks parallel /read-all across both UIs ---
    for source in ("page", "popover"):
        ctx = browser.new_context(viewport={"width": 1280, "height": 800})
        page = ctx.new_page()
        read_all_posts = []
        action_posts = []
        n10 = make_req(10, "Заявка 10")
        n11 = make_req(11, "Заявка 11")
        page.add_init_script("""
          const orig = window.fetch;
          window.__failReadAll = null;
          window.fetch = (u, o) => {
            if (typeof u === 'string' && u.includes('/notifications/read-all')) {
              return new Promise(r => {
                window.__failReadAll = () => r(new Response(JSON.stringify({ error: { code: 'ERR', message: 'boom' } }), { status: 500, headers: { 'content-type': 'application/json' } }));
              });
            }
            return orig(u, o);
          };
        """)

        def h3(route):
            u = route.request.url
            if "/me/gifts/unseen-count" in u: return json_resp(route, {"count": 0})
            if "/api/v1/me" in u: return json_resp(route, {"id": 1, "login": "bob", "role": "user", "elo": 1200, "balance": 100})
            if "/notifications/10/action" in u:
                action_posts.append(u)
                return json_resp(route, {"status": "declined"})
            if "/notifications/read-all" in u:
                read_all_posts.append(u)
                return json_resp(route, {"error": {"code": "ERR", "message": "boom"}}, status=500)
            if "/api/v1/notifications" in u: return json_resp(route, {"items": [n10, n11], "unread_count": 2, "next_cursor": None})
            return json_resp(route, {})

        page.route("**/api/v1/**", h3)
        page.goto(f"{base_url}/notifications.html", wait_until="networkidle")

        if source == "page":
            page.locator(".notif-mark-all-btn").click()
            page.wait_for_function("() => typeof window.__failReadAll === 'function'")
            page.locator(".notif-bell-btn").click()
            page.wait_for_timeout(80)
        else:
            page.locator(".notif-bell-btn").click()
            page.wait_for_timeout(80)
            page.locator(".notif-popover button:has-text('Прочитать все')").click()
            page.wait_for_function("() => typeof window.__failReadAll === 'function'")

        # Both «Прочитать все» buttons MUST be disabled synchronously (no parallel /read-all!)
        assert page.locator(".notif-mark-all-btn").is_disabled()
        assert page.locator(".notif-popover button:has-text('Прочитать все')").is_disabled()

        # Decline item 10 while /read-all is still in flight
        if source == "page":
            page.locator("main .notif-card[data-notif-id='10'] button:has-text('Отклонить')").click()
        else:
            page.locator(".notif-popover .notif-actions[data-notif-id='10'] button:has-text('Отклонить')").click()
        page.wait_for_timeout(120)

        # Now fail /read-all with HTTP 500
        page.evaluate("() => window.__failReadAll()")
        page.wait_for_timeout(120)

        card10 = page.locator("main .notif-card[data-notif-id='10']")
        assert page.locator(".notif-header-badge").inner_text() == "1 новых", f"{source}: page badge mismatch"
        assert page.locator(".notif-bell-btn .notif-badge").inner_text() == "1", f"{source}: bell badge mismatch"
        assert "unread" not in (card10.get_attribute("class") or "").split()
        assert "Отклонено" in card10.inner_text()
        assert card10.locator("button:has-text('Принять')").count() == 0
        assert card10.locator("button:has-text('Отклонить')").count() == 0
        assert card10.locator("button:has-text('Прочитать')").count() == 0
        assert not page.locator(".notif-mark-all-btn").is_disabled()
        assert not page.locator(".notif-popover button:has-text('Прочитать все')").is_disabled()
        assert len(action_posts) == 1
        ctx.close()
    print("[PASS] notification_review_3_defects")


def test_friend_picker_controlled_race(browser, base_url):
    ctx = browser.new_context(viewport={"width": 1280, "height": 800})
    page = ctx.new_page()
    page.route("**/api/v1/**", lambda r: json_resp(r, {"id": 1, "login": "alice", "role": "user", "elo": 1200, "balance": 100}) if "/api/v1/me" in r.request.url else json_resp(r, {"items": []}))
    page.goto(f"{base_url}/index.html", wait_until="domcontentloaded")
    page.wait_for_timeout(100)
    res = page.evaluate("""async () => {
        const order = [];
        let rejectFriends = null;
        window.fetch = (u) => {
            if (typeof u === 'string' && u.includes('/friends')) {
                return new Promise((_, rej) => {
                    rejectFriends = () => {
                        order.push('friends_rejected');
                        rej(new Error('friends_down'));
                    };
                });
            }
            if (typeof u === 'string' && u.includes('/users/search')) {
                order.push('search_resolved');
                return Promise.resolve(new Response(JSON.stringify({ items: [{ id: 9, login: 'target_user', elo: 1350 }] }), { status: 200, headers: { 'content-type': 'application/json' } }));
            }
            return Promise.resolve(new Response(JSON.stringify({ items: [] }), { status: 200, headers: { 'content-type': 'application/json' } }));
        };
        const { createFriendPicker } = await import('/js/friend-picker.js');
        const el = createFriendPicker({ searchAll: true });
        document.body.appendChild(el);
        const inp = el.querySelector('input');
        inp.value = 'ta';
        inp.dispatchEvent(new Event('input'));
        await new Promise(r => setTimeout(r, 260));
        const beforeReject = el.textContent;
        if (typeof rejectFriends !== 'function') throw new Error('friends request missing');
        rejectFriends();
        await new Promise(r => setTimeout(r, 30));
        const afterReject = el.textContent;
        inp.value = '';
        inp.dispatchEvent(new Event('input'));
        await new Promise(r => setTimeout(r, 30));
        const afterClear = el.textContent;
        return { order, beforeReject, afterReject, afterClear };
    }""")
    assert res["order"] == ["search_resolved", "friends_rejected"], res["order"]
    assert "target_user" in res["beforeReject"] and "target_user" in res["afterReject"], res
    assert "friends_down" not in res["afterReject"], res
    assert "friends_down" in res["afterClear"] and "Повторить" in res["afterClear"], res
    ctx.close()
    print("[PASS] friend_picker_controlled_race")


def test_case_transitionend_live(browser, base_url):
    ctx = browser.new_context(viewport={"width": 1280, "height": 800})
    page = ctx.new_page()
    def handle(route):
        u = route.request.url
        if "/me/gifts/unseen-count" in u: return json_resp(route, {"count": 0})
        if "/api/v1/me" in u: return json_resp(route, {"id": 1, "login": "alice", "role": "user", "elo": 1200, "balance": 100})
        if "/inventory?kind=case" in u:
            return json_resp(route, [{"id": 1, "kind": "case", "status": "owned", "case": {"id": 7, "name": "Live Case"}}])
        if "/cases/7" in u:
            return json_resp(route, {
                "case": {"id": 7, "name": "Live Case", "price": 100},
                "drops": [{"def": {"id": 14, "name": "Pawn", "kind": "piece", "rarity": "common", "value": 50, "set_name": "S", "collection_name": "C", "images": {}}, "chance": 100}],
            })
        if "/inventory/1/open" in u:
            pawn_def = {"id": 14, "name": "Pawn", "kind": "piece", "rarity": "common", "value": 50, "set_name": "S", "collection_name": "C", "images": {}}
            return json_resp(route, {
                "strip": [14] * 10,
                "defs": {"14": pawn_def},
                "win_index": 5,
                "item": {"id": 99, "kind": "piece", "exterior": "fn", "image": None, "def": pawn_def},
            })
        return json_resp(route, {"items": []})

    page.route("**/api/v1/**", handle)
    page.goto(f"{base_url}/case.html?item=1", wait_until="networkidle")
    page.locator("button:has-text('Открыть')").click()
    page.wait_for_selector(".strip-track")
    page.wait_for_timeout(120)

    # Fire wrong propertyName and child target transitionend -> modal must NOT open!
    page.evaluate("""() => {
        const track = document.querySelector('.strip-track');
        track.dispatchEvent(new TransitionEvent('transitionend', { propertyName: 'opacity', bubbles: true }));
        const child = track.firstElementChild;
        if (child) child.dispatchEvent(new TransitionEvent('transitionend', { propertyName: 'transform', bubbles: true }));
    }""")
    page.wait_for_timeout(120)
    assert page.locator(".overlay.open").count() == 0, "unrelated transitionend ended roll early"

    # Now fire real transform transitionend on track -> modal opens ONCE
    page.evaluate("""() => {
        const track = document.querySelector('.strip-track');
        track.dispatchEvent(new TransitionEvent('transitionend', { propertyName: 'transform', bubbles: true }));
        track.dispatchEvent(new TransitionEvent('transitionend', { propertyName: 'transform', bubbles: true }));
    }""")
    page.locator(".overlay.open").wait_for(state="visible")
    assert page.locator(".overlay.open").count() == 1
    ctx.close()

    # Backup timer path: with no transitionend fired, setTimeout(6000) finishes roll (fast-forwarded via page.clock)
    ctx2 = browser.new_context(viewport={"width": 1280, "height": 800})
    p2 = ctx2.new_page()
    p2.route("**/api/v1/**", handle)
    p2.goto(f"{base_url}/case.html?item=1", wait_until="networkidle")
    p2.evaluate("""() => {
        const origST = window.setTimeout;
        window.__backupCallbacks = [];
        window.setTimeout = (fn, ms, ...args) => {
            if (ms === 6000) {
                window.__backupCallbacks.push(() => fn(...args));
                return 99999;
            }
            return origST(fn, ms, ...args);
        };
    }""")
    p2.locator("button:has-text('Открыть')").click()
    p2.wait_for_function("() => window.__backupCallbacks.length === 1")
    p2.wait_for_timeout(100)
    assert p2.locator(".overlay.open").count() == 0, "backup timer must not fire before 6000ms"
    p2.evaluate("() => window.__backupCallbacks[0]()")
    p2.locator(".overlay.open").wait_for(state="visible")
    assert p2.locator(".overlay.open").count() == 1, "backup timer must finish roll"
    ctx2.close()
    print("[PASS] case_transitionend_live")


def test_market_item_trade_history_leaderboard_items_nav(browser, base_url):
    ctx = browser.new_context(viewport={"width": 1280, "height": 800})
    page = ctx.new_page()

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
        if "/me/gifts/unseen-count" in url: return json_resp(route, {"count": 0})
        if "/api/v1/me" in url: return json_resp(route, {"id": 1, "login": "alice", "role": "user", "elo": 1200, "balance": 100})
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
            return json_resp(route, [{"rank": 1, "login": "alice", "elo": 1200, "balance": 100}])
        return json_resp(route, {"items": [], "next_before": None, "next_before_id": None})

    page.route("**/api/v1/**", handle_case)

    # 19. market-item case vs skin wear column
    page.goto(f"{base_url}/market-item.html?case=1", wait_until="networkidle")
    assert "Износ" not in page.locator(".mk-table thead").first.inner_text()
    page.goto(f"{base_url}/market-item.html?def=14", wait_until="networkidle")
    assert "Износ" in page.locator(".mk-table thead").first.inner_text()

    # 20. trade-history fallback: check specific row has plain text and NO /market-item.html?case= link
    page.goto(f"{base_url}/trade-history.html", wait_until="networkidle")
    legacy_row = page.locator("tbody tr", has_text="Legacy Item")
    assert legacy_row.count() == 1
    assert legacy_row.locator(".th-item-plain").text_content() == "Legacy Item"
    assert legacy_row.locator("a[href*='market-item.html?case=']").count() == 0
    assert legacy_row.locator("button.th-skin-btn").count() == 0

    # 21. leaderboard stale catch ignored (no conditional skip!)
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
    page.wait_for_function("() => typeof window.__lbReject === 'function'")
    page.locator("button:has-text('По Elo')").click()
    page.evaluate("() => window.__lbReject()")
    page.wait_for_timeout(120)
    assert "stale_lb_err" not in page.locator("body").inner_text()

    # 25. items.js: REAL press('Enter'), press('Space'), click() on card AND nested button!
    page.evaluate("""async () => {
        const { itemCard, invItemCard } = await import('/js/items.js');
        window.__kb = { parent: 0, child: 0, caseParent: 0 };
        const btn = document.createElement('button');
        btn.id = 'nested-action-btn';
        btn.type = 'button';
        btn.textContent = 'Action';
        btn.addEventListener('click', () => window.__kb.child++);
        const card = itemCard({ name: 'Skin', rarity: 'common', value: 10, kind: 'piece', images: {} }, {
            onClick: () => window.__kb.parent++,
            extra: btn,
        });
        card.id = 'test-skin-card';
        const nameEl = card.querySelector('.item-name');
        if (nameEl) nameEl.id = 'test-skin-name';
        const caseCard = invItemCard({ kind: 'case', case: { id: 1, name: 'C' } }, {
            onClick: () => window.__kb.caseParent++,
        });
        caseCard.id = 'test-case-card';
        const plainCard = itemCard({ name: 'Plain', rarity: 'common', value: 10, kind: 'piece', images: {} });
        plainCard.id = 'test-plain-card';
        document.body.prepend(plainCard, caseCard, card);
    }""")
    # Nested button: real Enter, Space, Click must call ONLY child (never parent!)
    page.locator("#nested-action-btn").press("Enter")
    page.locator("#nested-action-btn").press("Space")
    page.locator("#nested-action-btn").click()
    kb = page.evaluate("() => window.__kb")
    assert kb["child"] == 3 and kb["parent"] == 0, f"nested button leaked to card: {kb}"

    # Card itself: real click on name, real Enter, real Space -> 3 parent calls!
    page.locator("#test-skin-name").click()
    page.locator("#test-skin-card").focus()
    page.locator("#test-skin-card").press("Enter")
    page.locator("#test-skin-card").press("Space")
    # Repeat ignored
    page.evaluate("() => document.querySelector('#test-skin-card').dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', repeat: true, bubbles: true }))")
    kb = page.evaluate("() => window.__kb")
    assert kb["parent"] == 3 and kb["child"] == 3, kb

    # Case card Space
    page.locator("#test-case-card").focus()
    page.locator("#test-case-card").press("Space")
    assert page.evaluate("() => window.__kb.caseParent") == 1
    assert page.locator("#test-plain-card").get_attribute("role") is None

    # 26. login/register next preservation + invite redirect + external rejection
    ctx_auth = browser.new_context(viewport={"width": 1280, "height": 800})
    p_auth = ctx_auth.new_page()
    def handle_auth(route):
        u = route.request.url
        if "/auth/register" in u:
            return json_resp(route, {"id": 5, "login": "newuser", "role": "user", "balance": 0, "elo": 1200})
        if "/api/v1/me" in u:
            return json_resp(route, {"error": {"code": "UNAUTHENTICATED", "message": "Требуется вход"}}, status=401)
        return json_resp(route, {"items": []})
    p_auth.route("**/api/v1/**", handle_auth)
    p_auth.goto(f"{base_url}/login.html?next=%2Finvite.html%3Fcode%3Dabc", wait_until="networkidle")
    assert p_auth.locator("a:has-text('Регистрация')").get_attribute("href") == "/register.html?next=%2Finvite.html%3Fcode%3Dabc"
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
        if "/me/gifts/unseen-count" in url: return json_resp(route, {"count": 0})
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
    page.wait_for_timeout(120)
    assert any("before_id=00000000-0000-0000-0000-000000000010" in u for u in seen_urls), seen_urls

    page.goto(f"{base_url}/admin.html#unknown_tab", wait_until="networkidle")
    page.wait_for_timeout(150)
    assert page.url.endswith("#catalog"), page.url
    page.evaluate("() => { location.hash = 'settings'; }")
    page.wait_for_timeout(150)
    assert "btn-gold" in (page.locator(".admin-tabs button", has_text="Настройки").get_attribute("class") or "")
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
            test_layout_responsive_landscape_and_narrow_tabbar(b, base_url, artifacts)
            test_notification_double_decrement_and_read_all(b, base_url)
            test_notification_stale_gets_and_accept_binding(b, base_url)
            test_notification_review_3_defects(b, base_url)
            test_friend_picker_controlled_race(b, base_url)
            test_case_transitionend_live(b, base_url)
            test_market_item_trade_history_leaderboard_items_nav(b, base_url)
            test_history_server_cursors_and_admin_hash(b, base_url)
            b.close()
        print("ALL 9 AUDIT UI GROUPS PASSED")
    finally:
        httpd.shutdown()


if __name__ == "__main__":
    main()
