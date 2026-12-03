import asyncio
import logging

from app.broker import market_data
from app.broker.errors import BrokerError
from app.broker.market_data import MarketDataMixin

MSG = ("get_stock_snapshot: 403 MARKET_DATA_NOT_SUBSCRIBED Insufficient permission, "
       "please subscribe to STOCK QUOTES")


class _B(MarketDataMixin):
    def __init__(self, err):
        self._snapshot_cache = {}
        self._snapshot_cache_ttl = 10
        self._snapshot_lock = None
        self.err = err
        self.calls = 0

    async def call(self, *a, **k):
        self.calls += 1
        raise BrokerError(self.err)


def _run(b):
    return asyncio.run(b._fetch_snapshots(["AAPL"]))


def test_blocks_then_resumes(monkeypatch, caplog):
    now = [1000.0]
    monkeypatch.setattr(market_data.time, "time", lambda: now[0])
    b = _B(MSG)
    with caplog.at_level(logging.WARNING):
        assert _run(b) == {}
        assert b.calls == 1
        now[0] += 30
        assert _run(b) == {}
        assert b.calls == 1
    assert sum("not subscribed" in r.getMessage() for r in caplog.records) == 1
    now[0] += 601
    assert _run(b) == {}
    assert b.calls == 2


def test_other_error_not_blocked():
    b = _B("get_stock_snapshot: timeout")
    _run(b)
    _run(b)
    assert b.calls == 2


def test_bare_insufficient_permission_does_not_block(monkeypatch):
    b = _B("get_stock_snapshot: 403 Insufficient permission")
    _run(b)
    _run(b)
    assert b.calls == 2
