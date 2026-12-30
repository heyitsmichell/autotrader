"""How much does today's S&P 500 list flatter plain momentum? Same rule, two universes (research only).

    python scripts/pit_momentum.py

today  = the current members, all the way back (how the earlier studies were run)
actual = the members on each day (data/pit/spells.csv), as far as prices exist
Rule: return from 12 months to 1 month ago, top N equal weight, monthly, next open, rotation-lab costs.
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.rotation_lab.catalog import RESEARCH_END, Panel, _topk, evaluate, read_csv  # noqa: E402

START = "2011-02-01"
BAD_SERIES = {"CPWR", "EP"}   # false jumps in Yahoo's Compuware and El Paso series


def panel_and_mask() -> tuple[Panel, pd.DataFrame, pd.DataFrame]:
    sp = pd.read_csv(ROOT / "data/pit/spells.csv", parse_dates=["start", "end"])
    now = [x.strip().replace(".", "-") for x in (ROOT / "app/sleeves/sp500.txt").read_text().split() if x.strip()]
    sp = sp[~sp.series.isin(BAD_SERIES)]
    want = sorted(set(sp.series.dropna()) | set(now) | {"SPY", "BIL"})
    raw = {}
    for s in want:
        ps = [p for p in (ROOT / "data/pit/bars" / f"{s}.csv", ROOT / "data/bars_yahoo_ext" / f"{s}.csv") if p.exists()]
        if ps:
            raw[s] = read_csv(ps[0])
    idx = raw["SPY"].index
    idx = idx[idx <= RESEARCH_END]
    P = Panel(pd.DataFrame({s: d["open"].reindex(idx) for s, d in raw.items()}),
              pd.DataFrame({s: d["close"].reindex(idx) for s, d in raw.items()}))
    cols = [c for c in P.c.columns if c not in ("SPY", "BIL")]
    actual = pd.DataFrame(False, index=idx, columns=cols)
    for r in sp[sp.series.isin(cols)].itertuples():
        actual.loc[r.start:(r.end - pd.Timedelta(days=1) if pd.notna(r.end) else idx[-1]), r.series] = True
    today = pd.DataFrame({c: c in set(now) for c in cols}, index=idx)
    return P, actual, today


def stats(r: pd.Series) -> dict:
    eq = (1 + r).cumprod()
    return {"CAGR": eq.iloc[-1] ** (252 / len(r)) - 1, "Sharpe": r.mean() / r.std() * np.sqrt(252),
            "worst drop": (eq / eq.cummax() - 1).min(),
            "worst year": (1 + r).groupby(r.index.year).prod().min() - 1}


def main() -> None:
    P, actual, today = panel_and_mask()
    c = P.c[actual.columns]
    score = (c.shift(21) / c.shift(252) - 1).where(c.notna())
    rows, yearly = [], {}
    for n in (10, 30, 50):
        for name, mask in (("today", today), ("actual", actual)):
            W, flag = _topk(P, score.where(mask), k=n)
            r, turn = evaluate(P, W, flag)
            r = r[START:]
            rows.append({"universe": name, "N": n, **stats(r), "turnover/yr": turn[START:].sum() / len(r) * 252})
            if n == 10:
                yearly[name] = (1 + r).groupby(r.index.year).prod() - 1
    spy = P.o["SPY"].pct_change().shift(-1).fillna(0)[START:]
    rows.append({"universe": "SPY", "N": 1, **stats(spy), "turnover/yr": 0})
    yearly["SPY"] = (1 + spy).groupby(spy.index.year).prod() - 1
    print(f"{START} to {P.idx[-1].date()}")
    print(pd.DataFrame(rows).round(3).to_string(index=False))
    print(pd.DataFrame(yearly).round(3).to_string())
    m = actual.loc[START:]
    print("members with prices per day: first", int(m.iloc[0].sum()), "last", int(m.iloc[-1].sum()))


if __name__ == "__main__":
    main()
