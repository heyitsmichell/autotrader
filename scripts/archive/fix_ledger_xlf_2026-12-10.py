"""One-off: two XLF trades of 2026-12-10 were booked with each other's / an option's exit.

  proposal 4131 (573 sh): booked at 0.51 (an option sale); really sold at 54.73 (soft stop)
  proposal 1521 (436 sh): booked at 54.73;                 really stopped out at 55.43

Fills read from Webull's get_order_detail on 2026-12-24. Dry run by default; --apply writes.
Usage (on the server, in ~/trader):  .venv/bin/python scripts/archive/fix_ledger_xlf_2026-12-10.py [--apply]
"""
import sqlite3
import sys
from datetime import datetime

FIXES = [  # proposal, qty, wrong exit, right exit, exit time
    (4131, 573, 0.51, 54.73, "2026-12-10T21:15:43.138Z"),
    (1521, 436, 54.73, 55.43, "2026-12-10T15:24:46.949Z"),
]


def main(path: str = "data/trader.db", apply: bool = False) -> int:
    con = sqlite3.connect(path if apply else f"file:{path}?mode=ro", uri=not apply, timeout=30)
    con.row_factory = sqlite3.Row
    todo = []
    for pid, qty, wrong, right, at in FIXES:
        rows = con.execute("SELECT * FROM trade_ledger WHERE proposal_id=? AND symbol='XLF' AND "
                           "quantity_filled=? AND abs(exit_fill_price-?)<0.001", (pid, qty, wrong)).fetchall()
        if len(rows) != 1:
            print(f"#{pid}: {len(rows)} matching rows (already fixed?); skipped")
            continue
        t = rows[0]
        entry = t["entry_fill_price"]
        pnl = round((right - entry) * qty - (t["entry_commission"] or 0) - (t["exit_commission"] or 0), 2)
        pct = (right / entry - 1) * 100
        hold = int((datetime.fromisoformat(at.replace("Z", "+00:00"))
                    - datetime.fromisoformat(t["entry_fill_time"].replace("Z", "+00:00"))).total_seconds())
        print(f"#{pid} XLF {qty}: exit {wrong} -> {right}, P&L {t['realized_pnl']:.2f} -> {pnl:.2f}")
        todo.append((right, at, "stop", pnl, pct, hold, t["id"]))
    if apply and todo:
        with con:
            con.executemany("UPDATE trade_ledger SET exit_fill_price=?, exit_fill_time=?, exit_reason=?, "
                            "realized_pnl=?, realized_pnl_pct=?, hold_seconds=? WHERE id=?", todo)
        print(f"{len(todo)} row(s) updated")
    elif todo:
        print("dry run; add --apply to write")
    con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(apply="--apply" in sys.argv))
