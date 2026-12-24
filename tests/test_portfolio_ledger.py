import time
import pytest
from app.portfolio import Portfolio
from app.broker import BrokerError

def _order(coid, side, status, price, filled_at, sym="ADI"):
    return (f"Client Order ID: {coid}\n  Client Order ID: {coid}\n  Symbol: {sym}\n  Side: {side}\n"
            f"  Status: {status}\n  Total Quantity: 1\n  Filled Quantity: 1\n"
            f"  Average Fill Price: {price}\n  Filled Time: {filled_at}\n")


class _B:
    def __init__(self, hist, held=0.0):
        self.hist, self.held = hist, held

    async def open_orders_text(self):
        return ""

    async def order_history_text(self):
        return self.hist

    async def positions(self):
        return {"ADI": self.held}

    async def bars(self, *a, **k):
        return []


def _mk_trade(db, coid, entry, entry_time, stop=308.36):
    p = {"symbol": "ADI", "side": "BUY", "quantity": 1, "limit_price": entry,
         "stop_price": stop, "target_price": 355.0}
    pid = db.add_proposal(None, p, "placed", client_order_id=coid)
    db.add_trade_entry(pid, p)
    db.update_trade_fill(pid, entry, entry_time, 1, 0.0, 0.0)
    return pid


def _setup(db, sl_status="filled"):
    p1 = _mk_trade(db, "e1", 348.0, "2026-11-24T13:00:00Z")
    r1 = db.add_protective(None, "ADI", "sl", "s1", 1, 348.45, "filled", "re-placed")
    p2 = _mk_trade(db, "e2", 331.52, "2026-11-24T14:31:44Z")
    r2 = db.add_protective(p2, "ADI", "sl", "s2", 1, 308.36, sl_status, "own stop")
    return p1, p2


HIST = (_order("s1", "SELL", "FILLED", 328.0, "2026-11-24T14:30:00Z")
        + _order("s2", "SELL", "FILLED", 308.24, "2026-11-24T16:01:10Z"))


@pytest.mark.asyncio
async def test_two_sequential_trades_second_uses_own_stop(test_settings, test_db):
    p1, p2 = _setup(test_db)
    test_db.update_trade_exit(p1, 328.0, "2026-11-24T14:30:00Z", "stop")   # first already closed
    pf = Portfolio(test_settings, test_db, _B(HIST))
    assert await pf.track_trade_fills() == 1
    t = test_db.get_trade(p2)
    assert t["exit_fill_price"] == 308.24
    assert t["exit_reason"] == "stop"
    assert round(t["realized_pnl"], 2) == -23.28


@pytest.mark.asyncio
async def test_fallback_newest_sell_after_entry(test_settings, test_db):
    _, p2 = _setup(test_db, sl_status="cancelled")      # own row not 'filled': no protective link
    p1 = test_db.get_trade(p2)
    test_db.update_trade_exit(1 if False else _first(test_db), 328.0, "x", "stop")
    pf = Portfolio(test_settings, test_db, _B(HIST))
    await pf.track_trade_fills()
    t = test_db.get_trade(p2)
    assert t["exit_fill_price"] == 308.24        # newest after entry; not the 09:30 fill
    assert t["exit_reason"] == "stop"            # s2 is its own protective row


def _first(db):
    return min(t["proposal_id"] for t in db.open_trades())


@pytest.mark.asyncio
async def test_sell_before_entry_is_ignored(test_settings, test_db):
    p1 = _mk_trade(test_db, "e1", 331.52, "2026-11-24T14:31:44Z")
    hist = _order("old", "SELL", "FILLED", 328.0, "2026-11-24T14:30:00Z")
    pf = Portfolio(test_settings, test_db, _B(hist))
    assert await pf.track_trade_fills() == 0
    assert test_db.get_trade(p1)["exit_fill_price"] is None


@pytest.mark.asyncio
async def test_manual_when_no_protective_row(test_settings, test_db):
    p1 = _mk_trade(test_db, "e1", 331.52, "2026-11-24T14:31:44Z")
    hist = _order("m1", "SELL", "FILLED", 335.0, "2026-11-24T15:00:00Z")
    pf = Portfolio(test_settings, test_db, _B(hist))
    await pf.track_trade_fills()
    t = test_db.get_trade(p1)
    assert (t["exit_fill_price"], t["exit_reason"]) == (335.0, "manual")


class _Rej:
    def __init__(self):
        self.n = 0

    async def place_order(self, *a, **k):
        self.n += 1
        raise BrokerError("rejected")


@pytest.mark.asyncio
async def test_exit_backoff_doubles_and_resets(test_settings, test_db):
    b = _Rej()
    pf = Portfolio(test_settings, test_db, b)
    assert await pf.exit_position("ADI", 1, 100.0, "x") is False
    assert b.n == 1
    assert await pf.exit_position("ADI", 1, 100.0, "x") is False
    assert b.n == 1                                   # backed off: no second order, no alert
    assert pf._exit_backoff["ADI"]["next"] - time.time() == pytest.approx(150, abs=5)
    pf._exit_backoff["ADI"]["next"] = 0
    await pf.exit_position("ADI", 1, 100.0, "x")
    assert b.n == 2
    assert pf._exit_backoff["ADI"]["next"] - time.time() == pytest.approx(300, abs=5)
    pf._exit_backoff["ADI"]["fails"] = 20
    pf._exit_backoff["ADI"]["next"] = 0
    await pf.exit_position("ADI", 1, 100.0, "x")
    assert pf._exit_backoff["ADI"]["next"] - time.time() == pytest.approx(1800, abs=5)


@pytest.mark.asyncio
async def test_exit_backoff_resets_on_success(test_settings, test_db):
    class Ok:
        async def place_order(self, *a, **k):
            return None
    pf = Portfolio(test_settings, test_db, Ok())
    pf._exit_backoff = {"ADI": {"fails": 3, "next": 0}}
    assert await pf.exit_position("ADI", 1, 100.0, "x") is True
    assert "ADI" not in pf._exit_backoff


@pytest.mark.asyncio
async def test_soft_stop_reusable_after_settle_and_core_restored(test_engine, test_db):
    rl = test_engine.risk_loop
    pid = _mk_trade(test_db, "e1", 100.0, "2026-11-24T14:00:00Z", stop=95.0)
    t = test_db.get_trade(pid)
    test_db.set_kv(f"soft_stop:{t['id']}", {"coid": "c", "settled": True})
    assert rl._soft_stop_reusable(t, {}) is False            # no CORE stop yet
    test_db.add_protective(pid, "ADI", "sl", "c", 1, 95.0, "closed", "extended-hours soft stop: ALL")
    test_db.add_protective(pid, "ADI", "sl", "k", 1, 95.0, "active", "CORE stop restored")
    assert rl._soft_stop_reusable(t, {}) is True
    test_db.set_kv(f"soft_stop:{t['id']}", {"coid": "c"})    # unsettled: still blocks
    assert rl._soft_stop_reusable(t, {}) is False


# --- exits that are off the order-history page (2026-12: AAPL, SNPS, XLV, XLF) ----------------
def _detail(coid, status, price, filled_at, sym="ADI", inst="EQUITY"):
    return (f"=== Order Detail ===\nClient Order ID:  {coid}\nCombo Type:       NORMAL\n\n  [Order Details]\n"
            f"    Client Order ID:    {coid}\n    Symbol:             {sym}\n    Side:               SELL\n"
            f"    Status:             {status}\n    Instrument Type:    {inst}\n    Total Quantity:     1\n"
            f"    Filled Quantity:    1\n    Filled Price:       {price}\n    Filled Time:        {filled_at}\n")


class _Paged(_B):
    def __init__(self, details, hist=""):
        super().__init__(hist)
        self.details, self.lookups, self.cancelled = details, [], []

    async def order_detail_text(self, coid):
        self.lookups.append(coid)
        d = self.details.get(coid, "No data available.")
        if isinstance(d, Exception):
            raise d
        return d

    async def cancel_order(self, coid):
        self.cancelled.append(coid)
        return "ok"


@pytest.mark.asyncio
@pytest.mark.parametrize("own", [True, False])          # re-placed stops carry no proposal id
async def test_stop_filled_off_the_history_page_is_booked(test_settings, test_db, own):
    pid = _mk_trade(test_db, "e1", 442.06, "2026-11-24T15:11:35Z")
    test_db.add_protective(pid if own else None, "ADI", "sl", "s1", 1, 418.25, "active", "own stop")
    b = _Paged({"s1": _detail("s1", "FILLED", 418.18, "2026-11-30T14:30:15Z")})
    pf = Portfolio(test_settings, test_db, b)
    assert await pf.reconcile(min_age_seconds=0) == 1
    assert b.cancelled == []                             # it filled; nothing to cancel
    assert test_db.protective("ADI", open_only=False)[0]["status"] == "filled"
    assert await pf.track_trade_fills() == 1
    t = test_db.get_trade(pid)
    assert (t["exit_fill_price"], t["exit_reason"], t["status"]) == (418.18, "stop", "closed")
    assert b.lookups == ["s1"]                           # a finished order is asked for once


@pytest.mark.asyncio
async def test_row_already_marked_cancelled_is_repaired(test_settings, test_db):
    pid = _mk_trade(test_db, "e1", 351.17, "2026-11-24T01:00:16Z")
    test_db.add_protective(None, "ADI", "sl", "s1", 1, 335.78, "cancelled", "position closed; nothing to protect")
    pf = Portfolio(test_settings, test_db, _Paged({"s1": _detail("s1", "FILLED", 335.74, "2026-12-14T16:29:51Z")}))
    assert await pf.track_trade_fills() == 1
    assert test_db.get_trade(pid)["exit_fill_price"] == 335.74


@pytest.mark.asyncio
async def test_orphan_stop_still_cancelled_when_not_filled(test_settings, test_db):
    test_db.add_protective(None, "ADI", "sl", "s1", 1, 300.0, "active", "")
    b = _Paged({"s1": _detail("s1", "SUBMITTED", "N/A", "N/A")})
    await Portfolio(test_settings, test_db, b).reconcile(min_age_seconds=0)
    assert b.cancelled == ["s1"]


@pytest.mark.asyncio
async def test_no_reply_to_lookup_changes_nothing(test_settings, test_db):
    pid = _mk_trade(test_db, "e1", 351.17, "2026-11-24T01:00:16Z")
    test_db.add_protective(pid, "ADI", "sl", "s1", 1, 335.78, "active", "")
    b = _Paged({"s1": BrokerError("timed out", transport=True)},
               hist=_order("m1", "SELL", "FILLED", 1.0, "2026-11-25T15:00:00Z"))
    pf = Portfolio(test_settings, test_db, b)
    await pf.reconcile(min_age_seconds=0)
    assert b.cancelled == [] and await pf.track_trade_fills() == 0
    assert test_db.get_trade(pid)["status"] == "open"


@pytest.mark.asyncio
async def test_option_sale_never_closes_the_stock_trade(test_settings, test_db):
    pid = _mk_trade(test_db, "e1", 55.38, "2026-11-24T15:55:12Z")
    pf = Portfolio(test_settings, test_db, _Paged({}, hist=_detail(
        "o1", "FILLED", 0.51, "2026-11-24T16:52:01Z", inst="OPTION")))
    assert await pf.track_trade_fills() == 0
    assert test_db.get_trade(pid)["status"] == "open"


@pytest.mark.asyncio
async def test_mock_server_order_detail(mock_broker):
    from app.portfolio import parse_orders
    await mock_broker.place_stop("AAPL", 1, 1.0, "detail-1")
    o = parse_orders(await mock_broker.order_detail_text("detail-1"))
    assert [x["client_order_id"] for x in o] == ["detail-1"]
    assert parse_orders(await mock_broker.order_detail_text("nope")) == []
