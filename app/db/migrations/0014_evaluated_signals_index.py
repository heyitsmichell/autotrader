"""0014: partial index over scored signals, so the scorecard need not scan the whole table."""

from __future__ import annotations


def upgrade(conn) -> None:
    conn.execute("CREATE INDEX IF NOT EXISTS ix_signals_evaluated ON signals(id) "
                 "WHERE ret_5d IS NOT NULL")
