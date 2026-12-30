import sqlite3

from app.db.maintenance import prune_signals


def test_prune_keeps_protected_rows():
    c = sqlite3.connect(":memory:", isolation_level=None)
    c.execute("CREATE TABLE signals (id INTEGER PRIMARY KEY, created_at TEXT, symbol TEXT, ret_5d REAL,"
              " broker_mode TEXT, webull_environment TEXT, account_id TEXT)")
    c.execute("CREATE TABLE proposals (signal_id INTEGER)")
    rows = [(1, "2000-01-01T01:05", None), (2, "2000-01-01T01:10", 1.0), (3, "2000-01-01T01:20", None),
            (4, "2000-01-01T01:30", None),          # last of its hour: kept
            (5, "2000-01-01T02:10", None), (6, "2000-01-01T02:40", None),   # 5 goes, 6 is last of its hour
            (7, "2999-01-01T01:00", None), (8, "2999-01-01T01:10", None)]   # recent: kept
    c.executemany("INSERT INTO signals (id, created_at, symbol, ret_5d) VALUES (?, ?, 'A', ?)", rows)
    c.execute("INSERT INTO proposals VALUES (3)")
    assert prune_signals(c, 0, apply=True) == 0
    assert prune_signals(c, 30) == 2
    assert prune_signals(c, 30, apply=True, batch=2, pause=0) == 2
    assert [r[0] for r in c.execute("SELECT id FROM signals ORDER BY id")] == [2, 3, 4, 6, 7, 8]


def test_nightly_prune_remembers_how_far_it_got(tmp_path):
    from datetime import datetime, timedelta, timezone

    from app.db import DB
    db = DB(tmp_path / "t.db", "mock", None, None)
    old = (datetime.now(timezone.utc) - timedelta(days=40)).replace(minute=0, second=0, microsecond=0)

    def add(ts):
        sid = db.add_signal(None, {"symbol": "A", "close": 1.0})
        db.conn.execute("UPDATE signals SET created_at=? WHERE id=?", (ts.isoformat(timespec="seconds"), sid))
        return sid
    ids = [add(old + timedelta(minutes=10 * i)) for i in range(4)]
    now = [add(datetime.now(timezone.utc)) for _ in range(2)]
    left = lambda: [r[0] for r in db.conn.execute("SELECT id FROM signals ORDER BY id").fetchall()]  # noqa: E731
    assert db.prune_old_signals(0) == 0 and left() == ids + now
    assert db.prune_old_signals(14) == 3 and left() == [ids[3], *now]
    assert int(db.get_kv("signals_pruned_to")) == now[0]
    assert db.prune_old_signals(14) == 0 and left() == [ids[3], *now]
    db.close()


def test_signals_keep_days_setting(monkeypatch):
    from app.config import load_settings
    for raw, want in (("0", 0), ("3", 14), ("30", 30)):
        monkeypatch.setenv("SIGNALS_KEEP_DAYS", raw)
        assert load_settings().signals_keep_days == want
