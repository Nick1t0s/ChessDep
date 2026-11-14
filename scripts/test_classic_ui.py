"""Browser smoke and regression test suite for ChessDep Classic Mode UI.

Tests:
  - Real select#game-mode with accessible label 'Режим игры', options 'dep' and 'classic', default 'dep'.
  - Selecting 'classic' sends mode='classic' in POST /matchmaking/queue and POST /invites.
  - Restoration of queued classic mode from GET /matchmaking/status.
  - Delayed initial GET /matchmaking/status: controls locked until response arrives, search preserved.
  - Full friend invite lifecycle: create classic, cancel, switch to dep, create dep, cancel.
  - DELETE failure handling: control remains locked until successful retry (invite and queue).
  - Absence of dep button & counters in classic mode (player, spectator, finished view, history viewing).
  - Real history position viewing via move cell click, banner verification, and exit view.
  - Decoded PNG images on board and drag ghost with naturalWidth > 0.
  - Normal chess legal moves via click and drag.
  - Mobile responsive screenshot test (viewport 390x844).

Usage:
  python scripts/test_classic_ui.py --root . --artifacts /tmp/chessdep-ui-artifacts --executable-path ...
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

from playwright.sync_api import Error as PlaywrightError, Page, sync_playwright

sys.path.insert(0, os.path.dirname(__file__))
from test_game_ui import (
    FAKE_WS_SCRIPT,
    INITIAL_BOARD,
    MOCK_ASSET,
    WHITE_LEGAL_MOVES,
    TestContext,
    find_chromium_executable,
    make_game_state,
    start_server,
)


class ClassicUITestContext:
    def __init__(self, page: Page, artifacts_dir: str, root_dir: str, game_id: str):
        self.page = page
        self.artifacts_dir = artifacts_dir
        self.root_dir = root_dir
        self.game_id = game_id
        self.errors: List[str] = []

        self.post_queue_payloads: List[Dict[str, Any]] = []
        self.post_invite_payloads: List[Dict[str, Any]] = []
        self.post_moves: List[Dict[str, Any]] = []
        self.delete_queue_called = False
        self.delete_invite_calls: List[str] = []

        self.fail_delete_invite = False
        self.fail_delete_queue = False

        self.queue_status: Dict[str, Any] = {
            "status": "idle",
            "time_control": None,
            "game_id": None,
            "mode": None,
        }
        self.active_game_id: Optional[str] = None

        state = make_game_state(game_id=game_id)
        state["mode"] = "classic"
        state["deps"]["limit"] = 0
        state["deps"]["white_used"] = 0
        state["deps"]["black_used"] = 0
        state["deps"]["used_this_turn"] = False
        self.current_state: Dict[str, Any] = state

        self.dep_options: Dict[str, Any] = {
            "available": False,
            "unavailable_reason": "DEP_DISABLED",
            "deps_left": 0,
            "pieces": [],
        }

        self.events: List[Dict[str, Any]] = [
            {
                "seq": 1,
                "ply": 1,
                "kind": "move",
                "actor": "white",
                "payload": {
                    "san": "e4",
                    "uci": "e2e4",
                    "fen": "rnbqkbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR b KQkq e3 0 1",
                },
            }
        ]

        self.page.on("pageerror", lambda err: self.errors.append(str(err)))
        self.page.add_init_script(FAKE_WS_SCRIPT)
        self._setup_routes()

    def _setup_routes(self) -> None:
        def handle_me(route: Any) -> None:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({
                    "id": 1,
                    "login": "alice",
                    "elo": 1200,
                    "balance": 5000,
                    "role": "user",
                }),
            )

        def handle_active_game(route: Any) -> None:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"game_id": self.active_game_id}),
            )

        def handle_gifts(route: Any) -> None:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"count": 0}),
            )

        def handle_config(route: Any) -> None:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({
                    "time_controls": ["3+2", "5+0", "10+0"],
                    "dep_limit": 3,
                }),
            )

        def handle_daily_reward(route: Any, request: Any) -> None:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({
                    "wins_today": 0,
                    "wins_required": 1,
                    "claimed_today": False,
                    "available": False,
                }),
            )

        def handle_friends(route: Any) -> None:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"items": []}),
            )

        def handle_matchmaking_queue(route: Any, request: Any) -> None:
            if request.method == "POST":
                data = json.loads(request.post_data or "{}")
                self.post_queue_payloads.append(data)
                self.queue_status = {
                    "status": "queued",
                    "time_control": data.get("time_control", "3+2"),
                    "mode": data.get("mode", "dep"),
                    "game_id": None,
                }
                route.fulfill(
                    status=202,
                    content_type="application/json",
                    body=json.dumps({"status": "queued"}),
                )
            elif request.method == "DELETE":
                if self.fail_delete_queue:
                    route.fulfill(
                        status=500,
                        content_type="application/json",
                        body=json.dumps({
                            "error": {"code": "QUEUE_LEAVE_FAILED", "message": "Queue leave failed"}
                        }),
                    )
                    return
                self.delete_queue_called = True
                self.queue_status = {
                    "status": "idle",
                    "time_control": None,
                    "game_id": None,
                    "mode": None,
                }
                route.fulfill(status=204)
            else:
                route.fulfill(status=200, content_type="application/json", body="{}")

        def handle_matchmaking_status(route: Any) -> None:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(self.queue_status),
            )

        def handle_invites(route: Any, request: Any) -> None:
            if request.method == "POST":
                data = json.loads(request.post_data or "{}")
                self.post_invite_payloads.append(data)
                exp = (datetime.now(timezone.utc) + timedelta(minutes=10)).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                )
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({
                        "code": "classic10c",
                        "time_control": data.get("time_control", "3+2"),
                        "mode": data.get("mode", "dep"),
                        "expires_at": exp,
                    }),
                )
            elif request.method == "DELETE":
                if self.fail_delete_invite:
                    route.fulfill(
                        status=500,
                        content_type="application/json",
                        body=json.dumps({
                            "error": {"code": "INVITE_CANCEL_FAILED", "message": "Cancel failed"}
                        }),
                    )
                    return
                self.delete_invite_calls.append(urlparse(request.url).path)
                route.fulfill(status=204)
            else:
                route.fulfill(status=200, content_type="application/json", body="{}")

        def handle_game(route: Any, request: Any) -> None:
            path = urlparse(request.url).path
            method = request.method
            if path.endswith("/dep-options") and method == "GET":
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(self.dep_options),
                )
            elif path.endswith("/events") and method == "GET":
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({"events": self.events}),
                )
            elif path.endswith("/chat") and method == "GET":
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({"items": []}),
                )
            elif path.endswith("/move") and method == "POST":
                data = json.loads(request.post_data or "{}")
                self.post_moves.append(data)
                uci = data.get("uci", "")
                self.current_state["version"] += 1
                self.current_state["ply"] += 1
                self.current_state["turn"] = (
                    "black" if self.current_state["turn"] == "white" else "white"
                )
                self.current_state["last_action"] = {"kind": "move", "uci": uci}
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(self.current_state),
                )
            elif method == "GET":
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(self.current_state),
                )
            else:
                route.fulfill(status=200, content_type="application/json", body="{}")

        def handle_skins(route: Any) -> None:
            seed_dir = os.path.join(self.root_dir, "backend", "app", "seed_images")
            path = os.path.join(seed_dir, "base-wp.png")
            if os.path.exists(path):
                with open(path, "rb") as f:
                    route.fulfill(status=200, content_type="image/png", body=f.read())
            else:
                route.fulfill(status=404)

        self.page.route("**/api/v1/me", handle_me)
        self.page.route("**/api/v1/me/active-game", handle_active_game)
        self.page.route("**/api/v1/me/gifts/unseen-count", handle_gifts)
        self.page.route("**/api/v1/me/daily-reward", handle_daily_reward)
        self.page.route("**/api/v1/config", handle_config)
        self.page.route("**/api/v1/friends*", handle_friends)
        self.page.route("**/api/v1/matchmaking/queue*", handle_matchmaking_queue)
        self.page.route("**/api/v1/matchmaking/status*", handle_matchmaking_status)
        self.page.route("**/api/v1/invites*", handle_invites)
        self.page.route("**/api/v1/invites/**", handle_invites)
        self.page.route("**/api/v1/games/**", handle_game)
        self.page.route("**/api/v1/skins/**", handle_skins)

    def assert_no_errors(self) -> None:
        assert not self.errors, f"Page errors encountered: {self.errors}"

    def wait_board(self) -> None:
        self.page.wait_for_selector(".sq:nth-child(64)", timeout=5000)
        assert len(self.page.query_selector_all(".sq")) == 64, "Board did not render 64 squares"
        self.assert_no_errors()

    def drag(self, from_sq: str, to_sq: str) -> None:
        src = self.page.locator(f'.sq[data-square="{from_sq}"]')
        dst = self.page.locator(f'.sq[data-square="{to_sq}"]')
        sb = src.bounding_box()
        db = dst.bounding_box()
        assert sb and db, f"Bounding box missing for {from_sq} -> {to_sq}"
        self.page.mouse.move(sb["x"] + sb["width"] / 2, sb["y"] + sb["height"] / 2)
        self.page.mouse.down()
        self.page.mouse.move(db["x"] + db["width"] / 2, db["y"] + db["height"] / 2, steps=8)
        self.page.mouse.up()


def run_tests(
    root_dir: str, artifacts_dir: str, headless: bool, chromium_path: Optional[str]
) -> bool:
    frontend_dir = os.path.join(root_dir, "frontend")
    assert os.path.isdir(frontend_dir), f"Frontend dir not found: {frontend_dir}"
    os.makedirs(artifacts_dir, exist_ok=True)

    server, port = start_server(frontend_dir)
    base_url = f"http://127.0.0.1:{port}"
    game_id = "22222222-2222-2222-2222-222222222222"
    game_url = f"{base_url}/game.html?id={game_id}"
    lobby_url = f"{base_url}/index.html"

    exec_path = find_chromium_executable(chromium_path)
    print(f"[INFO] Serving frontend on {base_url}")
    print(f"[INFO] Using Chromium executable: {exec_path or 'default'}")

    passed: List[str] = []
    failed: List[str] = []

    def check(name: str, fn: Any) -> None:
        try:
            fn()
            passed.append(name)
            print(f"  [PASS] {name}")
        except Exception as e:
            failed.append(name)
            print(f"  [FAIL] {name}: {e}")

    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=exec_path, headless=headless)

        # 1. Lobby select#game-mode contract
        def t_lobby_mode_select_contract() -> None:
            ctx = browser.new_context(viewport={"width": 1280, "height": 800})
            page = ctx.new_page()
            tc = ClassicUITestContext(page, artifacts_dir, root_dir, game_id)
            page.goto(lobby_url)
            page.wait_for_selector("#game-mode", timeout=5000)

            select_el = page.locator("#game-mode")
            assert select_el.is_visible()

            label_text = page.evaluate("""() => {
                const sel = document.getElementById('game-mode');
                if (!sel) return '';
                const aria = sel.getAttribute('aria-label') || '';
                const lbl = document.querySelector(`label[for="${sel.id}"]`);
                const parentLbl = sel.closest('label');
                return (aria + ' ' + (lbl ? lbl.textContent : '') + ' ' + (parentLbl ? parentLbl.textContent : '')).trim();
            }""")
            assert "Режим игры" in label_text, f"Accessible label missing: got '{label_text}'"
            assert select_el.input_value() == "dep"

            options = page.evaluate("""() => {
                const sel = document.getElementById('game-mode');
                return Array.from(sel.options).map(o => ({ value: o.value, text: o.text.trim() }));
            }""")
            vals = {o["value"] for o in options}
            assert "dep" in vals and "classic" in vals

            tc.assert_no_errors()
            ctx.close()
        check("Lobby select#game-mode label, options, and default 'dep'", t_lobby_mode_select_contract)

        # 2. Delayed initial status holds controls locked until response arrives
        def t_delayed_initial_status_lock() -> None:
            ctx = browser.new_context(viewport={"width": 1280, "height": 800})
            page = ctx.new_page()
            tc = ClassicUITestContext(page, artifacts_dir, root_dir, game_id)

            held_routes: List[Any] = []
            page.route("**/api/v1/matchmaking/status*", lambda route: held_routes.append(route))

            page.goto(lobby_url)
            page.wait_for_selector("#game-mode", timeout=5000)
            page.wait_for_selector(".online-tc-grid button", state="attached", timeout=5000)

            # While status is held, select and both button grids must be disabled
            assert page.is_disabled("#game-mode"), "select#game-mode must be locked while status is pending"
            for btn in page.locator(".online-tc-grid button").all():
                assert btn.is_disabled(), "Online button must be disabled while status is pending"
            for btn in page.locator(".friend-tc-grid button").all():
                assert btn.is_disabled(), "Friend button must be disabled while status is pending"

            # Fulfill with queued classic status
            assert len(held_routes) > 0, "Initial status request was not intercepted"
            held_route = held_routes.pop(0)
            held_route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({
                    "status": "queued",
                    "time_control": "3+2",
                    "mode": "classic",
                    "game_id": None,
                }),
            )

            # After arrival: search is shown, classic selected, lock preserved
            page.wait_for_selector(".search-box:not([hidden])", timeout=5000)
            assert page.input_value("#game-mode") == "classic"
            assert page.is_disabled("#game-mode")

            tc.assert_no_errors()
            ctx.close()
        check("Delayed matchmaking/status holds controls and preserves classic lock", t_delayed_initial_status_lock)

        # 3. Friend invite lifecycle regression and cancel error handling
        def t_friend_invite_lifecycle_regression_and_delete_errors() -> None:
            ctx = browser.new_context(viewport={"width": 1280, "height": 800})
            page = ctx.new_page()
            tc = ClassicUITestContext(page, artifacts_dir, root_dir, game_id)
            page.goto(lobby_url)
            page.wait_for_selector("#game-mode", timeout=5000)

            # 3a. Create classic invite
            page.select_option("#game-mode", "classic")
            page.locator(".friend-tc-grid .friend-tc-btn:has-text('3+2')").click()
            page.wait_for_selector(".invite-link", timeout=5000)
            assert page.is_disabled("#game-mode")
            assert len(tc.post_invite_payloads) == 1
            assert tc.post_invite_payloads[0].get("mode") == "classic"

            # Cancel classic invite -> mode unlocked
            page.locator(".friend-box button:has-text('Отменить')").click()
            page.wait_for_selector(".friend-tc-grid:not([hidden])", timeout=5000)
            assert len(tc.delete_invite_calls) == 1
            assert not page.is_disabled("#game-mode")

            # 3b. Switch to dep and create invite, then cancel
            page.select_option("#game-mode", "dep")
            assert page.input_value("#game-mode") == "dep"
            page.locator(".friend-tc-grid .friend-tc-btn:has-text('3+2')").click()
            page.wait_for_selector(".invite-link", timeout=5000)
            assert page.is_disabled("#game-mode")
            assert len(tc.post_invite_payloads) == 2
            assert tc.post_invite_payloads[1].get("mode") == "dep"

            page.locator(".friend-box button:has-text('Отменить')").click()
            page.wait_for_selector(".friend-tc-grid:not([hidden])", timeout=5000)
            assert len(tc.delete_invite_calls) == 2
            assert not page.is_disabled("#game-mode")

            # 3c. Error on DELETE invite keeps control locked until retry succeeds
            page.select_option("#game-mode", "classic")
            page.locator(".friend-tc-grid .friend-tc-btn:has-text('3+2')").click()
            page.wait_for_selector(".invite-link", timeout=5000)
            assert page.is_disabled("#game-mode")

            tc.fail_delete_invite = True
            page.locator(".friend-box button:has-text('Отменить')").click()
            page.wait_for_timeout(200)
            assert page.is_disabled("#game-mode"), "Control must remain locked after DELETE invite failure"

            tc.fail_delete_invite = False
            cancel_btn = page.locator(".friend-box button:has-text('Отменить')")
            cancel_btn.click()
            page.wait_for_selector(".friend-tc-grid:not([hidden])", timeout=5000)
            assert not page.is_disabled("#game-mode")

            # 3d. Error on DELETE queue keeps control locked until retry succeeds
            page.locator(".online-tc-grid .btn-tc:has-text('3+2')").click()
            page.wait_for_selector(".search-box:not([hidden])", timeout=5000)
            assert page.is_disabled("#game-mode")
            assert tc.post_queue_payloads[-1] == {"time_control": "3+2", "mode": "classic"}

            tc.fail_delete_queue = True
            page.locator(".search-box button:has-text('Отмена')").click()
            page.wait_for_timeout(200)
            assert page.is_disabled("#game-mode"), "Control must remain locked after DELETE queue failure"

            tc.fail_delete_queue = False
            cancel_q_btn = page.locator(".search-box button:has-text('Отмена')")
            cancel_q_btn.click()
            page.wait_for_selector(".online-tc-grid:not([hidden])", timeout=5000)
            assert not page.is_disabled("#game-mode")

            tc.assert_no_errors()
            ctx.close()
        check("Friend invite lifecycle regression and cancel error handling", t_friend_invite_lifecycle_regression_and_delete_errors)

        # 4. Classic game player view: hidden dep controls, mode title, and real PNGs
        def t_classic_game_player_view() -> None:
            ctx = browser.new_context(viewport={"width": 1280, "height": 800})
            page = ctx.new_page()
            tc = ClassicUITestContext(page, artifacts_dir, root_dir, game_id)
            tc.current_state["mode"] = "classic"
            tc.current_state["you"] = "white"

            page.goto(game_url)
            tc.wait_board()

            body_text = page.inner_text("body")
            assert "Обычные шахматы" in body_text or "Классический" in body_text

            dep_btn = page.locator('button:has-text("Деп")')
            assert dep_btn.count() == 0 or not dep_btn.first.is_visible()

            dep_caps = page.locator(".btn-cap")
            assert dep_caps.count() == 0 or not dep_caps.first.is_visible()

            board_img = page.locator('.sq[data-square="e2"] img.piece-img')
            board_img.wait_for(state="visible", timeout=5000)
            nw = page.evaluate("(el) => el.naturalWidth", board_img.element_handle())
            assert nw > 0, f"Expected positive naturalWidth on piece image, got {nw}"

            tc.assert_no_errors()
            ctx.close()
        check("Classic game player view: hidden dep button & real PNG naturalWidth > 0", t_classic_game_player_view)

        # 5. Classic game history viewing via move row click
        def t_classic_game_history_view() -> None:
            ctx = browser.new_context(viewport={"width": 1280, "height": 800})
            page = ctx.new_page()
            tc = ClassicUITestContext(page, artifacts_dir, root_dir, game_id)
            tc.current_state["mode"] = "classic"
            tc.current_state["you"] = "white"

            page.goto(game_url)
            tc.wait_board()

            # Click move row in moves list
            mv_cell = page.locator('.mv-cell[data-seq="1"]')
            mv_cell.wait_for(state="visible", timeout=5000)
            mv_cell.click()

            # Position view banner appears
            view_banner = page.locator(".view-banner:not([hidden])")
            view_banner.wait_for(state="visible", timeout=5000)

            # Dep controls must remain hidden during history viewing
            dep_btn = page.locator('button:has-text("Деп")')
            assert dep_btn.count() == 0 or not dep_btn.first.is_visible()

            # Exit view back to live position
            exit_btn = page.locator('.view-banner button:has-text("К текущей позиции")')
            exit_btn.click()
            page.locator(".view-banner").wait_for(state="hidden", timeout=5000)
            assert dep_btn.count() == 0 or not dep_btn.first.is_visible()

            tc.assert_no_errors()
            ctx.close()
        check("Classic game real history move row view and banner exit", t_classic_game_history_view)

        # 6. Classic game spectator and finished position views
        def t_classic_game_spectator_and_finished_view() -> None:
            ctx = browser.new_context(viewport={"width": 1280, "height": 800})
            page = ctx.new_page()
            tc = ClassicUITestContext(page, artifacts_dir, root_dir, game_id)
            tc.current_state["mode"] = "classic"
            tc.current_state["you"] = "spectator"

            page.goto(f"{game_url}&spec=1")
            tc.wait_board()
            dep_btn = page.locator('button:has-text("Деп")')
            assert dep_btn.count() == 0 or not dep_btn.first.is_visible()

            tc.current_state["status"] = "finished"
            tc.current_state["result"] = "white"
            tc.current_state["end_reason"] = "checkmate"
            page.goto(game_url)
            tc.wait_board()
            assert dep_btn.count() == 0 or not dep_btn.first.is_visible()

            tc.assert_no_errors()
            ctx.close()
        check("Classic game spectator and finished view: dep controls hidden", t_classic_game_spectator_and_finished_view)

        # 7. Legal moves: Click and Drag moves
        def t_classic_moves_click_and_drag() -> None:
            ctx = browser.new_context(viewport={"width": 1280, "height": 800})
            page = ctx.new_page()
            tc = ClassicUITestContext(page, artifacts_dir, root_dir, game_id)
            tc.current_state["mode"] = "classic"
            tc.current_state["you"] = "white"
            page.goto(game_url)
            tc.wait_board()

            # Click move e2->e4
            tc.post_moves.clear()
            page.locator('.sq[data-square="e2"]').click()
            page.locator('.sq[data-square="e4"]').click()
            page.wait_for_timeout(150)
            assert len(tc.post_moves) == 1
            assert tc.post_moves[0].get("uci") == "e2e4"

            # Drag move e2->e4
            tc.post_moves.clear()
            tc.current_state = make_game_state(game_id=game_id, version=1)
            tc.current_state["mode"] = "classic"
            page.goto(game_url)
            tc.wait_board()

            src = page.locator('.sq[data-square="e2"]')
            dst = page.locator('.sq[data-square="e4"]')
            sb = src.bounding_box()
            db = dst.bounding_box()
            assert sb and db
            page.mouse.move(sb["x"] + sb["width"] / 2, sb["y"] + sb["height"] / 2)
            page.mouse.down()
            page.mouse.move((sb["x"] + db["x"]) / 2, (sb["y"] + db["y"]) / 2, steps=4)

            ghost = page.locator(".drag-ghost")
            ghost.wait_for(state="visible", timeout=5000)
            ghost_img = ghost.locator("img")
            ghost_img.wait_for(state="visible", timeout=5000)
            gnw = page.evaluate("(el) => el.naturalWidth", ghost_img.element_handle())
            assert gnw > 0

            page.mouse.move(db["x"] + db["width"] / 2, db["y"] + db["height"] / 2, steps=4)
            page.mouse.up()
            page.wait_for_timeout(150)
            assert len(tc.post_moves) == 1
            assert tc.post_moves[0].get("uci") == "e2e4"

            tc.assert_no_errors()
            ctx.close()
        check("Classic game click and drag moves", t_classic_moves_click_and_drag)

        # 8. Mobile responsive viewport screenshot
        def t_classic_mobile_screenshot() -> None:
            m_ctx = browser.new_context(
                viewport={"width": 390, "height": 844},
                is_mobile=True,
                has_touch=True,
            )
            m_page = m_ctx.new_page()
            m_tc = ClassicUITestContext(m_page, artifacts_dir, root_dir, game_id)
            m_tc.current_state["mode"] = "classic"
            m_tc.current_state["you"] = "white"

            m_page.goto(game_url)
            m_tc.wait_board()

            dep_btn = m_page.locator('button:has-text("Деп")')
            assert dep_btn.count() == 0 or not dep_btn.first.is_visible()

            shot_path = os.path.join(artifacts_dir, "classic_mobile.png")
            m_page.screenshot(path=shot_path, full_page=True)
            assert os.path.exists(shot_path)
            assert os.path.getsize(shot_path) > 0

            m_tc.assert_no_errors()
            m_ctx.close()
        check("Mobile 390px viewport screenshot and clean classic layout", t_classic_mobile_screenshot)

        browser.close()

    server.shutdown()
    server.server_close()

    print("\n================ CLASSIC UI TEST SUMMARY ================")
    print(f"Total passed: {len(passed)}")
    print(f"Total failed: {len(failed)}")
    if failed:
        print("Failed tests:")
        for f in failed:
            print(f"  - {f}")
    print("=========================================================\n")
    return len(failed) == 0


def main() -> None:
    parser = argparse.ArgumentParser(description="ChessDep Classic Mode UI Smoke & Regression Suite")
    parser.add_argument("--root", default=".", help="Root path to ChessDep repository")
    parser.add_argument(
        "--artifacts",
        default="/tmp/chessdep-ui-artifacts",
        help="Directory to store artifacts/screenshots",
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        default=True,
        help="Run browser headless (default: True)",
    )
    parser.add_argument(
        "--no-headless",
        dest="headless",
        action="store_false",
        help="Run browser headed",
    )
    parser.add_argument(
        "--executable-path",
        default=None,
        help="Explicit path to Chromium browser executable",
    )
    args = parser.parse_args()

    success = run_tests(
        root_dir=os.path.abspath(args.root),
        artifacts_dir=os.path.abspath(args.artifacts),
        headless=args.headless,
        chromium_path=args.executable_path,
    )
    sys.exit(0 if success else 1)


if __name__ == "__main__":
    main()
