"""SWING_ENABLED=false: hard gates on the swing engine; sleeve dust tolerance."""
import dataclasses

from app.broker.market_data import subtract_reserved
from app.portfolio_parsing import swing_rows
from tests.test_api_support import HDR, make_app, make_client
from tests.test_supervisor import make


def _off(s):
    return dataclasses.replace(s, swing_enabled=False)


async def test_opening_block_reason(test_engine):
    test_engine.s = _off(test_engine.s)
    assert "SWING_ENABLED" in test_engine.opening_block_reason(False)
    test_engine.s = dataclasses.replace(test_engine.s, swing_enabled=True)
    assert "SWING_ENABLED" not in (test_engine.opening_block_reason(False) or "")


async def test_start_scheduler_refused(test_engine):
    test_engine.s = _off(test_engine.s)
    try:
        test_engine.start_scheduler()
        raise AssertionError("expected ValueError")
    except ValueError as e:
        assert "swing engine is off" in str(e)
    assert not test_engine.scheduler_on


def test_supervisor_auto_start_needs_swing(test_settings, test_db):
    sup, eng, _ = make(test_settings, test_db, swing_enabled=False, auto_start_scheduler=True)
    eng.start_scheduler = lambda: (_ for _ in ()).throw(AssertionError("started"))
    sup.auto_start_scheduler()


async def test_run_cycle_skipped(test_engine):
    test_engine.s = _off(test_engine.s)
    assert await test_engine.run_cycle("manual") is None
    msgs = [e["message"] if isinstance(e, dict) else str(e) for e in test_engine.db.events(50)] \
        if hasattr(test_engine.db, "events") else []
    assert not msgs or any("swing engine is off" in m for m in msgs)


def test_subtract_reserved_dust():
    assert subtract_reserved({"AAA": 0.37125}, lambda: {"AAA": 0.3712}) == {}
    assert subtract_reserved({"AAA": 5.0}, lambda: {"AAA": 3.0}) == {"AAA": 2.0}
    assert subtract_reserved({"AAA": 1.0}, lambda: {"AAA": 1.0}) == {}


def test_swing_rows_dust():
    rows = [{"symbol": "AAA", "qty": 0.37125, "market_value": 10.0, "unrealized_pnl": 1.0}]
    assert swing_rows(rows, {"AAA": 0.3712}) == []


async def test_api_run_409(tmp_path):
    app = make_app(tmp_path)
    app.state.engine.s = _off(app.state.settings)
    app.state.broker.connected = True
    app.state.engine.kill_switch = False
    app.state.engine.running = False
    async with make_client(app) as c:
        r = await c.post("/api/run", headers=HDR)
    assert r.status_code == 409 and "swing engine is off" in r.text
    app.state.db.close()
