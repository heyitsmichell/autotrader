"""SWING_ENABLED=false (live): the owner's own option position and open order are never touched."""
import dataclasses

from app.engine.option_exits import parse_held_options

COID = "038EGBGB8O80O0K8QUA8000000"
OCC = "AVGO270115C00550000"
POS_TEXT = f"Symbol: {OCC} Qty: 1 Cost: 10.00 Last: 0.05\n"   # deep loss: a stop would fire
ORDER_TEXT = "\n".join([f"Client Order ID: {COID}", f"  Client Order ID: {COID}", "  Order ID: O1",
                        f"  Symbol: {OCC}", "  Side: SELL", "  Status: WORKING", "  Total Quantity: 1",
                        "  Limit Price: 30.0"]) + "\n"


def _wire(eng, monkeypatch, swing):
    eng.s = dataclasses.replace(eng.s, swing_enabled=swing)
    eng.option_exits.s = eng.s
    calls = []

    async def positions_text():
        return POS_TEXT

    async def open_orders_text():
        return ORDER_TEXT

    async def cancel_order(coid):
        calls.append(("cancel", coid))
        return "cancelled"

    async def place_order(*a, **kw):
        calls.append(("place", a, kw))
        return "Order placed"

    async def place_stop(*a, **kw):
        calls.append(("stop", a, kw))
        return "ok"

    for n, f in (("positions_text", positions_text), ("open_orders_text", open_orders_text),
                 ("cancel_order", cancel_order), ("place_order", place_order),
                 ("place_stop", place_stop)):
        monkeypatch.setattr(eng.broker, n, f)
    return calls


def test_text_parses_as_option():
    assert [r.symbol for r in parse_held_options(POS_TEXT)] == [OCC]


async def test_swing_off_nothing_armed_or_exited(test_engine, monkeypatch):
    calls = _wire(test_engine, monkeypatch, False)
    assert await test_engine.option_exits.held_options() == []
    assert await test_engine.option_exits.arm() == []
    assert await test_engine.option_exits.run_once() == []
    assert await test_engine.option_exits.close_all("test") == []
    assert calls == []


async def test_swing_off_reconcile_places_cancels_nothing(test_engine, monkeypatch):
    calls = _wire(test_engine, monkeypatch, False)
    summary = await test_engine.startup_reconcile()
    assert summary["orphans"] == 0 and summary["options_armed"] == 0
    assert not [r for r in test_engine.db.proposals(50) if r["status"] == "orphan"]
    assert await test_engine._verify_protective_stops() == 0
    assert calls == []


async def test_swing_off_cancel_open_orders_skips_foreign(test_engine, monkeypatch):
    calls = _wire(test_engine, monkeypatch, False)
    assert await test_engine.cancel_open_orders(True, "test") == 0
    assert calls == []


async def test_swing_off_flatten_options_noop(test_engine, monkeypatch):
    calls = _wire(test_engine, monkeypatch, False)
    result = {"orders": [], "errors": []}
    await test_engine._flatten_options("user", "test", result)
    assert result == {"orders": [], "errors": []} and calls == []


async def test_swing_off_risk_tick_places_nothing(test_engine, monkeypatch):
    calls = _wire(test_engine, monkeypatch, False)
    assert await test_engine.option_exits.run_once() == []
    assert calls == []


async def test_swing_on_unchanged(test_engine, monkeypatch):
    """Paper: the held option is still seen and a foreign order is still adopted / cancelled."""
    calls = _wire(test_engine, monkeypatch, True)
    assert [r.symbol for r in await test_engine.option_exits.held_options()] == [OCC]
    assert await test_engine._adopt_orphan_orders() == 1
    # adopted as a known row now, so cancel_open_orders (swing on) cancels it
    assert await test_engine.cancel_open_orders(True, "test") == 1
    assert calls == [("cancel", COID)]


async def test_swing_off_flatten_sells_nothing(test_engine, monkeypatch):
    from app import market
    calls = _wire(test_engine, monkeypatch, False)
    monkeypatch.setattr(market, "order_session", lambda *a, **k: "CORE")
    import app.engine.flatten as fl
    monkeypatch.setattr(fl, "order_session", lambda *a, **k: "CORE")

    async def positions(fresh=False):
        return {"XYZ": 5.0}
    monkeypatch.setattr(test_engine.broker, "positions", positions)
    result = await test_engine.flatten("user", "test")
    assert not [c for c in calls if c[0] in ("place", "stop")]
    assert calls == [] and result["orders"] == []


async def test_swing_off_cancel_open_orders_cancels_own_sleeve_buy(test_engine, monkeypatch):
    calls = _wire(test_engine, monkeypatch, False)
    own = "OWNSLEEVEBUY000000000000000001"
    test_engine.db.add_sleeve_order("momentum", "AAA", "stock", "BUY", 1, 50.0, own, status="working")
    own_order = "\n".join([f"Client Order ID: {own}", f"  Client Order ID: {own}", "  Order ID: O2",
                           "  Symbol: AAA", "  Side: BUY", "  Status: WORKING", "  Total Quantity: 1",
                           "  Limit Price: 50.0"]) + "\n"

    async def open_orders_text():
        return ORDER_TEXT + own_order
    monkeypatch.setattr(test_engine.broker, "open_orders_text", open_orders_text)
    assert await test_engine.cancel_open_orders(True, "test") == 1
    assert calls == [("cancel", own)]          # the foreign (owner's) order is skipped


WEBULL_OPT_POSITIONS = """=== Positions ===
  Symbol: AVGO  Position ID: ABC123  Qty: 1  Available Qty: 1  Type: OPTION  Strategy: SINGLE  Cost: 10.00  Last: 0.05  Market Value: 5.00  Unrealized P&L: -995.00  Currency: USD
            Leg: AVGO  Leg ID: ABC123  Qty: N/A  Type: OPTION  Option: CALL  Strike: 550  Exp: 2027-01-15  Multiplier: 100  Deliverable: 100  ExpType: PM
"""


def test_real_webull_option_layout_skipped_by_rows_seen_by_options():
    from app.portfolio_parsing import parse_position_rows
    assert parse_position_rows(WEBULL_OPT_POSITIONS) == []
    held = parse_held_options(WEBULL_OPT_POSITIONS)
    assert [h.symbol for h in held] == [OCC]
