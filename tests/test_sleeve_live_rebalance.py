"""First live rebalance with real sells: late broker cash, history gaps, refused and oversized sells."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest

from app.broker import BrokerError
from app.sleeves import data
from app.sleeves.strategies import momentum
from tests.test_sleeve_manager import FakeBroker, at, env, logs, seed_targets  # noqa: F401
from tests.test_sleeve_sole_mode import build


class LiveBroker(FakeBroker):
    refuse_sells = refuse_buys = False

    async def place_order(self, sym, side, qty, px, coid, trading_session=None, **kw):
        if self.refuse_sells if side == "SELL" else self.refuse_buys:
            raise BrokerError("order refused")
        self.placed.append(dict(sym=sym, side=side, qty=qty, coid=coid, **kw))


async def tick(mgr):
    mgr._last_tick = 0.0
    await mgr.tick()
    assert mgr.last_error is None


def flows(e):
    return e.db.get_kv("sleeve_flows") or []


def passes(e):
    return json.loads(e.db.sleeve_state("momentum")["meta_json"]).get("passes", 0)


def holding(e, qty=4.0, targets=None, broker_qty=None):
    """$1,000 account: $600 of KEEP (target 60%), ``qty`` x $100 of OLD, which left the targets."""
    e.broker.__class__ = LiveBroker
    e.broker.prices = {"KEEP": 100.0, "OLD": 100.0, "NEW": 100.0}
    e.broker.qty = {"KEEP": 6, "OLD": qty if broker_qty is None else broker_qty}
    seed_targets(e.db, "momentum", targets or {"KEEP": 0.6, "NEW": 0.4}, cash=0.0)
    e.db.set_sleeve_holding("momentum", "KEEP", "stock", 6, 100.0)
    e.db.set_sleeve_holding("momentum", "OLD", "stock", qty, 100.0)
    return build(e, nl=1000.0, cash=0.0, swing_enabled=False, sleeve_fractional=True,
                 sleeve_min_trade_usd=5.0)


async def sell_and_fill(e, mgr):
    await tick(mgr)
    assert [(p["sym"], p["side"], p["qty"]) for p in e.broker.placed] == [("OLD", "SELL", 4)]
    e.broker.fill(e.broker.placed[0]["coid"], 4, 100.0)


async def test_late_sale_cash_never_sells_the_other_stocks(env):
    eng, mgr = holding(env)
    await sell_and_fill(env, mgr)
    for _ in range(5):                                          # broker cash still shows $0
        await tick(mgr)
    assert len(env.broker.placed) == 1                          # KEEP is not trimmed, nothing is bought
    assert mgr.last_values["momentum"]["equity"] == pytest.approx(1000.0, abs=0.1)
    assert env.db.sleeve_state("momentum")["cash"] == pytest.approx(400.0, abs=0.1)
    assert sum("does not show sale proceeds" in m for m in logs(env.db)) == 1
    eng.portfolio.cash = 400.0                                  # posted: the buys go out, no false inflow
    await tick(mgr)
    assert {p["sym"] for p in env.broker.placed[1:]} == {"NEW"}
    assert flows(env) == []


async def test_one_slow_balance_is_not_alerted(env):
    eng, mgr = holding(env)
    await sell_and_fill(env, mgr)
    await tick(mgr)
    eng.portfolio.cash = 400.0
    await tick(mgr)
    assert not any("does not show" in m for m in logs(env.db))
    assert len(env.broker.placed) > 1


async def test_fill_seen_in_cash_before_the_order_status_counts_once(env):
    eng, mgr = holding(env)
    await tick(mgr)
    eng.portfolio.cash = 400.0                                  # cash moved, order still looks open
    await tick(mgr)
    env.broker.fill(env.broker.placed[0]["coid"], 4, 100.0)
    await tick(mgr)
    assert env.db.sleeve_state("momentum")["cash"] == pytest.approx(400.0)
    assert not any("does not show" in m for m in logs(env.db)) and flows(env) == []


async def test_cash_missing_after_settlement_day_is_an_external_flow(env):
    eng, mgr = holding(env)
    await sell_and_fill(env, mgr)
    await tick(mgr)
    # order rows are stamped with the real clock; put the fill on the test's Tuesday 1 December
    env.db.conn.execute("UPDATE sleeve_orders SET updated_at='2026-12-01T16:01:00+00:00'")
    at("2026-12-02", "11:00")
    await tick(mgr)
    assert flows(env) == []
    at("2026-12-03", "11:00")
    await tick(mgr)
    assert flows(env) and flows(env)[0]["amount"] == pytest.approx(-400.0, abs=0.1)


async def test_late_buy_debit_is_not_a_flow(env):
    env.broker.__class__ = LiveBroker
    env.broker.prices = {"NEW": 100.0}
    seed_targets(env.db, "momentum", {"NEW": 1.0}, cash=1000.0)
    eng, mgr = build(env, swing_enabled=False, sleeve_fractional=True, sleeve_min_trade_usd=5.0)
    await tick(mgr)
    n = len(env.broker.placed)
    for p in env.broker.placed:
        env.broker.fill(p["coid"], p["qty"], 100.0)
    await tick(mgr)                                             # cash still says $1,000
    assert len(env.broker.placed) == n
    eng.portfolio.cash = env.db.sleeve_state("momentum")["cash"]
    await tick(mgr)
    assert flows(env) == [] and len(env.broker.placed) == n


async def test_refused_sells_do_not_use_up_the_month(env):
    eng, mgr = holding(env)
    env.broker.refuse_sells = True
    for _ in range(15):
        mgr._unsent_retry_after.clear()
        await tick(mgr)
    assert passes(env) == 0
    assert not env.db.sleeve_state("momentum")["last_rebalance"]
    assert sum("sell(s) went out" in m for m in logs(env.db)) == 1


async def test_refused_buys_do_not_use_up_the_month(env):
    eng, mgr = holding(env)
    await sell_and_fill(env, mgr)
    eng.portfolio.cash = 400.0
    env.broker.refuse_buys = True
    for _ in range(15):
        mgr._unsent_retry_after.clear()
        await tick(mgr)
    assert passes(env) == 1                                     # the sell pass only
    assert not env.db.sleeve_state("momentum")["last_rebalance"]
    n = len(env.db.sleeve_orders("momentum", 200))
    await tick(mgr)                                             # waits 10 minutes between tries
    assert len(env.db.sleeve_orders("momentum", 200)) == n
    env.broker.refuse_buys = False
    mgr._unsent_retry_after.clear()
    await tick(mgr)
    assert {p["sym"] for p in env.broker.placed[1:]} == {"NEW"}


@pytest.mark.parametrize("side", ["sells", "buys"])
async def test_a_day_of_refusals_closes_the_month_with_an_alert(env, side):
    eng, mgr = holding(env)
    if side == "buys":
        await sell_and_fill(env, mgr)
        eng.portfolio.cash = 400.0
    setattr(env.broker, f"refuse_{side}", True)
    for _ in range(40):
        mgr._unsent_retry_after.clear()
        await tick(mgr)
    assert env.db.sleeve_state("momentum")["last_rebalance"]
    assert sum("36 refused tries" in m for m in logs(env.db)) == 1


async def test_no_orders_from_a_stale_balance(env):
    eng, mgr = holding(env)
    await sell_and_fill(env, mgr)

    async def stale():
        return {"balance": {"net_liq": 600.0, "cash": 0.0, "stale": True}}
    fresh, eng.portfolio.snapshot = eng.portfolio.snapshot, stale
    await tick(mgr)
    assert len(env.broker.placed) == 1                          # KEEP is not trimmed to the short net liq
    eng.portfolio.snapshot, eng.portfolio.cash = fresh, 400.0
    await tick(mgr)
    assert {p["sym"] for p in env.broker.placed[1:]} == {"NEW"}


async def test_refused_sells_wait_before_the_next_try(env):
    eng, mgr = holding(env)
    env.broker.refuse_sells = True
    await tick(mgr)
    n = len(env.db.sleeve_orders("momentum", 50))
    await tick(mgr)
    assert len(env.db.sleeve_orders("momentum", 50)) == n


async def test_sell_is_capped_at_the_broker_quantity(env):
    eng, mgr = holding(env, broker_qty=3)
    await tick(mgr)
    assert [(p["sym"], p["qty"]) for p in env.broker.placed] == [("OLD", 3)]
    assert any("the broker holds 3" in m for m in logs(env.db))


async def test_no_sell_for_shares_the_broker_does_not_hold(env):
    eng, mgr = holding(env, broker_qty=0)
    await tick(mgr)
    assert env.broker.placed == [] and passes(env) == 0


def closes(drop=(), gap=()):
    idx = pd.bdate_range(end="2026-11-30", periods=300)
    df = pd.DataFrame({f"S{i}": [100 + i * 0.01 * d for d in range(300)] for i in range(20)}, index=idx)
    df["BRK-B"] = 100.0
    df.loc[idx[-26:-20], list(gap)] = float("nan")              # covers the day the 12-1 return ends
    return df.drop(columns=list(drop))


def test_unranked_reports_missing_and_gappy_symbols():
    assert momentum.unranked(closes(drop=["S1"], gap=["S2"]), ["S1", "S2", "S3"]) == ["S1", "S2"]
    assert momentum.unranked(pd.DataFrame(), ["S1"]) == ["S1"]


@pytest.mark.parametrize("held,kw,waits", [
    ("S1", {"drop": ["S1"]}, True), ("S1", {"gap": ["S1"]}, True), ("BRK.B", {"drop": ["BRK-B"]}, True),
    ("S1", {"drop": ["S2"]}, False),                            # a gap in a stock that is not held
    ("GONE", {}, False),                                        # left the S&P 500: sold as usual
])
async def test_held_stock_without_history_makes_the_rebalance_wait(env, monkeypatch, held, kw, waits):
    monkeypatch.setattr(data, "sp500_symbols", lambda: list(closes().columns))
    monkeypatch.setattr(data, "daily_closes", lambda syms: closes(**kw))
    seed_targets(env.db, "momentum", {}, cash=0.0)
    env.db.upsert_sleeve_state("momentum", meta={})
    env.db.set_sleeve_holding("momentum", held, "stock", 1, 100.0)
    eng, mgr = build(env, swing_enabled=False)
    got = await mgr._targets("momentum")
    assert (got is None) == waits
    assert any("no usable price history for held" in m for m in logs(env.db)) == waits


async def test_personal_sale_cash_is_a_deposit_and_gets_invested(env):
    """The user's own option sale adds USD cash: not strategy profit, and the next rebalance uses it."""
    env.broker.__class__ = LiveBroker
    env.broker.prices = {"KEEP": 100.0, "NEW": 100.0}
    env.broker.qty = {"KEEP": 10}
    seed_targets(env.db, "momentum", {"KEEP": 0.5, "NEW": 0.5}, cash=0.0,
                 last_rebalance="2026-12-01T15:00:00+00:00")
    env.db.set_sleeve_holding("momentum", "KEEP", "stock", 10, 100.0)
    eng, mgr = build(env, nl=1000.0, cash=0.0, swing_enabled=False, sleeve_fractional=True,
                     sleeve_min_trade_usd=5.0)
    await tick(mgr)
    eng.portfolio.nl, eng.portfolio.cash = 1300.0, 300.0
    await tick(mgr)
    st = env.db.sleeve_state("momentum")
    assert st["start_capital"] == pytest.approx(1300.0) and flows(env)[0]["amount"] == 300.0
    assert env.broker.placed == []                              # already rebalanced this month: waits
    env.db.upsert_sleeve_state("momentum", last_rebalance=None)
    await tick(mgr)                                             # next rebalance: targets are 50% of $1,300
    sold = sum(p["qty"] for p in env.broker.placed if p["side"] == "SELL")
    assert sold == pytest.approx(10 - 1300 * 0.995 * 0.5 / 100, abs=0.01)


async def test_deposit_during_the_sells_is_a_flow_not_profit(env):
    eng, mgr = holding(env)
    await tick(mgr)
    start = env.db.sleeve_state("momentum")["start_capital"]
    env.broker.fill(env.broker.placed[0]["coid"], 4, 100.0)
    eng.portfolio.cash = 700.0                                  # $400 of proceeds and a $300 deposit
    await tick(mgr)
    assert [f["amount"] for f in flows(env)] == [pytest.approx(300.0, abs=0.1)]
    assert env.db.sleeve_state("momentum")["start_capital"] == pytest.approx(start + 300.0, abs=0.1)


def age_orders(e, minutes):
    ts = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat(timespec="seconds")
    e.db.conn.execute("UPDATE sleeve_orders SET ts=?", (ts,))


class DetailBroker(LiveBroker):
    """The history page never shows the order; asking for it by id does (or raises ``error``)."""
    detail, error = "", None

    async def order_history_text(self):
        return ""

    async def order_detail_text(self, coid):
        if self.error:
            raise self.error
        return self.detail.replace("COID", coid)


async def detail_setup(e):
    eng, mgr = holding(e)
    e.broker.__class__ = DetailBroker
    await tick(mgr)
    return eng, mgr


async def test_filled_order_missing_from_the_history_is_looked_up(env):
    eng, mgr = await detail_setup(env)
    env.broker.detail = ("Client Order ID: COID\n  Client Order ID: COID\n  Status: FILLED\n"
                         "  Filled Quantity: 4\n  Average Fill Price: 100\n")
    age_orders(env, 11)
    await mgr.sync_orders()
    assert env.db.sleeve_orders("momentum", 1)[0]["status"] == "filled"
    assert env.db.sleeve_state("momentum")["cash"] == pytest.approx(400.0, abs=0.1)
    assert "OLD" not in {h["symbol"] for h in env.db.sleeve_holdings("momentum")}


@pytest.mark.parametrize("error,status", [(BrokerError("order not found"), "failed"),
                                          (BrokerError("no reply", transport=True), "working"),
                                          (BrokerError("Server error (HTTP 404): [X] no order"), "failed"),
                                          (BrokerError("Server error (HTTP 503)"), "working"),
                                          (BrokerError("Server error (HTTP 401)"), "working"),
                                          (BrokerError("Internal error: ConnectionError: reset"), "working"),
                                          (BrokerError("Broker is not connected"), "working"),
                                          (BrokerError("cached failure (negative cache active)"), "working")])
async def test_order_is_given_up_only_when_the_broker_says_it_has_none(env, error, status):
    eng, mgr = await detail_setup(env)
    env.broker.error = error
    age_orders(env, 11)
    await mgr.sync_orders()
    assert env.db.sleeve_orders("momentum", 1)[0]["status"] == "working"       # one answer is not enough
    for _ in range(4):
        await mgr.sync_orders()
    assert env.db.sleeve_orders("momentum", 1)[0]["status"] == status


async def test_stuck_order_is_alerted_once_a_day(env):
    eng, mgr = await detail_setup(env)
    env.broker.error = BrokerError("timed out", transport=True)
    await mgr.sync_orders()
    assert not any("still open after" in m for m in logs(env.db))
    age_orders(env, 20)
    for _ in range(3):
        await mgr.sync_orders()
    assert sum("still open after 20 min" in m for m in logs(env.db)) == 1


async def test_a_cached_failure_does_not_count_as_another_answer(env):
    eng, mgr = await detail_setup(env)
    age_orders(env, 11)
    for want in ("working", "working", "failed"):       # one real answer, then the client repeats it
        env.broker.error = BrokerError("Server error (HTTP 404): [X] no order")
        await mgr.sync_orders()
        assert env.db.sleeve_orders("momentum", 1)[0]["status"] == want
        env.broker.error = BrokerError("get_order_detail: cached failure (negative cache active)")
        await mgr.sync_orders()
        assert env.db.sleeve_orders("momentum", 1)[0]["status"] == want
