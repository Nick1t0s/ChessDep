"""Focused browser regression tests for review items R1, R2, and R4."""

import argparse
import functools
import json
import os
import threading
import time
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


def active_game_state(game_id: str):
    return {
        "id": game_id,
        "version": 1,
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
            "white_ms": 180000,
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


def common_routes(route):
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
            "id": 2, "login": "playerB", "email": "b@t.local", "role": "user",
            "balance": 500, "elo": 1200, "is_banned": False,
        }))
        return True
    if "/api/v1/users/" in url:
        route.fulfill(status=200, content_type="application/json", body=json.dumps({
            "id": 1, "login": "playerA", "relationship": "none",
            "blocked_by_me": False, "presence": "online", "game_id": None,
        }))
        return True
    if "/api/v1/notifications" in url:
        route.fulfill(status=200, content_type="application/json", body=json.dumps({
            "items": [], "next_cursor": None, "unread_count": 0,
        }))
        return True
    return False


def make_invite(code: str, offset_s: float):
    return {
        "code": code,
        "expires_at": (datetime.now(timezone.utc) + timedelta(seconds=offset_s)).isoformat(),
        "from_login": "playerA",
        "time_control": "3+2",
        "mode": "dep",
        "notification_id": 70,
    }


class R2BfcacheHandler(SimpleHTTPRequestHandler):
    state: dict = {}
    gid: str = ""
    next_gid: str = ""

    def log_message(self, format, *args):
        pass

    def _json(self, code: int, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        p = self.path.split("?")[0]
        if p == "/api/v1/me":
            return self._json(200, {"id": 2, "login": "playerB", "email": "b@t.local", "role": "user", "balance": 500, "elo": 1200, "is_banned": False})
        if p == "/api/v1/me/social-settings":
            return self._json(200, {"presence_mode": "online", "match_invites": "all", "notifications": {"friend_request": True, "friend_accepted": True, "match_invite": True, "market_sale": True, "gift": True}})
        if p == "/api/v1/me/gifts/unseen-count":
            return self._json(200, {"count": 0})
        if p == "/api/v1/me/presence":
            return self._json(200, {"presence": "online"})
        if p.startswith("/api/v1/users/"):
            return self._json(200, {"id": 1, "login": "playerA", "relationship": "none", "blocked_by_me": False, "presence": "online", "game_id": None})
        if p == "/api/v1/notifications":
            return self._json(200, {"items": [], "next_cursor": None, "unread_count": 0})
        if p == f"/api/v1/games/{self.gid}/rematch/incoming":
            self.state["incoming_gets"] += 1
            return self._json(200, {"invite": self.state["invite"]})
        if p.endswith("/events"):
            return self._json(200, {"events": []})
        if p.endswith("/chat"):
            return self._json(200, {"items": [], "next_cursor": None})
        if p == f"/api/v1/games/{self.gid}":
            return self._json(200, finished_game_state(self.gid))
        if p == f"/api/v1/games/{self.next_gid}":
            return self._json(200, active_game_state(self.next_gid))
        return super().do_GET()

    def do_POST(self):
        p = self.path.split("?")[0]
        if p == "/api/v1/invites/r2acc1/accept":
            self.state["accept_posts"] += 1
            self.state["invite"] = None
            return self._json(200, {"game_id": self.next_gid})
        if p == "/api/v1/invites/r2dec1/decline":
            self.state["decline_posts"] += 1
            self.state["invite"] = None
            self.send_response(204)
            self.end_headers()
            return
        return self._json(200, {})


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

    with sync_playwright() as p:
        launch_kwargs = {
            "ignore_default_args": ["--disable-back-forward-cache"],
            "args": ["--enable-features=BackForwardCache"],
        }
        if args.executable_path:
            launch_kwargs["executable_path"] = args.executable_path
        browser = p.chromium.launch(**launch_kwargs)

        # ================ R1 ================
        def run_r1_case(label: str, invite_obj, wait_ms: int, expected_gets: int, expect_visible: bool,
                        post_event_invite=None, expected_after_event: int | None = None):
            ctx = browser.new_context(viewport={"width": 1280, "height": 800})
            page = ctx.new_page()
            st = {"invite": invite_obj, "gets": 0}

            def handle(route):
                url = route.request.url
                if common_routes(route):
                    return
                if f"/api/v1/games/{gid}/rematch/incoming" in url:
                    st["gets"] += 1
                    return route.fulfill(status=200, content_type="application/json", body=json.dumps({"invite": st["invite"]}))
                if f"/api/v1/games/{gid}/events" in url:
                    return route.fulfill(status=200, content_type="application/json", body=json.dumps({"events": []}))
                if f"/api/v1/games/{gid}/chat" in url:
                    return route.fulfill(status=200, content_type="application/json", body=json.dumps({"items": [], "next_cursor": None}))
                if f"/api/v1/games/{gid}" in url:
                    return route.fulfill(status=200, content_type="application/json", body=json.dumps(finished_game_state(gid)))
                return route.fulfill(status=200, content_type="application/json", body="{}")

            page.route("**/api/v1/**", handle)
            page.route_web_socket("**/ws/**", lambda ws: ws.send(json.dumps({"type": "state", "data": finished_game_state(gid)})))
            page.goto(f"{base}/game.html?id={gid}")
            page.wait_for_selector(".game-end-modal", timeout=5000)
            page.wait_for_timeout(wait_ms)
            print(f"[R1 {label}] GET count={st['gets']} (expected={expected_gets})")
            assert st["gets"] == expected_gets, f"{label}: got {st['gets']} expected {expected_gets}"
            vis = page.locator(".incoming-rematch:not([hidden])").count() == 1
            assert vis == expect_visible, f"{label}: visible={vis} expected={expect_visible}"

            if post_event_invite is not None:
                st["invite"] = post_event_invite
                page.evaluate("window.dispatchEvent(new CustomEvent('chessdep:notifications-polled', { detail: { items: [], count: 0 } }))")
                page.wait_for_timeout(2000)
                print(f"[R1 {label} post-event] GET count={st['gets']} (expected={expected_after_event})")
                assert st["gets"] == expected_after_event, f"{label} post: got {st['gets']} expected {expected_after_event}"
            ctx.close()

        # 1. Client clock +10 min fast (expires_at 10 min in past) -> 1 GET, stays visible
        run_r1_case("clock_ahead_10m", make_invite("fast001", -600), 1800, 1, True)
        # 2. Client clock -10 min slow (expires_at 10 min in future) -> 1 GET, stays visible
        run_r1_case("clock_behind_10m", make_invite("slow001", 600), 1800, 1, True)
        # 3. Same invite returned after timer fires once (computed at serve time -> 0.5s later 1 extra GET, then stops!)
        run_r1_case("same_invite_after_timer", make_invite("same001", 2.5), 3500, 2, True,
                    post_event_invite=make_invite("new002", 4.5), expected_after_event=4)
        # 4 & 5. Server returns invite=null -> hidden, 1 GET only
        run_r1_case("server_null", None, 1200, 1, False)
        print("R1: PASS")

        # ================ R2 ================
        # 1. Real Chromium bfcache test (no page.route): accept rematch -> navigate -> go_back()
        r2_state = {"invite": make_invite("r2acc1", 300), "accept_posts": 0, "decline_posts": 0, "incoming_gets": 0}
        handler_cls = type("BoundR2Handler", (R2BfcacheHandler,), {"state": r2_state, "gid": gid, "next_gid": next_gid})
        r2_httpd = ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(handler_cls, directory=str(Path(args.root) / "frontend")))
        r2_port = r2_httpd.server_address[1]
        threading.Thread(target=r2_httpd.serve_forever, daemon=True).start()
        r2_base = f"http://127.0.0.1:{r2_port}"

        ctx = browser.new_context(viewport={"width": 1280, "height": 800})
        page = ctx.new_page()
        page.goto(f"{r2_base}/game.html?id={gid}")
        page.wait_for_selector(".incoming-rematch:not([hidden])", timeout=5000)
        page.evaluate("window.__pageshowEvents = []; window.addEventListener('pageshow', (e) => window.__pageshowEvents.push({ persisted: Boolean(e.persisted), url: location.href }));")
        # Double-click accept -> only 1 POST
        page.locator(".incoming-rematch-accept").dblclick()
        page.wait_for_url(f"**/game.html?id={next_gid}", timeout=5000, wait_until="commit")
        assert r2_state["accept_posts"] == 1, r2_state
        page.wait_for_timeout(400)

        gets_before_back = r2_state["incoming_gets"]
        page.go_back(wait_until="commit")
        page.wait_for_timeout(600)
        ps_events = page.evaluate("window.__pageshowEvents")
        print(f"[R2 real bfcache] pageshow events={ps_events}, incoming_gets before={gets_before_back} after={r2_state['incoming_gets']}")
        assert page.url.endswith(f"/game.html?id={gid}"), page.url
        assert ps_events and ps_events[-1]["persisted"] is True, f"expected real bfcache persisted=True, got {ps_events}"
        assert page.locator(".incoming-rematch:not([hidden])").count() == 0, "old invite stayed visible after go_back!"
        assert r2_state["incoming_gets"] > gets_before_back, "did not re-sync incoming rematch on go_back"

        # New valid invite after restore appears and is clickable!
        r2_state["invite"] = make_invite("r2dec1", 300)
        page.evaluate("window.dispatchEvent(new CustomEvent('chessdep:notifications-polled', { detail: { items: [], count: 0 } }))")
        page.wait_for_selector(".incoming-rematch:not([hidden]) .incoming-rematch-decline", timeout=5000)
        assert not page.locator(".incoming-rematch-decline").is_disabled()
        # Decline and navigate away then back
        page.locator(".incoming-rematch-decline").click()
        page.wait_for_selector(".incoming-rematch[hidden]", state="attached", timeout=5000)
        assert r2_state["decline_posts"] == 1
        page.goto(f"{r2_base}/live.html", wait_until="commit")
        page.wait_for_timeout(300)
        page.go_back(wait_until="commit")
        page.wait_for_timeout(500)
        assert page.locator(".incoming-rematch:not([hidden])").count() == 0
        ctx.close()
        r2_httpd.shutdown()

        # R2.3: Delayed GET started BEFORE decline POST must NOT restore old invite
        ctx = browser.new_context(viewport={"width": 1280, "height": 800})
        page = ctx.new_page()
        stale_st = {"inv": make_invite("r2stale", 300), "delay_second_get": True}
        def handle_r2_stale(route):
            url = route.request.url
            if common_routes(route):
                return
            if f"/api/v1/games/{gid}/rematch/incoming" in url:
                if stale_st["delay_second_get"] and stale_st.get("seen_first"):
                    stale_st["delay_second_get"] = False
                    # Hold response so it resolves AFTER decline POST completes
                    time.sleep(0.6)
                    return route.fulfill(status=200, content_type="application/json", body=json.dumps({"invite": make_invite("r2stale", 300)}))
                stale_st["seen_first"] = True
                return route.fulfill(status=200, content_type="application/json", body=json.dumps({"invite": stale_st["inv"]}))
            if "/api/v1/invites/r2stale/decline" in url:
                stale_st["inv"] = None
                return route.fulfill(status=204)
            if f"/api/v1/games/{gid}/events" in url:
                return route.fulfill(status=200, content_type="application/json", body=json.dumps({"events": []}))
            if f"/api/v1/games/{gid}/chat" in url:
                return route.fulfill(status=200, content_type="application/json", body=json.dumps({"items": [], "next_cursor": None}))
            if f"/api/v1/games/{gid}" in url:
                return route.fulfill(status=200, content_type="application/json", body=json.dumps(finished_game_state(gid)))
            return route.fulfill(status=200, content_type="application/json", body="{}")
        page.route("**/api/v1/**", handle_r2_stale)
        page.route_web_socket("**/ws/**", lambda ws: None)
        page.goto(f"{base}/game.html?id={gid}")
        page.wait_for_selector(".incoming-rematch:not([hidden])", timeout=5000)
        # Trigger delayed GET, then immediately decline
        page.evaluate("window.dispatchEvent(new CustomEvent('chessdep:notifications-polled', { detail: { items: [], count: 0 } }))")
        page.wait_for_timeout(100)
        page.locator(".incoming-rematch-decline").click()
        page.wait_for_selector(".incoming-rematch[hidden]", state="attached", timeout=5000)
        page.wait_for_timeout(800)  # allow delayed stale GET to arrive
        assert page.locator(".incoming-rematch:not([hidden])").count() == 0, "stale GET resurrected declined invite!"
        ctx.close()
        print("R2: PASS")

        # ================ R4 ================
        viewports = [(320, 568), (360, 640), (390, 844), (568, 320), (1280, 800)]
        for with_rematch in (True, False):
            ctx = browser.new_context(viewport={"width": 320, "height": 568})
            page = ctx.new_page()
            inv = make_invite("r4inv1", 300) if with_rematch else None
            def handle_r4(route):
                url = route.request.url
                if common_routes(route):
                    return
                if f"/api/v1/games/{gid}/rematch/incoming" in url:
                    return route.fulfill(status=200, content_type="application/json", body=json.dumps({"invite": inv}))
                if f"/api/v1/games/{gid}/events" in url:
                    return route.fulfill(status=200, content_type="application/json", body=json.dumps({"events": []}))
                if f"/api/v1/games/{gid}/chat" in url:
                    return route.fulfill(status=200, content_type="application/json", body=json.dumps({"items": [], "next_cursor": None}))
                if f"/api/v1/games/{gid}" in url:
                    return route.fulfill(status=200, content_type="application/json", body=json.dumps(finished_game_state(gid)))
                return route.fulfill(status=200, content_type="application/json", body="{}")
            page.route("**/api/v1/**", handle_r4)
            page.route_web_socket("**/ws/**", lambda ws: None)
            page.goto(f"{base}/game.html?id={gid}")
            page.wait_for_selector(".game-end-modal .m-btnrow button", timeout=5000)
            if with_rematch:
                page.wait_for_selector(".incoming-rematch:not([hidden])", timeout=5000)

            for vw, vh in viewports:
                page.set_viewport_size({"width": vw, "height": vh})
                page.wait_for_timeout(150)
                metrics = page.evaluate("""() => {
                    const modal = document.querySelector('.game-end-modal');
                    const mr = modal.getBoundingClientRect();
                    const btns = [...modal.querySelectorAll('button')].filter(b => b.offsetParent !== null);
                    return {
                        scrollW: document.documentElement.scrollWidth,
                        innerW: window.innerWidth,
                        modal: { left: Math.round(mr.left), right: Math.round(mr.right), top: Math.round(mr.top), bottom: Math.round(mr.bottom) },
                        buttons: btns.map(b => {
                            const r = b.getBoundingClientRect();
                            return { text: b.textContent.trim(), left: Math.round(r.left), right: Math.round(r.right), top: Math.round(r.top), bottom: Math.round(r.bottom), width: Math.round(r.width), height: Math.round(r.height) };
                        }),
                    };
                }""")
                assert metrics["scrollW"] <= metrics["innerW"] + 1, f"overflow {vw}x{vh}: {metrics}"
                for b in metrics["buttons"]:
                    assert b["left"] >= 0 and b["right"] <= vw + 1, f"btn outside viewport {vw}x{vh}: {b}"
                    assert b["left"] >= metrics["modal"]["left"] - 1 and b["right"] <= metrics["modal"]["right"] + 1, f"btn outside modal {vw}x{vh}: {b} modal={metrics['modal']}"
                    assert b["height"] >= 30, f"btn too short {vw}x{vh}: {b}"
                if vw == 320 and vh == 568:
                    tag = "with_rematch" if with_rematch else "no_rematch"
                    print(f"[R4 320x568 {tag}] modal={metrics['modal']} buttons={metrics['buttons']}")
                if with_rematch:
                    page.screenshot(path=str(artifacts / f"r4_{vw}x{vh}.png"))
                elif vw == 320:
                    page.screenshot(path=str(artifacts / "r4_no_rematch_320x568.png"))
            ctx.close()
        print("R4: PASS")
        browser.close()
    httpd.shutdown()


if __name__ == "__main__":
    main()
