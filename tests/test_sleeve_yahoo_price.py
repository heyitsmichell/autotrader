"""Yahoo price cache/batch in the sleeve valuation mixin."""
import asyncio
from types import SimpleNamespace

import pandas as pd

from app.broker.errors import BrokerError
from app.sleeves import data
from app.sleeves.valuation import ValuationMixin


class Mgr(ValuationMixin):
    def __init__(self, fb=True, broker=None):
        self.s = SimpleNamespace(sleeve_price_fallback_yahoo=fb)
        self.broker = broker or Broker()
        self.logs = []
        self.db = SimpleNamespace(log=lambda *a, **k: self.logs.append(a))


class Broker:
    def __init__(self):
        self.n = 0

    async def last_price(self, sym):
        self.n += 1
        raise BrokerError("MARKET_DATA_NOT_SUBSCRIBED")


def fake(monkeypatch, missing=()):
    calls = []

    def lp(syms, at=None):
        calls.append((list(syms), "5d"))
        return {s: 10.0 + i for i, s in enumerate(syms) if s not in missing}
    monkeypatch.setattr(data, "last_prices", lp)
    return calls


def test_many_symbols_one_download_then_cached(monkeypatch):
    calls = fake(monkeypatch)
    m = Mgr()
    snap = {"last": {}}
    asyncio.run(m._prefetch_prices(["A", "B", "C"], snap))
    assert len(calls) == 1 and calls[0][1] == "5d"
    for s in "ABC":
        assert asyncio.run(m._price(s, snap)) is not None
    assert len(calls) == 1
    snap2 = {"last": {}}
    assert asyncio.run(m._price("A", snap2)) is not None
    assert len(calls) == 1


def test_failure_negative_cached(monkeypatch):
    calls = fake(monkeypatch, missing={"X"})
    m = Mgr()
    assert asyncio.run(m._yahoo_price("X")) is None
    assert asyncio.run(m._yahoo_price("X")) is None
    assert len(calls) == 1


def test_broker_skipped_after_failure(monkeypatch):
    fake(monkeypatch)
    m = Mgr()
    for _ in range(3):
        asyncio.run(m._price("A", {"last": {}}))
    assert m.broker.n == 1


def test_flag_off_never_calls_yahoo(monkeypatch):
    calls = fake(monkeypatch)
    m = Mgr(fb=False)
    snap = {"last": {}}
    asyncio.run(m._prefetch_prices(["A"], snap))
    assert asyncio.run(m._price("A", snap)) is None
    assert calls == []


# ---- real data.last_prices with a patched yf.download -------------------------------------
from datetime import datetime  # noqa: E402
from zoneinfo import ZoneInfo  # noqa: E402

from app import market  # noqa: E402

ET = ZoneInfo("America/New_York")


def _yf(monkeypatch, frame):
    import yfinance as yf
    calls = []

    def dl(syms, **kw):
        calls.append((list(syms), kw))
        return frame
    monkeypatch.setattr(yf, "download", dl)
    return calls


def _multi(rows):
    idx = pd.to_datetime([d for d, _ in rows])
    cols = pd.MultiIndex.from_tuples([("Close", "AAPL")])
    return pd.DataFrame([[v] for _, v in rows], index=idx, columns=cols)


def test_intraday_uses_today_bar(monkeypatch):
    market.set_test_time(datetime(2026, 12, 1, 10, 30, tzinfo=ET))     # Tuesday 10:30
    _yf(monkeypatch, _multi([("2026-11-30", 100.0), ("2026-12-01", 105.0)]))
    assert asyncio.run(Mgr()._price("AAPL", {"last": {}})) == 105.0


def test_intraday_yesterday_only_is_none(monkeypatch):
    market.set_test_time(datetime(2026, 12, 1, 10, 30, tzinfo=ET))
    _yf(monkeypatch, _multi([("2026-11-27", 99.0), ("2026-11-30", 100.0)]))
    assert asyncio.run(Mgr()._price("AAPL", {"last": {}})) is None


def test_single_level_columns(monkeypatch):
    market.set_test_time(datetime(2026, 12, 1, 10, 30, tzinfo=ET))
    df = pd.DataFrame({"Close": [100.0, 105.0]}, index=pd.to_datetime(["2026-11-30", "2026-12-01"]))
    _yf(monkeypatch, df)
    assert data.last_prices(["aapl"]) == {"AAPL": 105.0}


def test_after_close_yesterday_row_returned(monkeypatch):
    market.set_test_time(datetime(2026, 12, 1, 17, 0, tzinfo=ET))
    _yf(monkeypatch, _multi([("2026-11-27", 99.0), ("2026-11-30", 100.0)]))
    assert data.last_prices(["AAPL"]) == {"AAPL": 100.0}


async def test_rebalance_step_one_forced_prefetch(tmp_path, monkeypatch):
    import time
    from tests.test_sleeve_manager import FakeBroker, FakeEngine, SleeveManager, make_settings, seed_targets, at
    from app.db import DB
    from app.market import set_test_time
    at("2026-12-01", "11:00")
    db = DB(tmp_path / "t.db", "mock", None, None)
    try:
        broker = FakeBroker()                     # no prices: broker gives nothing
        eng = FakeEngine(make_settings(sleeve_momentum_enabled=True, sleeve_price_fallback_yahoo=True,
                                       sleeve_min_trade_usd=5.0), db, broker)
        mgr = SleeveManager(eng)
        seed_targets(db, "momentum", {"A": 0.5, "B": 0.5}, cash=1000.0)
        db.set_sleeve_holding("momentum", "C", "stock", 2, 10.0)
        stamp = time.monotonic()
        mgr._yahoo_cache = {s: (10.0, stamp) for s in "ABC"}     # fresh but stale-priced
        calls = []

        def lp(syms, at=None):
            calls.append(set(syms))
            return {s: 20.0 for s in syms}
        monkeypatch.setattr(data, "last_prices", lp)
        snap = {"last": {}, "raw_qty": {}, "options": {}, "net_liq": None, "cash": None,
                "mv_px": {}, "stale": False}
        await mgr._rebalance_step("momentum", {"momentum": {"equity": 1020.0}}, snap)
        assert calls == [{"A", "B", "C"}]
        assert snap["last"]["A"] == 20.0
        assert broker.placed and all(abs(o["px"] - 20.0) < 0.1 for o in broker.placed)
    finally:
        set_test_time(None)
        db.close()


def test_download_flags(monkeypatch):
    seen = {}

    def dl(*a, **k):
        seen.update(k)
        return pd.DataFrame()
    import yfinance
    monkeypatch.setattr(yfinance, "download", dl)
    data.last_prices(["BRK.B"])
    assert seen["auto_adjust"] is False and seen["ignore_tz"] is True


def test_force_ignores_positive_cache(monkeypatch):
    calls = fake(monkeypatch)
    m = Mgr()
    asyncio.run(m._yahoo_prices(["A"]))
    asyncio.run(m._yahoo_prices(["A"]))
    assert len(calls) == 1
    asyncio.run(m._yahoo_prices(["a"], force=True))
    assert len(calls) == 2


def test_fallback_off_broker_called_every_price(monkeypatch):
    fake(monkeypatch)
    m = Mgr(fb=False)
    for _ in range(3):
        asyncio.run(m._price("A", {"last": {}}))
    assert m.broker.n == 3
