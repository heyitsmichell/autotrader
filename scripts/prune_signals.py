#!/usr/bin/env python3
"""Prune old rows from the signals table. Dry run unless --apply; --days must be at least 14.

Kept: evaluated signals (ret_5d set), signals a proposal refers to, and the last signal of each
symbol per hour. Deleting frees pages for reuse but does not shrink the file; run VACUUM by hand,
with the app stopped and free disk space equal to the database size, if you need the space back.
Not scheduled anywhere; it could run after the nightly backup (scripts/backup_db.py).
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.db.maintenance import prune_signals  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("db", type=Path, help="path to the SQLite database")
    ap.add_argument("--days", type=int, required=True, help="keep this many days (minimum 14)")
    ap.add_argument("--apply", action="store_true", help="delete (default: only count)")
    args = ap.parse_args(argv)
    if args.days < 14:
        ap.error("--days must be at least 14")
    if not args.db.is_file():
        ap.error(f"no database at {args.db}")
    mode = "rw" if args.apply else "ro"
    conn = sqlite3.connect(f"{args.db.resolve().as_uri()}?mode={mode}", uri=True, timeout=30, isolation_level=None)
    try:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(signals)")]
        size = " + ".join(f"COALESCE(LENGTH({c}), 0)" for c in cols)
        avg = conn.execute(f"SELECT AVG({size}) FROM (SELECT * FROM signals ORDER BY id DESC LIMIT 1000)").fetchone()[0] or 0
        n = prune_signals(conn, args.days, apply=args.apply)
    finally:
        conn.close()
    verb = "Deleted" if args.apply else "Would delete (dry run)"
    print(f"{verb}: {n} signals, about {n * avg / 1e6:.1f} MB (indexes not counted)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
