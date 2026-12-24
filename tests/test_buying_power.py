"""Package A: buying power parsing, swing-bounded sizing, option level pause, honest messages."""
import asyncio
import dataclasses
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.broker import BrokerError
from app.engine.execution import ExecutionMixin
from app.engine.util import classify_order_error
from app.market import ET, set_test_time
from app.portfolio_parsing import parse_balance

LIVE = """=== Account Balance ===
Net Liquidation: 1118969.37
 --- USD ---
 Cash Balance: 604754.74
 Settled Cash: 604754.74
 Unsettled Cash: 0.00
 Buying Power: 140754.74
 Available Withdrawal:N/A
 Option Buying Power: 140754.74
"""


@pytest.fixture(autouse=True)
def _clock():
    yield
    from conftest import TEST_TIME_ET
    set_test_time(TEST_TIME_ET.astimezone(ET))


def _at(iso):
    set_test_time(datetime.fromisoformat(iso).astimezone(ET))


class Eng(ExecutionMixin):
    def __init__(self, n=3):
        self.s = SimpleNamespace(kill_max_consecutive_errors=n, broker_mode="webull")
        self.order_failures = 0
        self.kill_switch = False
        self.last_failure = None
        self.tripped = []
        self.alerts = []
        self.error_trip_cb = self.tripped.append
        self.db = SimpleNamespace(log=lambda level, msg, alert=False: self.alerts.append(alert))

    def _failed(self, kind, message):
        self.order_failures += 1
        self.last_failure = message


def _bp_eng(text):
    e = Eng()
    e.broker = SimpleNamespace(balance_text=AsyncMock(return_value=text))
    return e


def test_parse_live_balance():
    b = parse_balance(LIVE)
    assert b["option_buying_power"] == 140754.74
    assert b["settled_cash"] == 604754.74
    assert b["unsettled_cash"] == 0.0
    assert b["available_withdrawal"] is None
    assert b["buying_power"] == 140754.74


def test_option_buying_power_caps_option_kind():
    e = _bp_eng("Buying Power: 5000\nOption Buying Power: 300\n")
    assert asyncio.run(e._fresh_buying_power("option")) == 300
    assert asyncio.run(e._fresh_buying_power()) == 5000


def test_night_uses_withdrawable_or_unsettled():
    base = "Net Liquidation: 1\nBuying Power: 4555.66\nAvailable Withdrawal:{w}\nUnsettled Cash: {u}\n"
    _at("2026-11-19T22:00:00-05:00")
    assert asyncio.run(_bp_eng(base.format(w="N/A", u="4000.00"))._fresh_buying_power()) == pytest.approx(555.66)
    assert asyncio.run(_bp_eng(base.format(w="N/A", u="9000.00"))._fresh_buying_power()) == 0.0
    assert asyncio.run(_bp_eng(base.format(w="1200.50", u="4000.00"))._fresh_buying_power()) == 1200.50
    _at("2026-11-20T11:00:00-05:00")
    assert asyncio.run(_bp_eng(base.format(w="N/A", u="4000.00"))._fresh_buying_power()) == 4555.66


def _seed_sleeves(db, *, enabled_db=True):
    db.upsert_sleeve_state("momentum", cash=126463.11)
    db.upsert_sleeve_state("putwrite", cash=510032)
    db.set_sleeve_holding("putwrite", "QQQ261218P00580000", "option", -8, 1.0)
    db.upsert_sleeve_state("vaa", cash=250000)
    db.upsert_sleeve_state("swing", cash=0)


def test_sleeve_reserved_cash(test_engine):
    e, db = test_engine, test_engine.db
    _seed_sleeves(db)
    e.s = dataclasses.replace(e.s, sleeves_enabled=True)
    assert e._sleeve_reserved_cash() == pytest.approx(422495.11)
    db.add_sleeve_order("momentum", "SHY", "stock", "BUY", 100, 50.0, "c1", status="working")
    assert e._sleeve_reserved_cash() == pytest.approx(417495.11)
    e.s = dataclasses.replace(e.s, sleeves_enabled=False)
    assert e._sleeve_reserved_cash() == 0.0


async def test_swing_buying_power_subtracts_reserve(test_engine):
    e = test_engine
    _seed_sleeves(e.db)
    e.s = dataclasses.replace(e.s, sleeves_enabled=True, broker_mode="webull")
    e.broker = SimpleNamespace(balance_text=AsyncMock(return_value=LIVE))
    assert await e._swing_buying_power() == pytest.approx(-281740.37)


def test_classify_option_level_and_funds():
    assert classify_order_error(BrokerError(
        "[OPENAPI_OPTION_STRATEGY_LEVEL_CAN_NOT_MATCH_NEW] To enter a Long Calls option strategy...")) == "option_level"
    assert classify_order_error(BrokerError(
        "[OPENAPI_OPTION_BUYING_POWER_INSUFFICIENT_CASH] Insufficient options buying power")) == "funds"
    assert classify_order_error(BrokerError(
        "[OPENAPI_DAY_BUYING_POWER_INSUFFICIENT] Buying power insufficient")) == "funds"


def test_option_level_pauses_options_only_for_the_day():
    e = Eng(n=3)
    err = BrokerError("[OPENAPI_OPTION_STRATEGY_LEVEL_CAN_NOT_MATCH_NEW] To enter a Long Calls option strategy")
    for i in range(5):
        e._order_failed(err, f"o{i}", f"c{i}")
    assert e.order_failures == 0 and e.tripped == []
    assert e.option_open_blocked() is True
    assert e.order_send_blocked() is False
    assert e.alerts == [True, False, False, False, False]
    _at("2026-11-21T10:00:00-05:00")
    assert e.option_open_blocked() is False


async def _pending_buy(e, px, qty=100, sym="AAPL"):
    return e.db.add_proposal(None, dict(symbol=sym, side="BUY", quantity=qty, limit_price=px,
                                        confidence=0.5, rationale="t"), "pending", ref_price=px,
                             sl=round(px * 0.95, 2), tp=round(px * 1.1, 2))


async def test_equity_send_shrinks_to_swing_buying_power(test_engine, mock_broker, monkeypatch):
    e = test_engine
    e.s = dataclasses.replace(e.s, max_order_usd=1e9, max_order_qty=1000, max_position_usd=1e9,
                             max_risk_per_trade_usd=1e9, bracket_orders=False)
    e.risk.s = e.portfolio.s = e.s
    mock_broker.preview_order = AsyncMock(return_value="ok")
    mock_broker.place_order = AsyncMock(return_value="client_order_id: x")
    px = round(await mock_broker.last_price("AAPL"), 2)
    fit = int(10000.0 // px)
    monkeypatch.setattr(e, "_swing_buying_power", AsyncMock(return_value=10000.0))
    pid = await _pending_buy(e, px)
    row = await e.execute(pid, actor="user")
    assert row["status"] == "placed", row["reason"]
    assert row["quantity"] == fit
    assert mock_broker.place_order.await_args.args[2] == fit

    mock_broker.place_order.reset_mock()
    monkeypatch.setattr(e, "_swing_buying_power", AsyncMock(return_value=100.0))
    px2 = round(await mock_broker.last_price("MSFT"), 2)
    pid = await _pending_buy(e, px2, sym="MSFT")
    row = await e.execute(pid, actor="user")
    assert row["status"] == "rejected" and "buying power" in row["reason"]
    mock_broker.place_order.assert_not_awaited()
    assert e.order_failures == 0


async def test_option_send_shrinks_to_option_buying_power(test_engine, mock_broker, monkeypatch):
    e = test_engine
    mock_broker.preview_option_order = AsyncMock(return_value="ok")
    mock_broker.place_option_single_order = AsyncMock(return_value="client_order_id: x")
    sym = "AAPL261218C00150000"

    def mk():
        return e.db.add_proposal(None, dict(symbol=sym, side="BUY", quantity=5, limit_price=0.98,
                                            confidence=0.5, rationale="t"), "submitting",
                                 ref_price=0.98, option_type="CALL", strike_price=150.0,
                                 expiration_date="2026-12-18", position_intent="BUY_TO_OPEN")
    monkeypatch.setattr(e, "_swing_buying_power", AsyncMock(return_value=300.0))
    pid = mk()
    await e._send(pid, e.db.get_proposal(pid), "user", "w")
    assert e.db.get_proposal(pid)["status"] == "placed"
    assert mock_broker.place_option_single_order.await_args.args[2] == 3
    mock_broker.place_option_single_order.reset_mock()
    # 3 x $98 = $294 no longer fits 3: the $0.65/contract fee makes it 2
    monkeypatch.setattr(e, "_swing_buying_power", AsyncMock(return_value=294.0))
    pid = mk()
    await e._send(pid, e.db.get_proposal(pid), "user", "w")
    assert mock_broker.place_option_single_order.await_args.args[2] == 2
    mock_broker.place_option_single_order.reset_mock()
    monkeypatch.setattr(e, "_swing_buying_power", AsyncMock(return_value=50.0))
    pid = mk()
    await e._send(pid, e.db.get_proposal(pid), "user", "w")
    assert e.db.get_proposal(pid)["status"] == "rejected"
    mock_broker.place_option_single_order.assert_not_awaited()


async def test_on_proposal_honest_buying_power_message(test_engine, mock_broker, monkeypatch):
    e = test_engine
    monkeypatch.setattr(e, "_fresh_buying_power", AsyncMock(return_value=40.12))
    px = round(await mock_broker.last_price("AAPL"), 2)
    run = e.db.create_run("t")
    r = await e._on_proposal(run, dict(symbol="AAPL", side="BUY", quantity=4, limit_price=px,
                                       confidence=0.5, rationale="t"))
    assert r.startswith("REJECTED (buying power)") and "$40.12" in r
    # real caps problem with no buying power info: the old text stays
    e.s = dataclasses.replace(e.s, max_risk_per_trade_usd=1)
    monkeypatch.setattr(e, "_fresh_buying_power", AsyncMock(return_value=None))
    r = await e._on_proposal(run, dict(symbol="AAPL", side="BUY", quantity=4, limit_price=px,
                                       confidence=0.5, rationale="t"))
    assert "no capacity" in r


def test_expired_put_cash_is_reserved_again(test_engine):
    """2026-12-18: the put expired Friday, was booked Monday, and swing spent its cash on Sunday."""
    e, db = test_engine, test_engine.db
    db.upsert_sleeve_state("putwrite", cash=464000)
    db.set_sleeve_holding("putwrite", "QQQ261218P00580000", "option", -8, 1.0)
    e.s = dataclasses.replace(e.s, sleeves_enabled=True)
    for when, reserved in (("2026-12-18T15:59:00-05:00", 0.0), ("2026-12-18T16:00:00-05:00", 464000.0),
                           ("2026-12-20T20:15:00-05:00", 464000.0)):
        _at(when)
        assert e._sleeve_reserved_cash() == pytest.approx(reserved), when


def test_unsupported_overnight_ticker_does_not_block_the_session(test_engine):
    from app.broker import BrokerError
    e = test_engine
    _at("2026-11-19T22:00:00-05:00")
    e._order_failed(BrokerError("place_stock_order: Server error (HTTP 417): "
                                "[OPENAPI_OVERNIGHT_CANT_SUPPORT_TICKER] This symbol is not available for "
                                "overnight trading. Please update your Trading Hours"),
                    "#1526 BUY 21 ENTG @ 158.19", "c1")
    assert not e.order_send_blocked() and e.order_failures == 0
    assert e.overnight_refused("ENTG") and not e.overnight_refused("AAPL")
    _at("2026-12-31T22:00:00-05:00")
    assert not e.overnight_refused("ENTG")
