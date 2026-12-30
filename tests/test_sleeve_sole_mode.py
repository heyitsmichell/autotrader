"""Sole mode: swing off with exactly one sleeve enabled owns the whole account."""
from __future__ import annotations

import pandas as pd
import pytest

from tests.test_sleeve_manager import env, logs, seed_targets  # noqa: F401
from tests.test_sleeve_manager import FakeBroker  # noqa: F401


@pytest.fixture(autouse=True)
def no_download(monkeypatch):
    """No Yahoo history (tests that trade seed their targets): the real S&P 500 download takes ~12 s."""
    monkeypatch.setattr("app.sleeves.data.daily_closes", lambda syms, period="18mo": pd.DataFrame())


class Portfolio:
    _cache = None

    def __init__(self, nl=1000.0, cash=1000.0):
        self.nl, self.cash = nl, cash

    async def snapshot(self):
        return {"balance": {"net_liq": self.nl, "cash": self.cash}}


def build(e, nl=1000.0, cash=1000.0, **kw):
    from tests.test_sleeve_manager import FakeEngine, SleeveManager, make_settings
    kw.setdefault("sleeve_momentum_enabled", True)
    eng = FakeEngine(make_settings(**kw), e.db, e.broker, Portfolio(nl, cash))
    return eng, SleeveManager(eng)


async def test_sole_mode_owns_account(env):
    eng, mgr = build(env, swing_enabled=False, sleeve_start_capital=500000.0)
    await mgr.tick()
    assert mgr.last_error is None
    st = env.db.sleeve_state("momentum")
    assert st["cash"] == 1000.0 and st["start_capital"] == 1000.0
    assert env.db.sleeve_state("putwrite") is None and env.db.sleeve_state("vaa") is None
    assert mgr.capital_shortfall(1000.0) is None
    assert mgr.target_equity() == 1000.0


async def test_swing_off_needs_exactly_one_sleeve(env):
    env.broker.prices = {"BBB": 50.0}
    seed_targets(env.db, "momentum", {"BBB": 1.0}, cash=1000.0)
    eng, mgr = build(env, swing_enabled=False, sleeve_vaa_enabled=True)
    await mgr.tick()
    assert env.broker.placed == []
    assert any("exactly one" in m for m in logs(env.db))


async def test_swing_never_paused_or_recorded(env):
    eng, mgr = build(env, swing_enabled=False)
    for _ in range(4):
        await mgr.tick()
        await mgr._drawdown_checks({"swing": {"equity": -300.0}})
    assert not (env.db.sleeve_state("swing") or {}).get("paused")
    assert all(r.get("swing") is None for r in env.db.sleeve_equity_series(30))


async def test_paper_with_swing_splits_target(env):
    eng, mgr = build(env, swing_enabled=True)
    await mgr.tick()
    assert mgr.target_equity() == 500.0


async def test_release_cash_noop_in_sole_mode(env):
    eng, mgr = build(env, swing_enabled=False)
    await mgr.tick()
    mgr.release_cash("momentum", 100, "x")
    assert env.db.sleeve_state("momentum")["cash"] == 1000.0


async def test_summary_swing_disabled(env):
    eng, mgr = build(env, swing_enabled=False)
    await mgr.tick()
    s = await mgr.summary()
    assert next(x for x in s["sleeves"] if x["id"] == "swing")["status"] == "disabled"


async def test_rebase_dry_run_uses_broker_cash(env):
    eng, mgr = build(env, nl=1234.5, cash=1234.5, swing_enabled=False)
    await mgr.tick()
    r = await mgr.rebase_after_withdrawal("2026-12-01", apply=False)
    assert r["sleeves"]["momentum"]["cash_after"] == 1234.5


async def test_no_net_liq_means_no_orders(env):
    env.broker.prices = {"BBB": 50.0}
    seed_targets(env.db, "momentum", {"BBB": 1.0}, cash=77.0)
    eng, mgr = build(env, nl=None, cash=None, swing_enabled=False)
    await mgr.tick()
    assert env.broker.placed == []
    assert env.db.sleeve_state("momentum")["cash"] == 77.0


class RecBroker(FakeBroker):
    async def place_order(self, sym, side, qty, px, coid, trading_session=None, **kw):
        self.placed.append(dict(sym=sym, side=side, qty=qty, px=px, coid=coid, **kw))


async def test_sole_fractional_buy_fill_cash_sync_no_second_buy(env):
    env.broker.__class__ = RecBroker
    env.broker.prices = {"BBB": 50.0}
    seed_targets(env.db, "momentum", {"BBB": 1.0}, cash=1000.0)
    eng, mgr = build(env, swing_enabled=False, sleeve_fractional=True, sleeve_min_trade_usd=5.0)
    await mgr.tick()
    o = next(x for x in env.broker.placed if x.get("entrust_type") == "AMOUNT")
    n_orders = len(env.broker.placed)
    amt = o["total_cash_amount"]
    qty = round(amt / 50.0, 4)
    env.broker.fill(o["coid"], qty, 50.0)
    eng.portfolio.cash = round(1000.0 - qty * 50.0, 2)
    mgr._last_tick = 0.0
    await mgr.tick()
    assert len(env.broker.placed) == n_orders
    assert env.db.sleeve_state("momentum")["cash"] == eng.portfolio.cash
    assert {h["symbol"]: h["qty"] for h in env.db.sleeve_holdings("momentum")}["BBB"] == qty


async def test_amount_filled_without_qty_stays_working_one_alert(env):
    env.broker.__class__ = RecBroker
    env.broker.prices = {"BBB": 50.0}
    seed_targets(env.db, "momentum", {"BBB": 1.0}, cash=1000.0)
    eng, mgr = build(env, swing_enabled=False, sleeve_fractional=True, sleeve_min_trade_usd=5.0)
    await mgr.tick()
    coid = next(x for x in env.broker.placed if x.get("entrust_type") == "AMOUNT")["coid"]
    env.broker.fill(coid, 0, 0, status="FILLED")
    await mgr.sync_orders()
    await mgr.sync_orders()
    row = env.db.sleeve_orders("momentum", 5)[0]
    assert row["status"] in ("working", "submitting", "partial")
    assert sum("FILLED without fill qty" in m for m in logs(env.db)) == 1


async def test_sole_equity_ignores_foreign_positions(env):
    # the user's own option / stocks count in broker net liq (1030) but not in the sleeve's equity
    env.broker.prices = {"BBB": 50.0}
    env.broker.qty = {"FOREIGN": 3}
    env.broker.prices["FOREIGN"] = 10.0
    seed_targets(env.db, "momentum", {"BBB": 1.0}, cash=0.0)
    eng, mgr = build(env, nl=1030.0, cash=1001.61, swing_enabled=False)
    await mgr.tick()
    assert mgr.last_values["momentum"]["equity"] == pytest.approx(1001.61)
    st = env.db.sleeve_state("momentum")
    assert st["start_capital"] == pytest.approx(1001.61) and st["peak_equity"] == pytest.approx(1001.61)


async def _flow_setup(env, nl=1000.0, cash=1000.0):
    eng, mgr = build(env, nl=nl, cash=cash, swing_enabled=False)
    await mgr.tick()
    return eng, mgr


async def test_sole_external_cash_inflow_is_not_return(env):
    eng, mgr = await _flow_setup(env)
    eng.portfolio.nl, eng.portfolio.cash = 1300.0, 1300.0      # user's AVGO sell fills: +$300 cash
    mgr._last_tick = 0.0
    await mgr.tick()
    st = env.db.sleeve_state("momentum")
    assert st["cash"] == 1300.0
    assert st["start_capital"] == pytest.approx(1300.0) and st["peak_equity"] == pytest.approx(1300.0)
    assert mgr.last_values["momentum"]["equity"] == pytest.approx(1300.0)
    assert any(f["key"] == "momentum" and f["amount"] == 300.0 for f in env.db.get_kv("sleeve_flows"))
    mgr._last_tick = 0.0
    await mgr.tick()                                            # no repeat
    assert sum("external USD cash change" in m for m in logs(env.db)) == 1


async def test_sole_external_cash_outflow_no_drawdown_pause(env):
    eng, mgr = await _flow_setup(env)
    eng.portfolio.nl, eng.portfolio.cash = 600.0, 600.0        # user buys a stock personally: -$400
    mgr._last_tick = 0.0
    await mgr.tick()
    st = env.db.sleeve_state("momentum")
    assert st["start_capital"] == pytest.approx(600.0) and st["peak_equity"] == pytest.approx(600.0)
    assert not st.get("paused")
    assert any("external USD cash change $-400.00" in m for m in logs(env.db))


async def test_sole_cash_is_not_synced_while_an_order_is_open(env):
    eng, mgr = await _flow_setup(env)
    env.db.add_sleeve_order("momentum", "AAA", "stock", "BUY", 1, 50.0, "coid-open", status="working")
    eng.portfolio.nl, eng.portfolio.cash = 1300.0, 1300.0
    mgr._last_tick = 0.0
    await mgr.tick()
    st = env.db.sleeve_state("momentum")
    assert st["cash"] == 1000.0 and st["start_capital"] == pytest.approx(1000.0)
    assert not any("external USD cash change" in m for m in logs(env.db))
    env.db.update_sleeve_order(env.db.sleeve_orders("momentum", 1)[0]["id"], status="cancelled")
    mgr._last_tick = 0.0
    await mgr.tick()                                            # order gone: the $300 is a flow, not profit
    st = env.db.sleeve_state("momentum")
    assert st["cash"] == 1300.0 and st["start_capital"] == pytest.approx(1300.0)
