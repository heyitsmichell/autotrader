"""scripts/live_fractional_check.py with a fake broker (no network, no real orders)."""
import importlib.util
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from app import market
from app.broker.errors import BrokerError

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("live_fractional_check", ROOT / "scripts" / "live_fractional_check.py")
lfc = importlib.util.module_from_spec(spec)
sys.modules["live_fractional_check"] = lfc
spec.loader.exec_module(lfc)

ET = ZoneInfo("America/New_York")
ACCOUNTS = "1. ID: ACC1 Class: INDIVIDUAL_MARGIN\n"


class FakeBroker:
    def __init__(self, settings, accounts=ACCOUNTS, buy_error=None, bp=1000.0):
        self.bp = bp
        self.settings = settings
        self.calls = []
        self.accounts = accounts
        self.buy_error = buy_error
        self.positions_seq = [0.0, 0.0531, 0.0]
        self.pos_calls = 0
        self.orders = {}
        self.stopped = False
        self.cancelled = []

    async def start(self, timeout=90):
        pass

    async def stop(self):
        self.stopped = True

    async def call(self, name, **kw):
        assert name == "get_account_list"
        return self.accounts

    async def account_id(self):
        return "ACC1"

    async def balance_text(self):
        return (f"Total Cash Balance: {self.bp:.2f}\nBuying Power: {self.bp:.2f}\n"
                "Net Liquidation: 1000.00\n")

    async def positions_raw(self, fresh=False):
        i = min(self.pos_calls, len(self.positions_seq) - 1)
        self.pos_calls += 1
        return {"AAPL": self.positions_seq[i]}

    async def last_price(self, sym):
        return 200.0

    async def get_snapshot(self, sym):
        return {"price": 200.0}

    async def place_order(self, *a, **kw):
        self.calls.append((a, kw))
        if self.buy_error and a[1] == "BUY":
            raise BrokerError(self.buy_error)
        self.orders[a[4]] = a[1]
        return "Order placed"

    async def order_history_text(self):
        out = ""
        for coid, side in self.orders.items():
            out += (f"Client Order ID: {coid}\n  Client Order ID: {coid}\n  Symbol: AAPL\n  Side: {side}\n"
                    f"  Status: FILLED\n  Filled Quantity: 0.0531\n  Average Fill Price: 200.1\n")
        return out

    async def open_orders_text(self):
        return "No data"

    async def cancel_order(self, coid):
        self.cancelled.append(coid)
        return "cancelled"


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("BROKER_MODE", "webull")
    monkeypatch.setenv("WEBULL_ENVIRONMENT", "prod")
    monkeypatch.setenv("WEBULL_ACCOUNT_ID", "")
    monkeypatch.setenv("MAX_ORDER_USD", "250")
    monkeypatch.setattr(lfc, "DATA_DIR", tmp_path)
    monkeypatch.setattr(lfc, "_sleep", lambda s: None)
    market.set_test_time(datetime(2026, 12, 1, 11, 0, tzinfo=ET))     # Tuesday, regular session
    yield
    market.set_test_time(None)


def run(argv, answers=(), **fb_kw):
    box = {}

    def factory(s):
        box["b"] = FakeBroker(s, **fb_kw)
        return box["b"]
    it = iter(answers)
    code = lfc.main(argv, input_fn=lambda prompt="": next(it), broker_factory=factory)
    return code, box.get("b")


def test_amount_over_20_refused(capsys):
    code, b = run(["--amount", "25", "--send"])
    assert code == 2 and b is None
    assert "max $20" in capsys.readouterr().out


def test_uat_refused_without_flag(monkeypatch):
    monkeypatch.setenv("WEBULL_ENVIRONMENT", "uat")
    code, b = run(["--amount", "10"])
    assert code == 2 and b is None
    code, b = run(["--amount", "10", "--allow-uat"])
    assert code == 0


def test_saturday_send_refused(capsys):
    market.set_test_time(datetime(2026, 12, 5, 11, 0, tzinfo=ET))
    code, b = run(["--amount", "10", "--send"])
    assert code == 2 and b is None
    assert "CORE" in capsys.readouterr().out


def test_saturday_dry_run_reads_only(capsys):
    market.set_test_time(datetime(2026, 12, 5, 11, 0, tzinfo=ET))
    code, b = run(["--amount", "10"])
    assert code == 0 and b.calls == []
    assert "this dry run only reads" in capsys.readouterr().out


def test_mock_mode_and_small_amount_and_max_order_refused(monkeypatch):
    assert run(["--amount", "0.5"])[0] == 2
    monkeypatch.setenv("MAX_ORDER_USD", "5")
    assert run(["--amount", "10"])[0] == 2
    monkeypatch.setenv("MAX_ORDER_USD", "250")
    monkeypatch.setenv("BROKER_MODE", "mock")
    assert run(["--amount", "10"])[0] == 2


def test_two_accounts_without_id_refused(capsys):
    two = ACCOUNTS + "2. ID: ACC2 Class: INDIVIDUAL_CASH\n"
    code, b = run(["--amount", "10", "--send"], accounts=two)
    assert code == 2 and b.calls == []
    assert "ACC2" in capsys.readouterr().out


def test_dry_run_places_nothing(capsys):
    code, b = run(["--amount", "10"])
    assert code == 0 and b.calls == [] and b.stopped
    assert "--send" in capsys.readouterr().out


def test_wrong_confirmation_aborts():
    code, b = run(["--amount", "10", "--send"], answers=["yes"])
    assert code == 1 and b.calls == []


def test_full_flow(capsys):
    code, b = run(["--amount", "10", "--send"], answers=["BUY $10 AAPL LIVE", "SELL 0.0531 AAPL LIVE"])
    out = capsys.readouterr().out
    assert code == 0
    (a1, k1), (a2, k2) = b.calls
    assert a1[1] == "BUY" and k1["entrust_type"] == "AMOUNT" and k1["total_cash_amount"] == 10.0
    assert k1["trading_session"] == "CORE" and k1["order_type"] == "LIMIT"
    assert a2[1] == "SELL" and a2[2] == 0.0531 and "entrust_type" not in k2 and "total_cash_amount" not in k2
    assert "SLEEVE_FRACTIONAL=true" in out and "SLEEVE_FRACTIONAL_DECIMALS=4" in out
    assert "WEBULL_ACCOUNT_ID=ACC1" in out
    assert list(lfc.DATA_DIR.glob("live_fractional_check_*.json"))


def test_buy_rejected(capsys):
    code, b = run(["--amount", "10", "--send"], answers=["BUY $10 AAPL LIVE"], buy_error="fractional not supported")
    out = capsys.readouterr().out
    assert code == 1
    assert len(b.calls) == 1 and b.calls[0][0][1] == "BUY"
    assert "SLEEVE_FRACTIONAL=false" in out and "--buy-type market" in out


def _patched_run(monkeypatch, **flags):
    orig = FakeBroker.order_history_text

    async def hist(self):
        out = ""
        for coid, side in self.orders.items():
            if side == "SELL" and flags.get("sell_dead"):
                out += f"Client Order ID: {coid}\n  Client Order ID: {coid}\n  Symbol: AAPL\n  Side: SELL\n  Status: REJECTED\n"
            elif side == "BUY" and flags.get("no_qty"):
                out += f"Client Order ID: {coid}\n  Client Order ID: {coid}\n  Symbol: AAPL\n  Side: BUY\n  Status: FILLED\n"
            else:
                out += (f"Client Order ID: {coid}\n  Client Order ID: {coid}\n  Symbol: AAPL\n  Side: {side}\n  Status: FILLED\n"
                        f"  Filled Quantity: 0.0531\n  Average Fill Price: 200.1\n")
        return out
    monkeypatch.setattr(FakeBroker, "order_history_text", hist)
    return orig


ANS = ["BUY $10 AAPL LIVE", "SELL 0.0531 AAPL LIVE"]


def test_sell_rejected_means_false(monkeypatch, capsys):
    _patched_run(monkeypatch, sell_dead=True)
    code, b = run(["--amount", "10", "--send"], answers=ANS)
    out = capsys.readouterr().out
    assert code == 1
    assert "SLEEVE_FRACTIONAL=false" in out and "Decimal-quantity SELL filled: no" in out


def test_history_without_filled_qty_means_false(monkeypatch, capsys):
    _patched_run(monkeypatch, no_qty=True)
    code, b = run(["--amount", "10", "--send"], answers=ANS)
    out = capsys.readouterr().out
    assert "SLEEVE_FRACTIONAL=false" in out
    assert "Order history reports filled qty/price for AMOUNT orders: no" in out


def test_amount_nan_refused():
    code, b = run(["--amount", "nan"])
    assert code == 2 and b is None


def test_sell_type_market_recommends_market(capsys):
    code, b = run(["--amount", "10", "--send", "--sell-type", "market"], answers=ANS)
    out = capsys.readouterr().out
    assert code == 0 and "SLEEVE_FRACTIONAL_ORDER_TYPE=market" in out


def test_no_data_subscription_falls_back_to_yahoo(monkeypatch, capsys):
    async def lp(self, sym):
        raise BrokerError("MARKET_DATA_NOT_SUBSCRIBED")

    async def snap(self, sym):
        raise BrokerError("MARKET_DATA_NOT_SUBSCRIBED")
    monkeypatch.setattr(FakeBroker, "last_price", lp)
    monkeypatch.setattr(FakeBroker, "get_snapshot", snap)
    monkeypatch.setattr(lfc, "_yahoo_last", lambda sym: 201.0)
    code, b = run(["--amount", "10", "--send"], answers=ANS)
    out = capsys.readouterr().out
    assert code == 0
    assert "Broker price: NO (MARKET_DATA_NOT_SUBSCRIBED) - using Yahoo $201.00" in out
    assert "SLEEVE_PRICE_FALLBACK_YAHOO=true" in out
    assert b.calls[0][0][3] == round(201.0 * 1.005, 2)


def test_price_source_broker_without_price_exits_1(monkeypatch):
    async def lp(self, sym):
        return None
    monkeypatch.setattr(FakeBroker, "last_price", lp)
    monkeypatch.setattr(FakeBroker, "get_snapshot", lambda self, sym: _none())
    monkeypatch.setattr(lfc, "_yahoo_last", lambda sym: 201.0)
    code, b = run(["--amount", "10", "--price-source", "broker"])
    assert code == 1 and b.calls == []


async def _none():
    return None


def test_real_yahoo_last_uses_today_row(monkeypatch):
    import pandas as pd
    import yfinance as yf
    idx = pd.to_datetime(["2026-11-30", "2026-12-01"])
    df = pd.DataFrame([[100.0], [105.0]], index=idx, columns=pd.MultiIndex.from_tuples([("Close", "AAPL")]))
    monkeypatch.setattr(yf, "download", lambda syms, **kw: df)
    market.set_test_time(datetime(2026, 12, 1, 10, 30, tzinfo=ET))
    assert lfc._yahoo_last("AAPL") == 105.0


def test_no_broker_price_recommends_market(monkeypatch, capsys):
    async def lp(self, sym):
        raise BrokerError("MARKET_DATA_NOT_SUBSCRIBED")

    async def snap(self, sym):
        raise BrokerError("MARKET_DATA_NOT_SUBSCRIBED")
    monkeypatch.setattr(FakeBroker, "last_price", lp)
    monkeypatch.setattr(FakeBroker, "get_snapshot", snap)
    monkeypatch.setattr(lfc, "_yahoo_last", lambda sym: 201.0)
    code, b = run(["--amount", "10", "--send"], answers=ANS)
    assert "SLEEVE_FRACTIONAL_ORDER_TYPE=market" in capsys.readouterr().out


def test_send_refused_when_buying_power_below_amount(capsys):
    code, b = run(["--amount", "10", "--send"], bp=4.0)
    out = capsys.readouterr().out
    assert code == 2 and b.calls == []
    assert "buying power" in out and "4.00" in out
