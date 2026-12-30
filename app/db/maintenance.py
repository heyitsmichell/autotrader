"""Backup and shutdown."""

from __future__ import annotations

import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .base import BaseRepo


# Old signals that may go: never evaluated ones (learning data), ones a proposal points at, or the
# last of its symbol and hour (so also the last of the day, which awaits evaluation). Rows are append-only,
# so "a later row of the same hour exists" only needs the next row of that symbol and namespace.
_PRUNABLE = """id >= ? AND id < ? AND created_at < ? AND ret_5d IS NULL
    AND id NOT IN (SELECT signal_id FROM proposals WHERE signal_id IS NOT NULL)
    AND substr(created_at, 1, 13) = (
        SELECT substr(n.created_at, 1, 13) FROM signals n
        WHERE n.symbol = signals.symbol AND n.id > signals.id AND n.broker_mode IS signals.broker_mode
          AND n.webull_environment IS signals.webull_environment AND n.account_id IS signals.account_id
        ORDER BY n.id LIMIT 1)"""


def prune_signals(conn: sqlite3.Connection, days: int, *, apply: bool = False,
                  batch: int = 2000, pause: float = 0.2) -> int:
    """Delete (or with apply=False only count) unprotected signals older than ``days`` days.

    ``days`` <= 0 keeps everything. ``conn`` must be in autocommit mode or is committed per batch.
    """
    if days <= 0:
        return 0
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).date().isoformat()
    lo, hi = conn.execute("SELECT MIN(id), MAX(id) FROM signals").fetchone()
    total = 0
    while lo is not None and lo <= hi:
        first = conn.execute("SELECT created_at FROM signals WHERE id >= ? ORDER BY id LIMIT 1", (lo,)).fetchone()
        if first[0] >= cutoff:
            break
        args = (lo, lo + batch, cutoff)
        if apply:
            total += conn.execute(f"DELETE FROM signals WHERE {_PRUNABLE}", args).rowcount
            conn.commit()
            time.sleep(pause)
        else:
            total += conn.execute(f"SELECT COUNT(*) FROM signals WHERE {_PRUNABLE}", args).fetchone()[0]
        lo += batch
    return total


class MaintenanceRepo(BaseRepo):
    """Mixin for the DB facade: backup() and close()."""

    def backup(self, suffix: str | None = None) -> Path:
        """Create a timestamped backup of the database file."""
        from datetime import datetime
        if suffix is None:
            suffix = datetime.now().strftime("%Y%m%d-%H%M%S")
        backup_path = self.conn.execute("PRAGMA database_list").fetchone()[2]
        backup_path = Path(backup_path).with_suffix(f".backup-{suffix}.db")
        # Use SQLite backup API for a consistent snapshot
        dest = sqlite3.connect(backup_path)
        try:
            with dest:
                self.conn.backup(dest)
        finally:
            dest.close()
        return backup_path

    def close(self) -> None:
        """Checkpoint the WAL (TRUNCATE) and close the connection. Idempotent."""
        self.conn.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        self.close()
