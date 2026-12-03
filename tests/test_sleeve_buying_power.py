"""Package B: sleeve buys sized to buying power, honest rebalance log, gradual targets."""
from __future__ import annotations

import pytest

from app.sleeves.manager import SleeveManager  # noqa: F401
from test_sleeve_manager import (FakeBroker, FakeEngine, make_settings, at, seed, seed_targets, logs,  # noqa: F401
                                 env as _env)

env = _env
NL = 1118969.37
TGT = NL / 4


class BpBroker(FakeBroker):
    def __init__(self):
        super().__init__()
        self.bp = 1e9
        self.contract_calls = 0

    async def balance_text(self):
        return f"Buying Power: {self.bp}\n"

    async def option_contracts(self, syms):
        self.contract_calls += 1
        return self.contracts_text


@pytest.fixture
def e(env):
    env.broker.__class__ = BpBroker
    env.broker.bp, env.broker.contract_calls = 1e9, 0
    return env


def build(e, **kw):
    kw.setdefault("broker_mode", "webull")
    kw.setdefault("sleeve_momentum_enabled", True)
    kw.setdefault("sleeve_putwrite_enabled", True)
    kw.setdefault("sleeve_vaa_enabled", True)
    return e.build(**kw)


def snap(**last):
    return {"last": dict(last), "raw_qty": {}, "options": {}, "net_liq": NL, "cash": 0.0, "mv_px": {}}


def count(e, text):
    return sum(text in m for m in logs(e.db))


async def test_place_stock_sizes_down_and_warns_once(e):
    seed(e.db, "momentum")
    eng, mgr = build(e)
    e.broker.prices = {"SHY": 81.20}
    e.broker.bp = 11252.30
    await mgr._place_stock("momentum", "SHY", "BUY", 615, 81.2, "t")
    assert [p["qty"] for p in e.broker.placed] == [138]
    e.broker.placed.clear()
    e.broker.bp = 40.12
    await mgr._place_stock("momentum", "SHY", "BUY", 615, 81.2, "t")
    await mgr._place_stock("momentum", "SHY", "BUY", 615, 81.2, "t")
    assert e.broker.placed == []
    assert count(e, "waiting for buying power") == 1


async def test_buy_pass_waits_without_using_a_pass(e):
    seed_targets(e.db, "momentum", {"SHY": 1.0}, cash=250000.0)
    eng, mgr = build(e)
    e.broker.prices = {"SHY": 81.2}
    e.broker.bp = 40.12
    for _ in range(3):
        await mgr._rebalance_step("momentum", {"momentum": {"equity": 250000.0}}, snap(SHY=81.2))
    import json
    assert json.loads(e.db.sleeve_state("momentum")["meta_json"])["passes"] == 0
    assert e.broker.placed == []
    assert count(e, "rebalanced to") == 0
    assert count(e, "waiting for buying power") == 1


async def test_passes_used_up_is_partly_rebalanced(e):
    seed(e.db, "momentum", cash=250000.0,
         meta={"targets": {"SHY": 1.0}, "targets_month": "2026-12", "passes": 12})
    eng, mgr = build(e)
    e.broker.prices = {"SHY": 81.2}
    await mgr._rebalance_step("momentum", {"momentum": {"equity": 250000.0}}, snap(SHY=81.2))
    assert count(e, "stopped after 12 passes") == 1
    assert count(e, "rebalanced to") == 0
    ev = e.db.sleeve_events(30, "momentum")
    assert ev[-1]["text"].startswith("Partly rebalanced")


async def test_target_equity(e):
    eng, mgr = build(e)
    mgr.last_values = {"total": {"equity": NL}}
    assert mgr.target_equity() == pytest.approx(279742.3425)


def seed_release(e, vaa_eq_cash=0.0):
    e.db.upsert_sleeve_state("putwrite", cash=464000.0, start_capital=464000.0, start_date="2026-12-01",
                             peak_equity=464000.0, paused=False)
    e.db.upsert_sleeve_state("vaa", cash=vaa_eq_cash, start_capital=500000.0, start_date="2026-12-01",
                             peak_equity=500000.0, paused=False, last_rebalance="2026-12-01T10:00:00")


async def test_release_cash_funds_vaa(e):
    seed_release(e)
    eng, mgr = build(e)
    mgr.last_values = {"total": {"equity": NL}, "vaa": {"equity": 0.0}, "putwrite": {"equity": 464000.0}}
    mgr.release_cash("putwrite", 184257.66, "t")
    pw, vaa = e.db.sleeve_state("putwrite"), e.db.sleeve_state("vaa")
    assert pw["cash"] == pytest.approx(279742.34)
    assert vaa["cash"] == pytest.approx(184257.66)
    flows = e.db.get_kv("sleeve_flows")
    assert {"day": "2026-12-01", "key": "putwrite", "amount": -184257.66} in flows
    assert {"day": "2026-12-01", "key": "vaa", "amount": 184257.66} in flows
    assert pw["start_capital"] == pytest.approx(464000.0 - 184257.66)
    assert pw["peak_equity"] == pytest.approx(464000.0 - 184257.66)
    assert vaa["last_rebalance"] is None


async def test_release_cash_overflow_goes_to_swing(e):
    seed_release(e, vaa_eq_cash=250000.0)
    eng, mgr = build(e)
    mgr.last_values = {"total": {"equity": NL}, "vaa": {"equity": 250000.0}}
    mgr.release_cash("putwrite", 100000.0, "t")
    flows = e.db.get_kv("sleeve_flows")
    assert {"day": "2026-12-01", "key": "vaa", "amount": pytest.approx(29742.34)} in flows
    assert {"day": "2026-12-01", "key": "swing", "amount": pytest.approx(70257.66)} in flows


def pw_setup(e, bp):
    e.db.upsert_sleeve_state("putwrite", cash=464000.0, start_capital=464000.0, start_date="2026-12-01",
                             peak_equity=464000.0, paused=False)
    e.db.upsert_sleeve_state("vaa", cash=0.0, start_capital=0.0, start_date="2026-12-01",
                             peak_equity=0.0, paused=False)
    e.broker.prices = {"QQQ": 600.0}
    e.broker.contracts_text = "QQQ261231P00580000"
    e.broker.snaps = {"QQQ261231P00580000": {"delta": -0.30, "bid": 5.0, "ask": 5.2}}
    e.broker.bp = bp
    eng, mgr = build(e)
    mgr.last_values = {"total": {"equity": NL}, "vaa": {"equity": 0.0}}
    return mgr


async def test_putwrite_sized_to_target(e):
    mgr = pw_setup(e, 1e9)
    await mgr._putwrite_step({}, snap(QQQ=600.0))
    assert e.db.sleeve_state("putwrite")["cash"] == pytest.approx(TGT, abs=0.01)
    assert [p["qty"] for p in e.broker.opt_placed] == [4]
    assert e.broker.opt_placed[0]["sym"] == "QQQ261231P00580000"


async def test_putwrite_sized_to_buying_power(e):
    mgr = pw_setup(e, 100000.0)
    await mgr._putwrite_step({}, snap(QQQ=600.0))
    assert [p["qty"] for p in e.broker.opt_placed] == [1]


async def test_putwrite_waits_for_buying_power_without_retry_storm(e):
    mgr = pw_setup(e, 10000.0)
    await mgr._putwrite_step({}, snap(QQQ=600.0))
    assert e.broker.opt_placed == []
    n = e.broker.contract_calls
    await mgr._putwrite_step({}, snap(QQQ=600.0))
    assert e.broker.contract_calls == n


async def test_momentum_trades_down_to_target_sells_first(e):
    seed(e.db, "momentum", cash=0.0, meta={"targets": {"MU": 1.0}, "targets_month": "2026-12", "passes": 0})
    e.db.set_sleeve_holding("momentum", "MU", "stock", 680, 600.0)
    eng, mgr = build(e)
    e.broker.prices = {"MU": 720.29}
    mgr.last_values = {"total": {"equity": NL}}
    await mgr._rebalance_step("momentum", {"momentum": {"equity": 489797.2}}, snap(MU=720.29))
    assert e.broker.placed and all(p["side"] == "SELL" for p in e.broker.placed)
    left = e.db.sleeve_holdings("momentum")[0]["qty"]
    assert left == pytest.approx(TGT * 0.995 / 720.29, abs=2)


async def test_capital_hold_blocks_buys_and_puts(e):
    seed_targets(e.db, "momentum", {"SHY": 1.0}, cash=250000.0)
    eng, mgr = build(e)
    mgr.capital_hold = "x"
    e.broker.prices = {"SHY": 81.2}
    await mgr._rebalance_step("momentum", {"momentum": {"equity": 250000.0}}, snap(SHY=81.2))
    assert e.broker.placed == []
    pw = pw_setup(e, 1e9)
    pw.capital_hold = "x"
    await pw._putwrite_step({}, snap(QQQ=600.0))
    assert e.broker.opt_placed == []


async def test_vaa_at_zero_does_nothing(e):
    e.db.upsert_sleeve_state("vaa", cash=0.0, start_capital=0.0, start_date="2026-12-01",
                             peak_equity=0.0, paused=False,
                             meta={"targets": {"SHY": 1.0}, "targets_month": "2026-12", "passes": 0})
    eng, mgr = build(e)
    e.broker.prices = {"SHY": 81.2}
    await mgr._rebalance_step("vaa", {"vaa": {"equity": 0.0}}, snap(SHY=81.2))
    assert e.db.sleeve_state("vaa")["last_rebalance"] is None
    assert count(e, "rebalanced") == 0


async def test_release_cash_skips_tiny_amounts(e):
    seed_release(e)
    eng, mgr = build(e)
    mgr.last_values = {"total": {"equity": NL}, "vaa": {"equity": 0.0}}
    mgr.release_cash("putwrite", 500.0, "t")          # < 1% of target (~2797)
    assert e.db.sleeve_state("putwrite")["cash"] == 464000.0
    assert not e.db.get_kv("sleeve_flows")


async def test_release_twice_does_not_overfund_vaa(e):
    seed_release(e)
    eng, mgr = build(e)
    mgr.last_values = {"total": {"equity": NL}, "vaa": {"equity": 0.0}}
    mgr.release_cash("putwrite", 200000.0, "t")
    mgr.release_cash("putwrite", 200000.0, "t")
    assert e.db.sleeve_state("vaa")["cash"] == pytest.approx(TGT)


async def test_buy_short_of_own_cash_counts_a_pass(e):
    seed_targets(e.db, "momentum", {"SHY": 1.0}, cash=0.0)
    eng, mgr = build(e)
    e.broker.prices = {"SHY": 81.2}
    e.broker.bp = 1e9
    await mgr._rebalance_step("momentum", {"momentum": {"equity": 250000.0}}, snap(SHY=81.2))
    import json
    assert json.loads(e.db.sleeve_state("momentum")["meta_json"])["passes"] == 1
    assert count(e, "waiting for buying power") == 0
    assert e.broker.placed == []


async def test_zero_vaa_makes_no_quote_calls(e):
    e.db.upsert_sleeve_state("vaa", cash=0.0, start_capital=0.0, start_date="2026-12-01",
                             peak_equity=0.0, paused=False)
    eng, mgr = build(e)
    calls = []

    async def spy(*a, **k):
        calls.append(a)
        return 1.0
    mgr._price = spy
    await mgr._rebalance_step("vaa", {"vaa": {"equity": 0.0}}, snap())
    assert calls == []


async def test_shortfall_still_runs_put_exit(e):
    from test_sleeve_manager import pw_chain
    pw_chain(e)
    at("2026-12-01", "15:35")
    seed(e.db, "putwrite")
    e.db.set_sleeve_holding("putwrite", "QQQ261201P00385000", "option", -2, 5.0)
    e.broker.prices = {"QQQ": 380.0}
    e.broker.options_text = "Symbol: QQQ261201P00385000 Qty: -2 Mark: 6.0 Type: OPTION"
    e.broker.snaps = {"QQQ261201P00385000": {"bid": 5.8, "ask": 6.0}}
    eng, mgr = build(e)

    class SmallPortfolio:
        _cache = {"positions": []}

        async def snapshot(self, *a, **k):
            return {"balance": {"net_liq": 1_000.0}}
    eng.portfolio = SmallPortfolio()
    await mgr.tick()
    o = e.broker.opt_placed
    assert len(o) == 1 and o[0]["intent"] == "BUY_TO_CLOSE"
