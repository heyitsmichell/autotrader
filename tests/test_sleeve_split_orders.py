"""Webull fractional rules: whole-share order plus an AMOUNT remainder; sells split whole / fractional."""
from __future__ import annotations

import pytest

from app.sleeves.strategies.rebalance import split_buy, split_sell
from tests.test_sleeve_fractional import RecBroker, build, e  # noqa: F401
from tests.test_sleeve_manager import env, seed_targets, logs  # noqa: F401


def test_split_buy_pure():
    assert split_buy(99.5, 50, 1.0, 5) == (1, 48.5)
    assert split_buy(99.5, 707, 1.0, 5) == (0, 99.5)
    assert split_buy(99.5, 97, 1.0, 5) == (1, None)


def test_split_sell_pure():
    assert split_sell(2.37, 50, 4) == (2, 0.37, False)
    assert split_sell(1.05, 50, 4, False) == (1, 0.0, False)
    assert split_sell(1.06, 50, 4, True) == (1, 0.06, True)


async def _buy(e, price, **kw):
    e.broker.prices = {"AAA": price}
    seed_targets(e.db, "momentum", {"AAA": 1.0}, cash=0.0)
    eng, mgr = build(e, **kw)
    n = await mgr._send_split_buy("momentum", "AAA", 99.5, price, "t")
    return n, e.broker.calls


async def test_buy_whole_plus_amount_market(e):
    n, c = await _buy(e, 50.0, sleeve_fractional_order_type="market")
    assert n == 2
    assert c[0]["qty"] == 1 and c[0]["order_type"] == "MARKET" and "entrust_type" not in c[0]
    assert c[1]["entrust_type"] == "AMOUNT" and 5 <= c[1]["total_cash_amount"] < 50
    assert c[1]["total_cash_amount"] == pytest.approx(48.5, abs=0.01)


async def test_buy_expensive_only_amount(e):
    n, c = await _buy(e, 707.0)
    assert len(c) == 1 and c[0]["entrust_type"] == "AMOUNT" and c[0]["total_cash_amount"] == 99.5


async def test_buy_remainder_below_min_skipped(e):
    n, c = await _buy(e, 97.0)
    assert len(c) == 1 and c[0]["qty"] == 1 and "entrust_type" not in c[0]


async def _sell(e, qty, full, price=50.0):
    e.broker.prices = {"AAA": price}
    seed_targets(e.db, "momentum", {"AAA": 1.0}, cash=0.0)
    e.db.set_sleeve_holding("momentum", "AAA", "stock", qty, price)
    eng, mgr = build(e, sleeve_fractional_order_type="market")
    await mgr._send_chunks("momentum", "AAA", "SELL", qty, price, "t", full_exit=full)
    return mgr, e.broker.calls


async def test_sell_split_whole_and_fraction(e):
    _, c = await _sell(e, 2.37, False)
    assert [x["qty"] for x in c] == [2, 0.37]
    assert all(x["order_type"] == "MARKET" for x in c)


async def test_trim_rest_below_min_skipped(e):
    _, c = await _sell(e, 1.05, False)
    assert [x["qty"] for x in c] == [1]


async def test_full_exit_small_rest_attempted(e):
    _, c = await _sell(e, 1.06, True)
    assert [x["qty"] for x in c] == [1, 0.06] and c[1]["order_type"] == "MARKET"


async def test_full_exit_rest_rejected_written_off_with_alert(e):
    from app.broker import BrokerError
    e.broker.__class__ = type("R", (RecBroker,), {"place_order": _rej})
    mgr, _ = await _sell(e, 0.06, True)
    assert e.db.sleeve_holdings("momentum") == []
    assert any("below Webull's $5 minimum" in m for m in logs(e.db))


async def _rej(self, sym, side, qty, px, coid, trading_session=None, **kw):
    from app.broker import BrokerError
    raise BrokerError("order value below minimum")


async def test_market_buy_unit_includes_buffer(e):
    e.broker.prices = {"AAA": 100.0}
    seed_targets(e.db, "momentum", {"AAA": 1.0}, cash=0.0)
    eng, mgr = build(e, sleeve_fractional_order_type="market", market_notional_buffer_pct=1.0,
                     max_order_usd=250.0)
    await mgr._send_chunks("momentum", "AAA", "BUY", 5, 100.0, "t")
    assert [x["qty"] for x in e.broker.calls] == [2, 2, 1]      # 2 x ~101.1 per piece fits 250


async def test_dash_symbol_sent_as_dot(e):
    from app.sleeves import data
    assert data.to_broker("BRK-B") == "BRK.B" and data.to_yahoo("BRK.B") == "BRK-B"
    e.broker.prices = {"BRK.B": 400.0}
    seed_targets(e.db, "momentum", {"BRK-B": 1.0}, cash=1000.0)
    eng, mgr = build(e)
    tg = await mgr._targets("momentum")
    assert tg == {"BRK.B": 1.0}
    await mgr._place_stock("momentum", "BRK.B", "BUY", 1, 400.0, "t")
    assert e.broker.calls[0]["sym"] == "BRK.B"
