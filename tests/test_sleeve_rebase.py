"""Re-base after an external withdrawal, era start, flows, over-allocation hold, targets."""
from __future__ import annotations

import dataclasses
from datetime import datetime
from types import SimpleNamespace

import pytest

from app.config import load_settings
from app.db import DB
from app.market import set_test_time
from app.results import pnl
from app.sleeves.manager import SleeveManager
from app.supervisor import _after_era
from tests.test_api_support import HDR, make_app, make_client
from tests.test_sleeve_manager import ET, FakeBroker, FakeEngine, make_settings

PUT = "QQQ261218P00580000"
NL = 1118969.37
ROWS = {
    "2026-11-30": dict(momentum=600000, putwrite=509000, vaa=500000, swing=390000, total=1999000),
    "2026-12-01": dict(momentum=616260.31, putwrite=509328, vaa=250000, swing=-256618.94, total=NL),
    "2026-12-02": dict(momentum=616260.31, putwrite=509328, vaa=250000, swing=-256618.94, total=NL),
}


class Portfolio:
    _cache = None

    def __init__(self, nl=NL):
        self.nl = nl

    async def snapshot(self):
        return {"balance": {"net_liq": self.nl, "cash": 604754.74}}


def put_text():
    return (f"Symbol: {PUT} Qty: -8 Last: 0.88 Type: OPTION Underlying: QQQ Strike: 580 "
            f"Expiration: 2026-12-18 Mark: 0.88 Right: PUT")


def build(tmp_path, nl=NL, **kw):
    set_test_time(datetime.fromisoformat("2026-12-03T18:00:00").replace(tzinfo=ET))
    db = DB(tmp_path / "t.db", "mock", None, None)
    broker = FakeBroker()
    broker.prices = {"MU": 720.29}
    broker.qty = {"MU": 680}
    broker.options_text = put_text()
    eng = FakeEngine(make_settings(sleeve_momentum_enabled=True, sleeve_putwrite_enabled=True,
                                   sleeve_vaa_enabled=True, sleeve_start_capital=250000.0, **kw), db, broker, Portfolio(nl))
    for sid, cash in (("momentum", 126463.11), ("putwrite", 510032.0), ("vaa", 250000.0)):
        db.upsert_sleeve_state(sid, cash=cash, start_capital=500000.0, start_date="2026-11-25",
                               peak_equity=500000.0, paused=False)
    db.upsert_sleeve_state("swing", start_date="2026-11-25", paused=True,
                           pause_reason="drawdown -196.6% reached the -25% pause line")
    db.set_sleeve_holding("momentum", "MU", "stock", 680, 700.0)
    db.set_sleeve_holding("putwrite", PUT, "option", -8, 1.0)
    for day, r in ROWS.items():
        for k, v in r.items():
            db.record_sleeve_equity(day, k, v)
    db.record_sleeve_equity("2026-11-28", "momentum", 1)
    return db, eng, SleeveManager(eng)


@pytest.fixture
def env(tmp_path):
    db, eng, mgr = build(tmp_path)
    yield SimpleNamespace(db=db, eng=eng, mgr=mgr, build=lambda **kw: build(tmp_path / "x", **kw))
    set_test_time(None)
    db.close()


def logs(db):
    return [r[0] for r in db.conn.execute("SELECT message FROM events").fetchall()]


async def test_dry_run(env):
    r = await env.mgr.rebase_after_withdrawal("2026-12-01")
    assert r["applied"] is False
    s = r["sleeves"]
    assert s["momentum"]["cash_after"] == 0 and s["vaa"]["cash_after"] == 0
    assert s["putwrite"]["cash_after"] == 464000
    assert r["swing_after"] == pytest.approx(NL - 489797.20 - (464000 - 704), abs=0.01)
    assert env.db.sleeve_state("momentum")["cash"] == 126463.11
    assert env.db.get_kv("sleeves_era") is None


async def test_apply(env):
    await env.mgr.rebase_after_withdrawal("2026-12-01", apply=True)
    db = env.db
    assert db.sleeve_state("momentum")["cash"] == 0
    assert db.sleeve_state("putwrite")["cash"] == 464000
    assert db.sleeve_state("vaa")["cash"] == 0
    series = db.sleeve_equity_series(3650)
    assert series[0]["day"] == "2026-12-01" and all(r["day"] >= "2026-12-01" for r in series)
    for r in series:
        assert r["swing"] >= 0
        if r["day"] < "2026-12-03":
            assert sum(r[k] for k in ("momentum", "putwrite", "vaa", "swing")) == pytest.approx(r["total"], abs=0.01)
    assert db.sleeve_state("swing")["start_capital"] == series[0]["swing"]
    assert db.sleeve_state("swing")["paused"] == 1
    ev = [e for e in db.sleeve_events(30) if e["kind"] == "withdrawal"]
    assert ev and ev[0]["day"] == "2026-12-01"
    with pytest.raises(ValueError, match="already re-based"):
        await env.mgr.rebase_after_withdrawal("2026-12-01", apply=True)


async def test_resume_swing(env):
    await env.mgr.rebase_after_withdrawal("2026-12-01", apply=True, resume_swing=True)
    assert env.db.sleeve_state("swing")["paused"] == 0
    assert env.eng.sched_calls == ["start"]


async def test_guards(env, tmp_path):
    env.db.add_sleeve_order("momentum", "MU", "stock", "SELL", 1, 700.0, "c1", status="working")
    with pytest.raises(ValueError, match="working orders"):
        await env.mgr.rebase_after_withdrawal("2026-12-01")
    env.db.conn.execute("DELETE FROM sleeve_orders")
    env.db.set_sleeve_holding("momentum", "MU", "stock", 680000, 700.0)
    env.eng.broker.qty = {"MU": 680000}
    with pytest.raises(ValueError, match="exceed"):
        await env.mgr.rebase_after_withdrawal("2026-12-01")


async def test_pnl_after_apply(env):
    await env.mgr.rebase_after_withdrawal("2026-12-01", apply=True)
    p = pnl(env.db, 90)
    day1 = next(d for d in p["days"] if d["day"] == "2026-12-01")
    assert all(v == 0 for k, v in day1.items() if k != "day" and v is not None)
    assert all((d["total"] or 0) > -100000 for d in p["days"])


async def test_equity_series_after_apply(env):
    await env.mgr.rebase_after_withdrawal("2026-12-01", apply=True)
    r = env.mgr.equity_series()
    assert r["start_date"] == "2026-12-01"
    assert not any(row.get("total") == 1999000 for row in r["series"])


def test_flows_restate_only_earlier_rows(tmp_path):
    db = DB(tmp_path / "f.db", "mock", None, None)
    set_test_time(datetime.fromisoformat("2026-12-20T10:00:00").replace(tzinfo=ET))
    try:
        for day, pw, vaa in (("2026-12-17", 464000, 0), ("2026-12-18", 280000, 184000)):
            db.record_sleeve_equity(day, "putwrite", pw)
            db.record_sleeve_equity(day, "vaa", vaa)
        db.set_kv("sleeve_flows", [{"day": "2026-12-18", "key": "putwrite", "amount": -184000},
                                   {"day": "2026-12-18", "key": "vaa", "amount": 184000}])
        a, b = db.sleeve_equity_series(30)
        assert (a["putwrite"], a["vaa"]) == (280000, 184000)
        assert (b["putwrite"], b["vaa"]) == (280000, 184000)
    finally:
        set_test_time(None)
        db.close()


async def test_over_allocation_hold(env):
    for _ in range(3):
        env.mgr._last_tick = 0.0
        await env.mgr.tick()
    assert isinstance(env.mgr.capital_hold, str)
    assert sum("over-allocated" in m for m in logs(env.db)) == 1
    assert env.db.sleeve_state("swing")["pause_reason"].startswith("drawdown -196.6%")
    sw = next(x for x in (await env.mgr.summary())["sleeves"] if x["id"] == "swing")
    assert sw["status"] == "on hold" and sw["equity"] is None


def test_ensure_states_no_auto_rebase(tmp_path):
    set_test_time(datetime.fromisoformat("2026-12-03T10:00:00").replace(tzinfo=ET))
    db = DB(tmp_path / "e.db", "mock", None, None)
    try:
        db.upsert_sleeve_state("vaa", cash=0.0, start_capital=500000.0, start_date="2026-11-25",
                               peak_equity=500000.0, paused=False)
        eng = FakeEngine(make_settings(sleeve_start_capital=250000.0), db, FakeBroker())
        SleeveManager(eng)._ensure_states()
        st = db.sleeve_state("vaa")
        assert st["start_capital"] == 500000.0 and st["cash"] == 0.0
        assert not any("rebased" in m for m in logs(db))
    finally:
        set_test_time(None)
        db.close()


def test_after_era():
    snaps = [{"ts": f"2026-{d}T20:00:00+00:00"} for d in ("11-28", "11-30", "12-01", "12-02", "12-03")]
    assert [r["ts"][5:10] for r in _after_era(snaps, "2026-12-01")] == ["12-02", "12-03"]
    assert _after_era(snaps, None) == snaps


async def test_api_apply_needs_confirm(tmp_path, env):
    app = make_app(tmp_path / "api")
    s = dataclasses.replace(load_settings(), sleeves_enabled=True)
    app.state.settings = s
    app.state.engine = SimpleNamespace(s=s, db=app.state.db, broker=FakeBroker(), portfolio=None,
                                       kill_switch=False, sleeves=env.mgr)
    async with make_client(app) as c:
        r = await c.post("/api/sleeves/rebase", headers=HDR, json={"cut_day": "2026-12-01", "apply": True})
        assert r.status_code == 400
        r = await c.post("/api/sleeves/rebase", headers=HDR, json={"cut_day": "2026-12-01"})
        assert r.status_code == 200 and r.json()["applied"] is False
    app.state.db.close()


async def test_summary_targets(env):
    env.db.upsert_sleeve_state("momentum", last_rebalance="2026-12-01T15:00:00+00:00")
    env.db.set_sleeve_holding("vaa", "SHY", "stock", 1, 1.0)
    env.db.set_sleeve_holding("vaa", "SHY", "stock", 0, 1.0)
    env.mgr.last_values = {"total": {"equity": NL}, "momentum": {"equity": 489797.2},
                           "putwrite": {"equity": 463296.0}, "vaa": {"equity": 0.0},
                           "swing": {"equity": 165876.17}}
    j = await env.mgr.summary()
    assert j["account"]["target_per_sleeve"] == 279742.34
    sl = {x["id"]: x for x in j["sleeves"]}
    assert all(x["target"] == 279742.34 for x in sl.values())
    assert "2027-01-04 rebalance" in sl["momentum"]["target_note"]
    assert "2026-12-18 put expiry" in sl["putwrite"]["target_note"]
    assert sl["vaa"]["target_note"].startswith("funded from cash freed")
    eng2 = FakeEngine(make_settings(sleeve_putwrite_enabled=False, sleeve_vaa_enabled=False), env.db,
                      env.eng.broker, Portfolio())
    m2 = SleeveManager(eng2)
    m2.last_values = env.mgr.last_values
    off = {x["id"]: x for x in (await m2.summary())["sleeves"]}
    assert off["vaa"]["target"] is None and off["putwrite"]["target_note"] is None


async def test_rebase_survives_broker_failure_after_first_snapshot(env):
    real, n = env.mgr._snapshot, [0]

    async def flaky():
        n[0] += 1
        if n[0] > 1:
            raise RuntimeError("broker down")
        return await real()
    env.mgr._snapshot = flaky
    await env.mgr.rebase_after_withdrawal("2026-12-01", apply=True)
    assert n[0] == 1
    st = env.db.sleeve_state("momentum")
    assert st["start_date"] == "2026-12-01" and st["peak_equity"] == st["start_capital"]
    assert env.db.sleeve_state("swing")["start_date"] == "2026-12-01"
    assert env.mgr.capital_hold is None and not env.mgr._dd_hits


async def test_over_allocation_needs_two_ticks(env):
    env.mgr._last_tick = 0.0
    await env.mgr.tick()
    assert env.mgr.capital_hold is None
    assert not any("over-allocated" in m for m in logs(env.db))
    env.mgr._last_tick = 0.0
    await env.mgr.tick()
    assert isinstance(env.mgr.capital_hold, str)


async def test_rebase_start_capital_uses_restated_first_row(env):
    env.db.record_sleeve_equity("2026-12-01", "vaa", 123456.0)
    env.db.record_sleeve_equity("2026-12-01", "momentum", 1.0)
    await env.mgr.rebase_after_withdrawal("2026-12-01", apply=True)
    first = env.db.sleeve_equity_series(3650)[0]
    for sid in ("momentum", "vaa", "putwrite", "swing"):
        st = env.db.sleeve_state(sid)
        assert st["start_capital"] == pytest.approx(first[sid])
        assert st["peak_equity"] >= st["start_capital"]
    vaa = env.db.sleeve_state("vaa")
    assert vaa["start_capital"] != 0 and vaa["peak_equity"] == max(vaa["start_capital"], 0.0)
