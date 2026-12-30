"""Is-it-working scorecard: verdicts, missed trades, luck check, endpoint."""
from __future__ import annotations

import random
from datetime import timedelta

from app.market import now_et
from app.scorecard import MIN_DAYS, build_scorecard, luck_adjusted, missed_trades, verdict, versus_spy
from tests.test_api_support import HDR, make_client
from tests.test_sleeves_api import app  # noqa: F401  (fixture)


def _rows(n, drift, seed=1):
    rng, a, spy, out = random.Random(seed), 100.0, 500.0, []
    for i in range(n):
        out.append({"day": f"d{i:04d}", "swing": a, "spy": spy})
        m = rng.gauss(0, 0.01)
        a *= 1 + m + drift + rng.gauss(0, 0.002)
        spy *= 1 + m
    return out


def _idea(symbol="AAA", day="2026-12-10", status="rejected", reason="day P&L hit the daily loss limit; no", **kw):
    return {"symbol": symbol, "created_at": f"{day}T16:00:00+00:00", "status": status, "reason": reason,
            "ret_5d": None, "spy_5d": None, "quantity_filled": None, **kw}


def test_verdict_needs_six_months_then_a_clear_gap():
    inside = {"status": "inside"}
    assert verdict(versus_spy(_rows(40, 0.002), "swing"), inside)[0] == "early"
    assert verdict(versus_spy(_rows(MIN_DAYS + 1, 0.002), "swing"), inside)[0] == "yes"
    assert verdict(versus_spy(_rows(MIN_DAYS + 1, -0.002), "swing"), inside)[0] == "no"
    assert verdict({"days": 200, "t": 0.4}, inside)[0] == "unclear"


def test_below_the_backtest_range_is_flagged_early():
    assert verdict({"days": 10, "t": None}, {"status": "below"})[0] == "below"


def test_unfunded_strategy_has_no_result():
    vs = versus_spy([{"day": "a", "vaa": 0.0, "spy": 1.0}, {"day": "b", "vaa": 0.0, "spy": 1.1}], "vaa")
    assert vs["ret"] is None and verdict(vs, {"status": "insufficient"})[0] == "none"


def test_missed_counts_each_symbol_once_a_day_and_skips_bought_ones():
    rows = [_idea(ret_5d=3.0, spy_5d=1.0), _idea(ret_5d=9.0, spy_5d=1.0),       # repeat of the same idea
            _idea("BBB"), _idea("BBB", status="placed", reason=None, quantity_filled=5),  # bought later that day
            _idea("CCC", status="placed", reason=None, quantity_filled=0, ret_5d=-2.0, spy_5d=1.0),
            _idea("DDD", reason="Working entry: BUY 5 for DDD is still open"), _idea("EEE", status="pending")]
    m = missed_trades(rows)
    assert m["bought"] == 1 and m["n"] == 2 and m["scored"] == 2
    assert m["avg_ret_5d"] == 0.5 and m["avg_vs_spy_5d"] == -0.5
    assert {r["reason"]: r["n"] for r in m["reasons"]} == {"Daily loss limit": 1, "Order never filled": 1}


def test_luck_check_gets_stricter_with_more_trials():
    rng = random.Random(3)
    rets = [rng.gauss(0.0006, 0.01) for _ in range(2000)]
    few, many = luck_adjusted(rets, trials=5), luck_adjusted(rets, trials=5000)
    assert 0 < many < few < 1
    assert luck_adjusted(rets[:20]) is None


async def test_endpoint(app):  # noqa: F811
    db = app.state.db
    db.conn.execute("INSERT INTO proposals (created_at, symbol, side, quantity, limit_price, status, reason) "
                    "SELECT datetime('now'), 'AAA', 'BUY', 1, 10, 'rejected', 'kill switch is on'")
    async with make_client(app) as c:
        r = await c.get("/api/scorecard", headers=HDR)
    assert r.status_code == 200, r.text
    j = r.json()
    assert [s["id"] for s in j["strategies"]] == ["swing", "momentum", "putwrite", "vaa"]
    assert all(s["verdict"] == "none" and s["luck"] is not None for s in j["strategies"])
    print(j["missed"])


def test_days_start_at_the_first_invested_day(app):  # noqa: F811
    db = app.state.db
    days = [(now_et().date() - timedelta(days=5 - i)).isoformat() for i in range(5)]
    for i, day in enumerate(days):
        db.record_sleeve_equity(day, "spy", 500.0 + i)
        db.record_sleeve_equity(day, "swing", 100.0 + i)                                   # invested unknown
        db.record_sleeve_equity(day, "momentum", 100.0 + i, 0.0, 100.0 + i)
        db.record_sleeve_equity(day, "vaa", 100.0, 100.0, 0.0 if i < 3 else 90.0)          # first trade on day 4
        db.record_sleeve_equity(day, "putwrite", 100.0, 100.0, 0.0)                        # never traded
    got = {s["id"]: s for s in build_scorecard(db)["strategies"]}
    assert [got[k]["days"] for k in ("swing", "momentum", "vaa", "putwrite")] == [4, 4, 1, 0]
    assert got["putwrite"]["ret"] is None and got["putwrite"]["text"] == "No money in it yet."


def test_first_invested_day_alone_is_just_started(app):  # noqa: F811
    db = app.state.db
    today = now_et().date()
    db.record_sleeve_equity((today - timedelta(days=1)).isoformat(), "vaa", 100.0, 100.0, 0.0)
    db.record_sleeve_equity(today.isoformat(), "vaa", 100.0, 10.0, 90.0)
    vaa = build_scorecard(db)["strategies"][-1]
    assert vaa["days"] == 0 and vaa["text"].startswith("Just started")
