"""The signals queries must match the plain SQL they replaced and never scan the whole table."""

import random

import pytest


def _seed(db, n=1500):
    rnd = random.Random(7)
    for i in range(n):
        sid = db.add_signal(None, {"symbol": rnd.choice(["AAPL", "MU", "TXN", "XLF", "ZTS"]), "close": 1.0 + i})
        db.conn.execute("UPDATE signals SET created_at=?, ret_5d=?, account_id=? WHERE id=?",
                        (f"2026-11-{1 + i // 100:02d}T{(i % 100) * 24 // 100:02d}:{i % 60:02d}:00+00:00",
                         1.0 if rnd.random() < 0.3 else None,
                         "other" if rnd.random() < 0.1 else db.account_id, sid))
    db.conn.execute("DELETE FROM signals WHERE id % 7 = 3")       # ids with gaps


@pytest.mark.parametrize("older,newer", [
    ("2026-11-12T13:30:00+00:00", "2026-11-03T04:10:00+00:00"),
    ("2027-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"),
    ("2026-11-05T09:00:00+00:00", "2026-11-05T03:00:00+00:00"),
    ("2026-10-02T00:00:00+00:00", "2026-10-01T00:00:00+00:00"),
])
def test_needing_outcomes_matches_plain_sql(test_db, older, newer):
    _seed(test_db)
    # rows are appended in time order in production; put the seeded stamps in that order too
    ids = [r[0] for r in test_db.conn.execute("SELECT id FROM signals ORDER BY id")]
    stamps = sorted(r[0] for r in test_db.conn.execute("SELECT created_at FROM signals"))
    for sid, at in zip(ids, stamps):
        test_db.conn.execute("UPDATE signals SET created_at=? WHERE id=?", (at, sid))
    ns, args = test_db._ns_where()
    want = test_db._rows(
        f"SELECT * FROM signals WHERE id IN (SELECT MAX(id) FROM signals WHERE created_at < ? AND "
        f"created_at > ? AND {ns} GROUP BY symbol, substr(created_at, 1, 10)) AND ret_5d IS NULL AND {ns} "
        "ORDER BY id", older, newer, *args, *args)
    assert test_db.signals_needing_outcomes(older_than=older, newer_than=newer) == want


def test_latest_and_evaluated_match_plain_sql(test_db):
    assert test_db.latest_signals() == [] == test_db.evaluated_signals()
    assert test_db.signals_needing_outcomes(older_than="2026-11-02", newer_than="2026-11-01") == []
    _seed(test_db)
    ns, args = test_db._ns_where()
    assert test_db.latest_signals() == test_db._rows(
        f"SELECT * FROM signals WHERE id IN (SELECT MAX(id) FROM signals WHERE {ns} GROUP BY symbol) "
        f"AND {ns} ORDER BY symbol", *args, *args)
    assert test_db.evaluated_signals(50) == test_db._rows(
        f"SELECT * FROM signals WHERE ret_5d IS NOT NULL AND {ns} ORDER BY id DESC LIMIT 50", *args)
