"""Fractional sleeve orders: pure helpers and SleeveManager with a recording fake broker."""
from __future__ import annotations

import pytest

from app.broker import BrokerError
from app.sleeves.strategies.rebalance import chunks_usd, diff, frac_chunks
from tests.test_sleeve_manager import FakeBroker, env, seed_targets, logs  # noqa: F401


# ---------------------------------------------------------------- pure
def test_diff_fractional_buys():
    out = diff({}, {"AAA": .5, "BBB": .5}, 1000, {"AAA": 707, "BBB": 50}, 5, fractional=True, decimals=4)
    assert out == [("AAA", "BUY", 0.7072), ("BBB", "BUY", 10.0)]


def test_diff_whole_shares_default():
    out = diff({}, {"AAA": .5, "BBB": .5}, 1000, {"AAA": 707, "BBB": 50}, 5, fractional=False)
    assert out == [("BBB", "BUY", 10)]


def test_diff_fractional_full_sell_of_dropped_symbol():
    out = diff({"CCC": 0.3712}, {"AAA": 1.0}, 100, {"CCC": 100, "AAA": 50}, 5, fractional=True)
    assert out == [("CCC", "SELL", 0.3712), ("AAA", "BUY", 2.0)]


def test_diff_whole_only():
    out = diff({}, {"AAA": .5, "BBB": .5}, 1000, {"AAA": 707, "BBB": 50}, 5, fractional=True,
               decimals=4, whole_only=frozenset({"AAA"}))
    assert out == [("BBB", "BUY", 10.0)]


def test_diff_min_trade_on_small_top_up():
    args = ({"AAA": 0.70}, {"AAA": 1.0}, 707 * 0.7072, {"AAA": 707})
    assert diff(*args, 5, fractional=True) == [("AAA", "BUY", 0.0072)]
    assert diff(*args, 10, fractional=True) == []


def test_chunk_helpers():
    assert frac_chunks(1.37, 300, 150, 0, 4) == [0.5, 0.5, 0.37]
    assert frac_chunks(0.37, 300, 0, 0, 4) == [0.37]
    assert frac_chunks(1, 300, 0.01, 0, 4) == []
    assert chunks_usd(250, 100) == [83.33, 83.33, 83.34]
    assert chunks_usd(99.999, 0) == [99.99]


# ---------------------------------------------------------------- manager
class RecBroker(FakeBroker):
    def __init__(self):
        super().__init__()
        self.calls = []
        self.fail_amount: dict[str, str] = {}

    async def place_order(self, sym, side, qty, px, coid, trading_session=None, **kw):
        if kw.get("entrust_type") == "AMOUNT" and sym in self.fail_amount:
            raise BrokerError(self.fail_amount[sym])
        self.calls.append(dict(sym=sym, side=side, qty=qty, px=px, coid=coid, session=trading_session, **kw))


@pytest.fixture
def e(env):
    env.broker.__class__ = RecBroker
    env.broker.calls, env.broker.fail_amount = [], {}
    return env


def build(e, **kw):
    kw.setdefault("sleeve_momentum_enabled", True)
    kw.setdefault("sleeve_fractional", True)
    kw.setdefault("sleeve_min_trade_usd", 5.0)
    return e.build(**kw)


async def test_fractional_buys_use_amount(e):
    e.broker.prices = {"AAA": 707.0, "BBB": 50.0}
    seed_targets(e.db, "momentum", {"AAA": .5, "BBB": .5}, cash=1000.0)
    eng, mgr = build(e)
    await mgr.tick()
    assert mgr.last_error is None
    c = e.broker.calls
    amts = [x for x in c if x.get("entrust_type") == "AMOUNT"]
    assert {x["sym"] for x in amts} == {"AAA", "BBB"} and all(x["side"] == "BUY" for x in c)
    assert all(5 <= x["total_cash_amount"] and x["session"] == "CORE" for x in amts)
    assert all(x["total_cash_amount"] < {"AAA": 707, "BBB": 50}[x["sym"]] for x in amts)   # Webull: below one share
    assert sum(x["total_cash_amount"] for x in amts) + sum(x["qty"] * x["px"] for x in c if x not in amts) <= 995.0
    row = next(o for o in e.db.sleeve_orders("momentum", 10) if o["symbol"] == "AAA")
    assert row["meta_json"] and "AMOUNT" in row["meta_json"]
    aaa = next(x for x in amts if x["sym"] == "AAA")
    e.broker.fill(aaa["coid"], 0.7029, 707.0)
    await mgr.sync_orders()
    h = {x["symbol"]: x for x in e.db.sleeve_holdings("momentum")}
    assert h["AAA"]["qty"] == pytest.approx(0.7029)
    assert e.db.sleeve_state("momentum")["cash"] == pytest.approx(1000 - 0.7029 * 707, abs=0.01)


async def test_fractional_sell_exact_qty(e):
    e.broker.prices = {"AAA": 100.0, "BBB": 50.0}
    e.broker.qty = {"AAA": 0.3712}
    seed_targets(e.db, "momentum", {"BBB": 1.0}, cash=0.0)
    e.db.set_sleeve_holding("momentum", "AAA", "stock", 0.3712, 100.0)
    eng, mgr = build(e)
    await mgr.tick()
    c = e.broker.calls
    assert len(c) == 1 and c[0]["side"] == "SELL" and c[0]["qty"] == 0.3712
    assert "entrust_type" not in c[0]
    assert e.db.sleeve_holdings("momentum") == []


async def test_fractional_sell_chunks_by_max_order_usd(e):
    e.broker.prices = {"AAA": 300.0, "BBB": 50.0}
    e.broker.qty = {"AAA": 1.37}
    seed_targets(e.db, "momentum", {"BBB": 1.0}, cash=0.0)
    e.db.set_sleeve_holding("momentum", "AAA", "stock", 1.37, 300.0)
    eng, mgr = build(e, max_order_usd=150.0)
    await mgr.tick()
    assert [x["qty"] for x in e.broker.calls if x["side"] == "SELL"] == [1.0, 0.37]


async def test_fractional_rejection_falls_back_to_whole_only(e):
    e.broker.prices = {"AAA": 707.0, "BBB": 50.0}
    e.broker.fail_amount = {"AAA": "fractional trading not supported"}
    seed_targets(e.db, "momentum", {"AAA": .5, "BBB": .5}, cash=1000.0)
    eng, mgr = build(e)
    await mgr.tick()
    assert e.db.get_kv("sleeve_whole_only:momentum") == ["AAA"]
    assert any("refuses fractional" in m for m in logs(e.db))
    assert diff({}, {"AAA": .5, "BBB": .5}, 1000, {"AAA": 707, "BBB": 50}, 5, fractional=True,
                whole_only=frozenset(e.db.get_kv("sleeve_whole_only:momentum"))) == [("BBB", "BUY", 10.0)]


async def test_non_fractional_call_has_no_extra_kwargs(e):
    e.broker.prices = {"BBB": 50.0}
    seed_targets(e.db, "momentum", {"BBB": 1.0}, cash=1000.0)
    eng, mgr = build(e, sleeve_fractional=False)
    await mgr.tick()
    assert e.broker.calls and all("entrust_type" not in x and "order_type" not in x for x in e.broker.calls)


# ---------------------------------------------------------------- review fixes
def test_frac_chunks_never_exceed_held():
    out = frac_chunks(0.14057, 707, 250, 50, 4)
    assert sum(out) <= 0.14057 + 1e-12 and 0.0001 not in out


def test_chunks_usd_even_split():
    out = chunks_usd(251, 250)
    assert len(out) == 2 and abs(out[0] - out[1]) <= 0.02 and abs(sum(out) - 251) < 1e-6


def test_diff_dust_dropped_symbol_not_sold():
    assert diff({"CCC": 0.00007}, {"AAA": 1.0}, 100, {"CCC": 100, "AAA": 50}, 5, fractional=True)         == [("AAA", "BUY", 2.0)]


async def test_dust_dropped_symbol_cleaned_and_buys_proceed(e):
    e.broker.prices = {"CCC": 100.0, "BBB": 50.0}
    seed_targets(e.db, "momentum", {"BBB": 1.0}, cash=1000.0)
    e.db.set_sleeve_holding("momentum", "CCC", "stock", 0.00007, 100.0)
    eng, mgr = build(e)
    await mgr.tick()
    assert not any(x["side"] == "SELL" for x in e.broker.calls)
    assert {x["sym"] for x in e.broker.calls} == {"BBB"}
    assert all(h["symbol"] != "CCC" for h in e.db.sleeve_holdings("momentum"))


async def test_ordinary_amount_rejection_not_whole_only(e):
    e.broker.prices = {"AAA": 707.0, "BBB": 50.0}
    e.broker.fail_amount = {"AAA": "order amount below minimum"}
    seed_targets(e.db, "momentum", {"AAA": .5, "BBB": .5}, cash=1000.0)
    eng, mgr = build(e)
    await mgr.tick()
    assert not e.db.get_kv("sleeve_whole_only:momentum")


async def test_fractional_pass_not_counted_when_nothing_sent(e):
    class BP(RecBroker):
        n = 0

        async def balance_text(self):
            BP.n += 1
            return "Buying Power: 10" if BP.n == 1 else "Buying Power: 0.5"
    e.broker.__class__ = BP
    e.broker.prices = {"BBB": 50.0}
    seed_targets(e.db, "momentum", {"BBB": 1.0}, cash=1000.0)
    eng, mgr = build(e, broker_mode="webull")
    await mgr.tick()
    assert e.broker.calls == []
    meta = __import__("json").loads(e.db.sleeve_state("momentum")["meta_json"])
    assert meta.get("passes", 0) == 0
    assert any("buying power" in m for m in logs(e.db))


async def test_market_setting_sends_whole_share_sell_as_market(e):
    e.broker.prices = {"BBB": 50.0}
    e.broker.qty = {"AAA": 2}
    seed_targets(e.db, "momentum", {"BBB": 1.0}, cash=0.0)
    e.db.set_sleeve_holding("momentum", "AAA", "stock", 2, 100.0)
    e.broker.prices["AAA"] = 100.0
    eng, mgr = build(e, sleeve_fractional_order_type="market")
    await mgr.tick()
    sells = [x for x in e.broker.calls if x["side"] == "SELL"]
    assert sells and all(x.get("order_type") == "MARKET" and "entrust_type" not in x for x in sells)


async def test_fractional_message_without_unsupported_wording_not_whole_only(e):
    e.broker.prices = {"AAA": 707.0}
    e.broker.fail_amount = {"AAA": "fractional order amount invalid"}
    seed_targets(e.db, "momentum", {"AAA": 1.0}, cash=1000.0)
    eng, mgr = build(e)
    await mgr.tick()
    assert not e.db.get_kv("sleeve_whole_only:momentum")
    assert any("rejected" in m for m in logs(e.db))


async def test_immediate_sell_reject_does_not_block_buys(e):
    class RejSell(RecBroker):
        async def place_order(self, sym, side, qty, px, coid, trading_session=None, **kw):
            if side == "SELL":
                raise BrokerError("order refused")
            return await super().place_order(sym, side, qty, px, coid, trading_session, **kw)
    e.broker.__class__ = RejSell
    e.broker.calls, e.broker.fail_amount = [], {}
    e.broker.prices = {"AAA": 100.0, "BBB": 50.0}
    seed_targets(e.db, "momentum", {"BBB": 1.0}, cash=0.0)
    e.db.set_sleeve_holding("momentum", "AAA", "stock", 2, 100.0)
    eng, mgr = build(e)
    sent = await mgr._send_chunks("momentum", "AAA", "SELL", 2, 100.0, "t", full_exit=True)
    assert sent == 0


async def test_async_rejected_subminimum_sell_remainder_written_off(e):
    e.broker.prices = {"AAA": 50.0}
    seed_targets(e.db, "momentum", {"AAA": 1.0}, cash=0.0)
    eng, mgr = build(e)
    e.db.set_sleeve_holding("momentum", "AAA", "stock", 0.0, 50.0)
    oid = e.db.add_sleeve_order("momentum", "AAA", "stock", "SELL", 0.05, 50.0, "c1", status="working")
    row = e.db.sleeve_orders("momentum", 5)[0]
    mgr._finish(row, "rejected", "broker status REJECTED")
    assert not any(h["symbol"] == "AAA" and h["qty"] > 0 for h in e.db.sleeve_holdings("momentum"))
    assert any("below Webull's $5 minimum" in m for m in logs(e.db))
    # a normal-size rejected sell is still restored
    e.db.add_sleeve_order("momentum", "AAA", "stock", "SELL", 0.5, 50.0, "c2", status="working")
    mgr._finish(e.db.sleeve_orders("momentum", 1)[0], "rejected", "x")
    assert {h["symbol"]: h["qty"] for h in e.db.sleeve_holdings("momentum")}["AAA"] == pytest.approx(0.5)
