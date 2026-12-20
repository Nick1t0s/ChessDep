"""Playwright regression test suite for TODO.md frontend fixes."""

from __future__ import annotations

import argparse
import copy
import glob
import json
import os
import sys
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

from playwright.sync_api import Page, sync_playwright

GAME_ID = "11111111-1111-4111-8111-111111111111"
SECOND_GAME_ID = "22222222-2222-4222-8222-222222222222"

INITIAL_BOARD: List[Dict[str, str]] = []
_PIECES_R1 = ["R", "N", "B", "Q", "K", "B", "N", "R"]
_FILES = ["a", "b", "c", "d", "e", "f", "g", "h"]
for _i, _f in enumerate(_FILES):
    INITIAL_BOARD.append({"square": f"{_f}1", "piece": _PIECES_R1[_i], "color": "white"})
    INITIAL_BOARD.append({"square": f"{_f}2", "piece": "P", "color": "white"})
    INITIAL_BOARD.append({"square": f"{_f}7", "piece": "P", "color": "black"})
    INITIAL_BOARD.append({"square": f"{_f}8", "piece": _PIECES_R1[_i], "color": "black"})


def _make_state(**overrides: Any) -> Dict[str, Any]:
    s: Dict[str, Any] = {
        "id": GAME_ID,
        "version": 1,
        "status": "active",
        "mode": "dep",
        "time_control": "3+2",
        "you": "white",
        "turn": "white",
        "ply": 0,
        "board": copy.deepcopy(INITIAL_BOARD),
        "legal_moves": ["e2e4", "d2d4"],
        "check_square": None,
        "last_action": None,
        "clocks": {
            "white_ms": 180000,
            "black_ms": 180000,
            "running": "white",
            "server_time_ms": 1000000,
            "paused_until_ms": None,
        },
        "deps": {
            "limit": 2,
            "white_used": 0,
            "black_used": 0,
            "used_this_turn": False,
        },
        "draw_offer_by": None,
        "result": None,
        "end_reason": None,
        "players": {
            "white": {"login": "alice", "elo": 1200, "loadout": {}},
            "black": {"login": "bob", "elo": 1200, "loadout": {}},
        },
    }
    s.update(overrides)
    return s


def _json_response(route, data: Any, status: int = 200) -> None:
    route.fulfill(
        status=status,
        content_type="application/json",
        body=json.dumps(data),
    )


def _find_chromium(explicit: Optional[str]) -> Optional[str]:
    if explicit:
        return explicit
    env = os.environ.get("CHROMIUM_PATH")
    if env:
        return env
    candidates = sorted(
        glob.glob(os.path.expanduser("~/.cache/ms-playwright/chromium-*/chrome-linux*/chrome"))
    )
    return candidates[-1] if candidates else None


class _QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        pass


def _start_server(frontend_dir: str):
    handler = partial(_QuietHandler, directory=frontend_dir)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


WS_STUB_JS = """
(() => {
  window.__wsInstances = [];
  class MockWS {
    static OPEN = 1;
    constructor(url) {
      this.url = url;
      this.readyState = 1;
      this.onopen = null;
      this.onmessage = null;
      this.onclose = null;
      this.onerror = null;
      window.__wsInstances.push(this);
      setTimeout(() => { if (this.onopen) this.onopen(); }, 10);
    }
    send() {}
    close() { this.readyState = 3; }
    emit(msg) {
      if (this.onmessage) this.onmessage({ data: JSON.stringify(msg) });
    }
  }
  window.WebSocket = MockWS;
})();
"""


def _default_api_handler(route, request, base_extra=None):
    path = urlparse(request.url).path
    method = request.method
    if path == "/api/v1/me":
        return _json_response(route, {"id": 1, "login": "alice", "role": "user", "balance": 1000, "elo": 1200})
    if path == "/api/v1/me/gifts/unseen-count":
        return _json_response(route, {"count": 0})
    if path == "/api/v1/me/presence":
        return _json_response(route, {"presence_mode": "online"})
    if path == "/api/v1/notifications":
        return _json_response(route, {"items": [], "unread_count": 0, "next_cursor": None})
    if path == "/api/v1/notifications/unread-count":
        return _json_response(route, {"count": 0})
    if path == "/api/v1/config":
        return _json_response(route, {"time_controls": ["3+2", "5+0"]})
    if path == "/api/v1/me/daily-reward":
        return _json_response(route, {"wins_today": 0, "wins_required": 3, "claimed_today": False, "available": False})
    if path == "/api/v1/me/active-game":
        return _json_response(route, {"game_id": None})
    if path == "/api/v1/matchmaking/status":
        return _json_response(route, {"status": "idle", "time_control": None, "game_id": None, "mode": None})
    if path == f"/api/v1/games/{GAME_ID}/events":
        return _json_response(route, {"events": []})
    if path == f"/api/v1/games/{GAME_ID}/chat":
        return _json_response(route, {"messages": []})
    if base_extra:
        return base_extra(route, request, path, method)
    return _json_response(route, {"error": {"code": "NOT_FOUND", "message": path}}, status=404)


def test_clock_sync_same_version(browser, base_url: str) -> None:
    ctx = browser.new_context(viewport={"width": 1280, "height": 800})
    page = ctx.new_page()
    page.add_init_script(WS_STUB_JS)
    state = _make_state(version=1)

    def handler(route, request):
        if urlparse(request.url).path == f"/api/v1/games/{GAME_ID}":
            return _json_response(route, state)
        return _default_api_handler(route, request)

    page.route("**/api/v1/**", handler)
    page.goto(f"{base_url}/game.html?id={GAME_ID}")
    page.wait_for_selector(".player-panel .p-clock")
    page.wait_for_timeout(150)

    # Initial clock ~3:00
    clocks_before = page.locator(".player-panel .p-clock").all_inner_texts()
    assert any(c.startswith("3:") or c.startswith("2:5") for c in clocks_before), clocks_before

    # Send WS state with SAME version=1 but updated clocks (white_ms=120000, server_time_ms=+60000)
    updated = copy.deepcopy(state)
    updated["clocks"]["white_ms"] = 120000
    updated["clocks"]["server_time_ms"] = 1060000
    page.evaluate("(s) => window.__wsInstances[0].emit({ type: 'state', data: s })", updated)
    page.wait_for_timeout(200)

    clocks_after = page.locator(".player-panel .p-clock").all_inner_texts()
    assert any(c.startswith("2:0") or c.startswith("1:59") for c in clocks_after), clocks_after
    ctx.close()


def test_cancel_search_redirects_if_matched(browser, base_url: str) -> None:
    ctx = browser.new_context(viewport={"width": 1280, "height": 800})
    page = ctx.new_page()
    deleted = False

    def handler(route, request):
        nonlocal deleted
        path = urlparse(request.url).path
        if path == "/api/v1/matchmaking/queue" and request.method == "POST":
            return _json_response(route, {"status": "queued"})
        if path == "/api/v1/matchmaking/queue" and request.method == "DELETE":
            deleted = True
            return route.fulfill(status=204, body="")
        if path == "/api/v1/matchmaking/status":
            return _json_response(route, {"status": "queued", "time_control": "3+2", "game_id": None, "mode": "dep"})
        if path == "/api/v1/me/active-game":
            return _json_response(route, {"game_id": GAME_ID if deleted else None})
        if path == f"/api/v1/games/{GAME_ID}":
            return _json_response(route, _make_state())
        return _default_api_handler(route, request)

    page.route("**/api/v1/**", handler)
    page.goto(f"{base_url}/index.html")
    page.get_by_role("button", name="Отмена").click()
    page.wait_for_url(f"**/game.html?id={GAME_ID}", timeout=5000)
    ctx.close()


def test_matched_poll_does_not_send_delete_queue(browser, base_url: str) -> None:
    ctx = browser.new_context(viewport={"width": 1280, "height": 800})
    page = ctx.new_page()
    delete_calls: List[str] = []
    status_calls = 0

    def handler(route, request):
        nonlocal status_calls
        path = urlparse(request.url).path
        if path == "/api/v1/matchmaking/queue" and request.method == "DELETE":
            delete_calls.append(request.url)
            return route.fulfill(status=204, body="")
        if path == "/api/v1/matchmaking/queue" and request.method == "POST":
            return _json_response(route, {"status": "queued"})
        if path == "/api/v1/matchmaking/status":
            status_calls += 1
            if status_calls == 1:
                return _json_response(route, {"status": "queued", "time_control": "3+2", "game_id": None, "mode": "dep"})
            return _json_response(route, {"status": "matched", "time_control": "3+2", "game_id": GAME_ID, "mode": "dep"})
        if path == f"/api/v1/games/{GAME_ID}":
            return _json_response(route, _make_state())
        return _default_api_handler(route, request)

    page.route("**/api/v1/**", handler)
    page.goto(f"{base_url}/index.html")
    page.wait_for_url(f"**/game.html?id={GAME_ID}", timeout=5000)
    assert delete_calls == [], f"Unexpected DELETE /matchmaking/queue calls: {delete_calls}"
    ctx.close()


def test_layout_no_overflow_1024_and_900(browser, base_url: str) -> None:
    for vw, vh in [(1024, 900), (900, 900)]:
        ctx = browser.new_context(viewport={"width": vw, "height": vh})
        page = ctx.new_page()
        page.add_init_script(WS_STUB_JS)

        def game_handler(route, request):
            if urlparse(request.url).path == f"/api/v1/games/{GAME_ID}":
                return _json_response(route, _make_state())
            return _default_api_handler(route, request)

        page.route("**/api/v1/**", game_handler)
        page.goto(f"{base_url}/game.html?id={GAME_ID}")
        page.wait_for_selector(".board-box")
        metrics = page.evaluate("""() => {
          const b = document.querySelector('.board-box').getBoundingClientRect();
          const s = document.querySelector('.side-col').getBoundingClientRect();
          const p = document.querySelector('.player-panel').getBoundingClientRect();
          return {
            boardRight: b.right,
            panelRight: p.right,
            sideLeft: s.left,
            scrollWidth: document.documentElement.scrollWidth,
            innerWidth: window.innerWidth,
          };
        }""")
        assert metrics["boardRight"] <= metrics["sideLeft"] + 1, (vw, metrics)
        assert metrics["panelRight"] <= metrics["sideLeft"] + 1, (vw, metrics)
        assert metrics["scrollWidth"] <= metrics["innerWidth"] + 1, (vw, metrics)
        ctx.close()

        # replay.html
        ctx2 = browser.new_context(viewport={"width": vw, "height": vh})
        page2 = ctx2.new_page()

        def replay_handler(route, request):
            path = urlparse(request.url).path
            if path == f"/api/v1/games/{GAME_ID}":
                return _json_response(route, _make_state(status="finished", result="white", end_reason="resign"))
            if path == f"/api/v1/games/{GAME_ID}/events":
                return _json_response(route, {"events": []})
            return _default_api_handler(route, request)

        page2.route("**/api/v1/**", replay_handler)
        page2.goto(f"{base_url}/replay.html?id={GAME_ID}")
        page2.wait_for_selector(".rp-layout")
        rm = page2.evaluate("""() => {
          const cols = document.querySelector('.rp-layout').children;
          const left = cols[0].getBoundingClientRect();
          const right = cols[1].getBoundingClientRect();
          const b = document.querySelector('.board-box').getBoundingClientRect();
          return {
            boardRight: b.right,
            rightLeft: right.left,
            leftRight: left.right,
            scrollWidth: document.documentElement.scrollWidth,
            innerWidth: window.innerWidth,
          };
        }""")
        if vw > 900:
            assert rm["boardRight"] <= rm["rightLeft"] + 1, (vw, rm)
        assert rm["scrollWidth"] <= rm["innerWidth"] + 1, (vw, rm)
        ctx2.close()


def test_stale_notifications_poll_does_not_revert_badge(browser, base_url: str) -> None:
    ctx = browser.new_context(viewport={"width": 1280, "height": 800})
    page = ctx.new_page()
    notif_calls = 0
    held_first = []

    def handler(route, request):
        nonlocal notif_calls
        path = urlparse(request.url).path
        if path == "/api/v1/notifications":
            notif_calls += 1
            if notif_calls == 1:
                held_first.append(route)
                return
            return _json_response(route, {"items": [], "unread_count": 0, "next_cursor": None})
        if path == "/api/v1/me/gifts":
            return _json_response(route, {"items": [], "next_cursor": None})
        return _default_api_handler(route, request)

    page.route("**/api/v1/**", handler)
    page.goto(f"{base_url}/gifts.html")
    # Wait for first poll to be held and gifts to load (which fires notifications-updated)
    page.wait_for_timeout(400)
    assert len(held_first) == 1
    # Release stale first poll with unread_count=1
    _json_response(held_first[0], {"items": [{"id": 10, "kind": "gift", "title": "G", "body": "B", "read": False, "created_at": "2026-12-19T12:00:00Z"}], "unread_count": 1, "next_cursor": None})
    page.wait_for_timeout(500)

    badge_hidden = page.locator(".notif-badge").get_attribute("hidden")
    assert badge_hidden is not None, "Badge must stay hidden after stale response"
    assert notif_calls >= 2, f"Expected repoll, got {notif_calls} calls"
    ctx.close()


def test_promotion_modal_escape_and_double_enter(browser, base_url: str) -> None:
    ctx = browser.new_context(viewport={"width": 1280, "height": 800})
    page = ctx.new_page()
    page.add_init_script(WS_STUB_JS)
    moves_sent: List[Dict[str, Any]] = []
    promo_board = [
        {"square": "e1", "piece": "K", "color": "white"},
        {"square": "h8", "piece": "K", "color": "black"},
        {"square": "a7", "piece": "P", "color": "white"},
    ]
    state = _make_state(
        board=promo_board,
        legal_moves=["a7a8q", "a7a8r", "a7a8b", "a7a8n"],
    )

    def handler(route, request):
        path = urlparse(request.url).path
        if path == f"/api/v1/games/{GAME_ID}" and request.method == "GET":
            return _json_response(route, state)
        if path == f"/api/v1/games/{GAME_ID}/move" and request.method == "POST":
            body = json.loads(request.post_data or "{}")
            moves_sent.append(body)
            nxt = copy.deepcopy(state)
            nxt["version"] = 2
            nxt["turn"] = "black"
            return _json_response(route, nxt)
        return _default_api_handler(route, request)

    page.route("**/api/v1/**", handler)
    page.goto(f"{base_url}/game.html?id={GAME_ID}")
    page.wait_for_selector('[data-square="a7"]')

    # 1. Open promotion -> Escape -> Enter & Space -> NO move sent
    page.locator('[data-square="a7"]').click()
    page.locator('[data-square="a8"]').click()
    page.wait_for_selector(".promo-btn")
    page.keyboard.press("Escape")
    page.wait_for_timeout(100)
    page.keyboard.press("Enter")
    page.keyboard.press("Space")
    page.wait_for_timeout(200)
    assert len(moves_sent) == 0, f"Cancelled promotion sent move: {moves_sent}"

    # 2. Re-open promotion -> double Enter -> EXACTLY 1 move sent
    # Clicking a7 when already selected toggles it off, so click a7 only if not selected.
    if "sel" not in (page.locator('[data-square="a7"]').get_attribute("class") or "").split():
        page.locator('[data-square="a7"]').click()
    page.locator('[data-square="a8"]').click()
    page.wait_for_selector(".promo-btn")
    page.keyboard.press("Enter")
    page.keyboard.press("Enter")
    page.wait_for_timeout(250)
    assert len(moves_sent) == 1, f"Expected 1 move, got {moves_sent}"
    ctx.close()


def test_dep_fx_does_not_mutate_history_view(browser, base_url: str) -> None:
    ctx = browser.new_context(viewport={"width": 1280, "height": 800})
    page = ctx.new_page()
    page.add_init_script(WS_STUB_JS)
    ev_board = copy.deepcopy(INITIAL_BOARD)
    state = _make_state(ply=1)

    def handler(route, request):
        path = urlparse(request.url).path
        if path == f"/api/v1/games/{GAME_ID}":
            return _json_response(route, state)
        if path == f"/api/v1/games/{GAME_ID}/events":
            return _json_response(route, {
                "events": [{
                    "seq": 1,
                    "ply": 1,
                    "actor": "white",
                    "kind": "move",
                    "payload": {"uci": "e2e4", "san": "e4"},
                    "board": ev_board,
                    "check_square": None,
                }]
            })
        return _default_api_handler(route, request)

    page.route("**/api/v1/**", handler)
    page.goto(f"{base_url}/game.html?id={GAME_ID}")
    page.wait_for_selector('.mv-cell[data-seq="1"]')

    # Emit opponent dep event (fail) on e2
    page.evaluate("""() => {
      window.__wsInstances[0].emit({
        type: 'dep',
        data: { by: 'black', square: 'e2', from: 'P', to: 'Q', chance: 0.2, chance_text: '20%', roll_value: 0.9, success: false }
      });
    }""")
    # Immediately switch to history view
    page.locator('.mv-cell[data-seq="1"]').click()
    page.wait_for_timeout(2200)

    has_fx = page.evaluate("""() => {
      const sq = document.querySelector('[data-square="e2"]');
      return sq && (sq.querySelector('.crack, .burn-out, .newpop') !== null);
    }""")
    assert not has_fx, "dep-fx must not mutate historical position"
    ctx.close()


def test_initial_game_404_hides_board_and_chat(browser, base_url: str) -> None:
    ctx = browser.new_context(viewport={"width": 1280, "height": 800})
    page = ctx.new_page()

    def handler(route, request):
        if urlparse(request.url).path == f"/api/v1/games/{GAME_ID}":
            return _json_response(route, {"error": {"code": "GAME_NOT_FOUND", "message": "Партия не найдена"}}, status=404)
        return _default_api_handler(route, request)

    page.route("**/api/v1/**", handler)
    page.goto(f"{base_url}/game.html?id={GAME_ID}")
    page.wait_for_selector(".center-note")
    assert page.locator(".board-box").count() == 0
    assert page.locator(".chat-box").count() == 0
    ctx.close()


def test_single_read_updates_popover_and_gift_event_updates_badge(browser, base_url: str) -> None:
    ctx = browser.new_context(viewport={"width": 1280, "height": 800})
    page = ctx.new_page()
    items = [
        {"id": 1, "kind": "friend_accepted", "title": "T1", "body": "B1", "read": False, "created_at": "2026-12-19T12:00:00Z"},
        {"id": 2, "kind": "friend_accepted", "title": "T2", "body": "B2", "read": False, "created_at": "2026-12-19T12:01:00Z"},
    ]
    inject_gift = False
    gift_count = 0

    def handler(route, request):
        nonlocal inject_gift, gift_count
        path = urlparse(request.url).path
        if path == "/api/v1/notifications":
            cur_items = copy.deepcopy(items)
            if inject_gift:
                gift_count = 1
                cur_items.insert(0, {"id": 3, "kind": "gift", "title": "Gift", "body": "New gift", "read": False, "created_at": "2026-12-19T12:02:00Z"})
            unread = sum(1 for it in cur_items if not it["read"])
            return _json_response(route, {"items": cur_items, "unread_count": unread, "next_cursor": None})
        if path == "/api/v1/notifications/1/read" and request.method == "POST":
            items[0]["read"] = True
            return _json_response(route, {"ok": True})
        if path == "/api/v1/me/gifts/unseen-count":
            return _json_response(route, {"count": gift_count})
        return _default_api_handler(route, request)

    page.route("**/api/v1/**", handler)
    page.goto(f"{base_url}/notifications.html")
    page.wait_for_selector(".notif-card")

    # Click "Прочитать" on notification #1
    card_t1 = page.locator(".notif-card", has_text="T1")
    card_t1.get_by_role("button", name="Прочитать").click()
    page.wait_for_timeout(150)

    # Open bell popover
    page.locator(".notif-bell-btn").click()
    page.wait_for_selector(".notif-popover .notif-item")
    t1_item = page.locator(".notif-popover .notif-item", has_text="T1")
    cls = t1_item.get_attribute("class") or ""
    assert "unread" not in cls.split(), f"T1 should not have .unread in popover, got: {cls}"
    assert page.locator(".notif-badge").inner_text().strip() == "1"

    # Trigger focus refresh that brings a new gift notification
    inject_gift = True
    page.evaluate("() => window.dispatchEvent(new Event('focus'))")
    page.wait_for_timeout(300)
    gift_badge = page.locator(".topbar-right .gift-badge")
    assert gift_badge.get_attribute("hidden") is None, "Gift badge should become visible"
    assert "1" in gift_badge.inner_text()
    assert "1" in page.locator(".tabbar-menu .gift-badge").inner_text()
    ctx.close()


def test_friends_stale_poll_and_send_request_tab(browser, base_url: str) -> None:
    ctx = browser.new_context(viewport={"width": 1280, "height": 800})
    page = ctx.new_page()
    friends_data = [{"id": 2, "login": "bob", "elo": 1200, "presence": "online", "game_id": None}]
    held_poll = []
    req_count = 0

    def handler(route, request):
        nonlocal req_count
        path = urlparse(request.url).path
        if path == "/api/v1/friends" and request.method == "GET":
            req_count += 1
            if req_count == 2:
                held_poll.append(route)
                return
            return _json_response(route, {"items": copy.deepcopy(friends_data)})
        if path == "/api/v1/friends/2" and request.method == "DELETE":
            friends_data.clear()
            return route.fulfill(status=204, body="")
        if path == "/api/v1/friends/requests" and request.method == "GET":
            return _json_response(route, {"incoming": [], "outgoing": []})
        if path == "/api/v1/friends/requests" and request.method == "POST":
            return _json_response(route, {"status": "pending"}, status=201)
        if path == "/api/v1/users/search":
            return _json_response(route, {"items": [{"id": 3, "login": "carol", "elo": 1200, "relationship": "none"}]})
        return _default_api_handler(route, request)

    page.route("**/api/v1/**", handler)
    page.goto(f"{base_url}/friends.html")
    page.wait_for_selector(".social-person-name")

    # Start background poll (req #2) and hold it
    page.evaluate("() => window.dispatchEvent(new Event('focus'))")
    page.wait_for_timeout(150)
    assert len(held_poll) == 1

    # Delete bob (triggers fresh loadSocialData req #3 with empty list)
    page.get_by_role("button", name="Удалить").click()
    page.wait_for_timeout(200)
    assert page.locator(".social-person-name", has_text="bob").count() == 0

    # Release stale poll #2 containing bob
    _json_response(held_poll[0], {"items": [{"id": 2, "login": "bob", "elo": 1200, "presence": "online", "game_id": None}]})
    page.wait_for_timeout(200)
    assert page.locator(".social-person-name", has_text="bob").count() == 0, "Deleted friend must not reappear"
    ctx.close()


def test_profile_games_pagination_sends_before_id(browser, base_url: str) -> None:
    page = browser.new_page(viewport={"width": 1280, "height": 800})
    games_queries: List[str] = []

    def handler(route):
        url = route.request.url
        path = urlparse(url).path
        query = urlparse(url).query
        if path == "/api/v1/me":
            _json_response(route, {"id": 1, "login": "alice", "role": "user", "balance": 1000, "elo": 1200})
        elif path == "/api/v1/me/games":
            games_queries.append(query)
            if len(games_queries) == 1:
                _json_response(
                    route,
                    {
                        "items": [
                            {
                                "id": GAME_ID,
                                "opponent_login": "bob",
                                "color": "white",
                                "result": "white",
                                "end_reason": "resign",
                                "mode": "dep",
                                "time_control": "3+2",
                                "finished_at": "2026-10-21T13:00:00+00:00",
                                "elo_delta": 12,
                            }
                        ],
                        "next_before": "2026-10-21T13:00:00+00:00",
                    },
                )
            else:
                _json_response(
                    route,
                    {
                        "items": [
                            {
                                "id": SECOND_GAME_ID,
                                "opponent_login": "carol",
                                "color": "black",
                                "result": "draw",
                                "end_reason": "agreement",
                                "mode": "classic",
                                "time_control": "5+0",
                                "finished_at": "2026-10-21T13:00:00+00:00",
                                "elo_delta": 0,
                            }
                        ],
                        "next_before": None,
                    },
                )
        elif path == "/api/v1/me/ledger":
            _json_response(route, {"items": [], "next_cursor": None})
        elif path == "/api/v1/notifications":
            _json_response(route, {"items": [], "unread_count": 0, "next_cursor": None})
        elif path == "/api/v1/me/gifts/unseen-count":
            _json_response(route, {"count": 0})
        elif path == "/api/v1/me/presence":
            route.fulfill(status=204, body="")
        else:
            _json_response(route, {"error": {"code": "NOT_FOUND", "message": "not found"}}, status=404)

    page.route("**/api/v1/**", handler)
    page.goto(f"{base_url}/profile.html", wait_until="domcontentloaded")
    more_btn = page.locator(".card:has-text('Партии') button:has-text('Ещё')")
    more_btn.wait_for(state="visible", timeout=5000)
    more_btn.click()
    page.locator("tbody tr", has_text="carol").wait_for(state="visible", timeout=5000)
    assert len(games_queries) == 2, f"Expected 2 /me/games requests, got {games_queries}"
    assert f"before_id={GAME_ID}" in games_queries[1], f"Missing before_id in query: {games_queries[1]}"
    assert more_btn.is_hidden(), "Expected 'Ещё' button hidden when next_before is null"
    page.close()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default=".")
    parser.add_argument("--executable-path", default=None)
    args = parser.parse_args()

    frontend_dir = os.path.join(os.path.abspath(args.root), "frontend")
    srv, base_url = _start_server(frontend_dir)
    exe = _find_chromium(args.executable_path)

    tests = [
        ("clock_sync_same_version", test_clock_sync_same_version),
        ("cancel_search_redirects_if_matched", test_cancel_search_redirects_if_matched),
        ("matched_poll_does_not_send_delete_queue", test_matched_poll_does_not_send_delete_queue),
        ("layout_no_overflow_1024_and_900", test_layout_no_overflow_1024_and_900),
        ("stale_notifications_poll_does_not_revert_badge", test_stale_notifications_poll_does_not_revert_badge),
        ("promotion_modal_escape_and_double_enter", test_promotion_modal_escape_and_double_enter),
        ("dep_fx_does_not_mutate_history_view", test_dep_fx_does_not_mutate_history_view),
        ("initial_game_404_hides_board_and_chat", test_initial_game_404_hides_board_and_chat),
        ("single_read_updates_popover_and_gift_event_updates_badge", test_single_read_updates_popover_and_gift_event_updates_badge),
        ("friends_stale_poll_and_send_request_tab", test_friends_stale_poll_and_send_request_tab),
        ("profile_games_pagination_sends_before_id", test_profile_games_pagination_sends_before_id),
    ]

    failed = 0
    try:
        with sync_playwright() as p:
            launch_kwargs: Dict[str, Any] = {"headless": True}
            if exe:
                launch_kwargs["executable_path"] = exe
            browser = p.chromium.launch(**launch_kwargs)
            try:
                for name, fn in tests:
                    try:
                        fn(browser, base_url)
                        print(f"PASS {name}")
                    except Exception as exc:
                        failed += 1
                        print(f"FAIL {name}: {exc}")
            finally:
                browser.close()
    finally:
        srv.shutdown()

    print(f"Summary: {len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
