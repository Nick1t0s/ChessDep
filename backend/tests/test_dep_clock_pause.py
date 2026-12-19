import app.core.clock as clock_module
from app.services.game_clock import DEP_CLOCK_PAUSE_MS
from tests.conftest import start_game


async def _state(client, game_id: str) -> dict:
    resp = await client.get(f"/api/v1/games/{game_id}")
    assert resp.status_code == 200, resp.text
    return resp.json()


async def test_dep_pauses_running_clock(alice, bob, rng, frozen) -> None:
    game_id = await start_game(alice, bob, rng)
    resp = await alice.post(f"/api/v1/games/{game_id}/move", json={"uci": "e2e4"})
    assert resp.status_code == 200, resp.text
    resp = await bob.post(f"/api/v1/games/{game_id}/move", json={"uci": "e7e5"})
    assert resp.status_code == 200, resp.text
    frozen.advance(5)
    before_white = (await _state(alice, game_id))["clocks"]["white_ms"]
    before_black = (await _state(alice, game_id))["clocks"]["black_ms"]
    rng.values = [0.0]
    resp = await alice.post(f"/api/v1/games/{game_id}/dep", json={"square": "b1", "target": "Q"})
    assert resp.status_code == 200, resp.text
    # Белые получили инкремент (3+2 -> +2000ms), ход перешёл к чёрным, часы чёрных на паузе 3с.
    clocks = resp.json()["state"]["clocks"]
    assert clocks["white_ms"] == before_white + 2000
    assert clocks["paused_until_ms"] == clock_module.to_ms(clock_module.now()) + DEP_CLOCK_PAUSE_MS
    assert resp.json()["state"]["turn"] == "black"
    frozen.advance(2)
    assert (await _state(alice, game_id))["clocks"]["black_ms"] == before_black
    frozen.advance(2)
    after_state = await _state(alice, game_id)
    assert after_state["clocks"]["black_ms"] == before_black - 1000
    assert after_state["clocks"]["paused_until_ms"] is None


async def test_dep_on_first_move_pauses_black_clock(alice, bob, rng, frozen) -> None:
    game_id = await start_game(alice, bob, rng)
    frozen.advance(5)
    before_black = (await _state(alice, game_id))["clocks"]["black_ms"]
    rng.values = [0.0]
    resp = await alice.post(f"/api/v1/games/{game_id}/dep", json={"square": "b1", "target": "Q"})
    assert resp.status_code == 200, resp.text
    clocks = resp.json()["state"]["clocks"]
    assert clocks["white_ms"] == 180000 - 5000 + 2000
    assert clocks["paused_until_ms"] == clock_module.to_ms(clock_module.now()) + DEP_CLOCK_PAUSE_MS
    frozen.advance(2)
    assert (await _state(alice, game_id))["clocks"]["black_ms"] == before_black
    frozen.advance(2)
    after_state = await _state(alice, game_id)
    assert after_state["clocks"]["black_ms"] == before_black - 1000
    assert after_state["clocks"]["paused_until_ms"] is None
