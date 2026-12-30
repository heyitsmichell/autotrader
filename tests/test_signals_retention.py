import sqlite3

from app.db.maintenance import prune_signals


def test_prune_keeps_protected_rows():
    c = sqlite3.connect(":memory:", isolation_level=None)
    c.execute("CREATE TABLE signals (id INTEGER PRIMARY KEY, created_at TEXT, symbol TEXT, ret_5d REAL,"
              " broker_mode TEXT, webull_environment TEXT, account_id TEXT)")
    c.execute("CREATE TABLE proposals (signal_id INTEGER)")
    rows = [(1, "2000-01-01T01", None), (2, "2000-01-01T02", 1.0), (3, "2000-01-01T03", None),
            (4, "2000-01-01T04", None), (5, "2999-01-01T01", None)]
    c.executemany("INSERT INTO signals (id, created_at, symbol, ret_5d) VALUES (?, ?, 'A', ?)", rows)
    c.execute("INSERT INTO proposals VALUES (3)")
    assert prune_signals(c, 0, apply=True) == 0
    assert prune_signals(c, 30) == 1
    assert prune_signals(c, 30, apply=True, batch=2, pause=0) == 1
    assert [r[0] for r in c.execute("SELECT id FROM signals ORDER BY id")] == [2, 3, 4, 5]
