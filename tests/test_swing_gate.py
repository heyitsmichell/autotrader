"""Package A: a paused swing sleeve stops new entries everywhere; repeated refusals log once."""
import asyncio
import dataclasses
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app import fastloop
from app.engine import chase
from app.market import ET, set_test_time
from test_fastloop import _loop
from test_market_orders import _chase_setup
from test_option_entries import eng as opt_eng  # noqa: F401  (fixture)
from test_option_entries import sig


@pytest.fixture(autouse=True)
def _clock():
    yield
    from conftest import TEST_TIME_ET
    set_test_time(TEST_TIME_ET.astimezone(ET))


def _pause_swing(e, enabled=True, paused=True):
    e.s = dataclasses.replace(e.s, sleeves_enabled=enabled)
    e.db.upsert_sleeve_state("swing", cash=0, paused=paused,
                             pause_reason="drawdown -196.6% reached the pause line")


def _count(e):
    return e.db.conn.execute("SELECT COUNT(*) FROM proposals").fetchone()[0]


BUY = dict(symbol="AAPL", side="BUY", quantity=4, limit_price=100.0, confidence=0.5, rationale="t")


async def test_paused_swing_blocks_entries_not_exits(test_engine, mock_broker):
    e = test_engine
    _pause_swing(e)
    run = e.db.create_run("t")
    before = _count(e)
    r = await e._on_proposal(run, dict(BUY))
    assert r.startswith("REJECTED (paused)") and _count(e) == before
    pid = e.db.add_proposal(None, dict(BUY), "pending", ref_price=100.0)
    row = await e.execute(pid, actor="user")
    assert row["status"] == "rejected" and "swing sleeve is paused" in row["reason"]
    assert e.opening_block_reason(False) and "paused" in e.opening_block_reason(False)
    sell = dict(BUY, side="SELL")
    assert not e._is_opening(sell)


async def test_no_gate_when_unpaused_or_sleeves_off(test_engine):
    e = test_engine
    _pause_swing(e, enabled=True, paused=False)
    assert e.opening_block_reason(False) is None
    _pause_swing(e, enabled=False, paused=True)
    assert e.opening_block_reason(False) is None


def test_fast_loop_stops_arming_when_entries_blocked():
    saved = {k: getattr(fastloop, k) for k in ("market_is_open", "now_et", "indicators", "ta")}
    try:
        fastloop.market_is_open = lambda: True
        from datetime import datetime
        fastloop.now_et = lambda: datetime(2026, 11, 20, 11, 0)
        fastloop.indicators = SimpleNamespace(
            features=lambda b, bench=None: {"close": b[-1]["close"]},
            ml_features=lambda b, bench=None: {"close": b[-1]["close"]})
        fastloop.ta = SimpleNamespace(
            analyze=lambda f, s: {"close": f["close"], "atr": 2.0, "trend": "up", "strength": 0.5,
                                  "vol": "normal", "ta_score": 0.40, "ta_components": []},
            levels=saved["ta"].levels)
        loop, calls = _loop(price=97.0)
        loop.engine.opening_block_reason = lambda _o: "x"
        assert asyncio.run(loop.tick()) == [] and not calls and loop.armed == []
        loop.engine.opening_block_reason = lambda _o: None
        assert len(asyncio.run(loop.tick())) == 1
    finally:
        for k, v in saved.items():
            setattr(fastloop, k, v)


def test_fast_loop_buying_power_rejections_log_once_for_all_symbols():
    loop, _ = _loop(price=97.0)
    msg = "REJECTED (buying power): swing buying power $40.12 does not cover the order at $80.00"
    assert loop._should_log_result("AAPL", msg, now=1000.0) is True
    assert loop._should_log_result("TLT", msg, now=1100.0) is False
    assert loop._should_log_result("TLT", msg, now=1000.0 + 31 * 60) is True


async def test_option_entries_blocked_log_once_across_runs(opt_eng):
    e = opt_eng
    e.order_send_blocked = lambda: True
    assert await e.propose_option_entries(1, [sig()]) == 0
    assert await e.propose_option_entries(2, [sig()]) == 0
    assert not e.captured
    lines = [r[0] for r in e.db.conn.execute("SELECT message FROM events").fetchall()
             if r[0].startswith("Option entries skipped:")]
    assert len(lines) == 1


async def test_chase_resend_shrinks_to_swing_buying_power(test_engine, mock_broker, monkeypatch):
    e = test_engine
    pid, book = _chase_setup(e, mock_broker, monkeypatch, last=80.0)
    e.s = dataclasses.replace(e.s, max_order_usd=1e9, max_order_qty=1000, max_position_usd=1e9,
                             max_risk_per_trade_usd=1e9)
    e.risk.s = e.portfolio.s = e.s
    e.db.update_proposal(pid, quantity=100, limit_price=80.0, ref_price=80.0, sl=76.0, tp=90.0)
    e.s = dataclasses.replace(e.s, broker_mode="webull")
    monkeypatch.setattr(e, "_swing_buying_power", AsyncMock(return_value=5000.0))
    assert await chase.EntryChaser(e).run_once() == [pid]
    assert mock_broker.place_order.await_args.args[2] == 62
    assert e.db.get_proposal(pid)["quantity"] == 62
    assert e.db.get_trade(pid)["quantity_requested"] == 62


async def test_paused_swing_does_not_block_sell(test_engine, mock_broker):
    e = test_engine
    _pause_swing(e)
    run = e.db.create_run("t")
    r = await e._on_proposal(run, dict(BUY, side="SELL", quantity=1))
    assert "paused" not in r.lower()
    pid = e.db.add_proposal(None, dict(BUY, side="SELL", quantity=1), "pending", ref_price=100.0)
    row = await e.execute(pid, actor="user")
    assert "paused" not in str(row.get("reason") or "")


async def test_chase_plan_none_while_swing_paused(test_engine, mock_broker, monkeypatch):
    e = test_engine
    pid, book = _chase_setup(e, mock_broker, monkeypatch, last=80.0)
    _pause_swing(e)
    assert await chase.EntryChaser(e)._plan(e.db.get_proposal(pid)) is None
