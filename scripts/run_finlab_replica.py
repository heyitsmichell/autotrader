#!/usr/bin/env python3
"""Independent rebuild of FinLab's published "US momentum" ETF strategy, on our own bars and costs.

Rules read from https://finlab.finance/en/blog/us-momentum-strategy (public strategy.py). Nothing of theirs is run.
Month-end signal: QQQ > 200-day average and 126-day return > 0 -> 25% TQQQ + 25% TECL + 50% best defensive ETF
(IEF/GLD/SHY by 63d minus 21d return); otherwise 100% defensive. Their stock "breadth" gate is left out: by the
article's own account it never switched the strategy off.
Research data only (<= 2025-11-23, locked holdout). Trades at the NEXT open, 5 bps a side (FinLab: same close, no cost).
Trials fixed before the first run: published rules, no stop, and two controls (same signal without leverage; same
average leverage without the signal). Usage: python scripts/run_finlab_replica.py [--registry]
"""
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from app.rotation_lab import social as S  # noqa: E402

ETFS = ["QQQ", "TQQQ", "TECL", "IEF", "GLD", "SHY"]
DEF = ["IEF", "GLD", "SHY"]
COST = 0.0005
STOP = 0.08


def load():
    bars = {s: S.read_bars(s) for s in ETFS + ["SPY"]}
    idx = bars["SPY"].index
    return {f: pd.DataFrame({s: b[f].reindex(idx) for s, b in bars.items()}) for f in ("open", "low", "close")}


def signals(C):
    q = C["QQQ"]
    on = (q > q.rolling(200).mean()) & (q / q.shift(126) - 1 > 0)
    best = (C[DEF].pct_change(63, fill_method=None) - C[DEF].pct_change(21, fill_method=None))
    return on, best


def targets(C, mode, mix=None):
    on, best = signals(C)
    W = pd.DataFrame(0.0, index=C.index, columns=ETFS)
    for d in C.index[260:]:
        safe = best.loc[d].idxmax()
        if mode == "static":
            W.loc[d, ["TQQQ", "TECL"]] = mix / 2
            W.loc[d, safe] = 1 - mix
        elif not on[d]:
            W.loc[d, safe] = 1.0
        elif mode == "unlevered":
            W.loc[d, "QQQ"] = 1.0
        else:
            W.loc[d, ["TQQQ", "TECL"]] = 0.25
            W.loc[d, safe] = 0.5
    return W


def simulate(P, W, start, stop=None):
    """Hold share counts between month starts; the stop is measured from the month's entry price."""
    O, L, C = P["open"][ETFS], P["low"][ETFS], P["close"][ETFS]
    days = C.index[C.index >= start]
    month = C.index.to_period("M")
    qty, cash, entry, eq, traded = np.zeros(len(ETFS)), 1.0, np.full(len(ETFS), np.nan), [], 0.0
    for d in days:
        i = C.index.get_loc(d)
        o = O.iloc[i].fillna(0).values
        if month[i] != month[i - 1] or d == days[0]:
            nav = cash + qty @ o
            want = W.iloc[i - 1].values * nav
            fee = np.abs(want - qty * o).sum() * COST
            traded += np.abs(want - qty * o).sum() / nav
            want = want * (1 - fee / nav)
            qty = np.divide(want, o, out=np.zeros_like(want), where=o > 0)
            cash = nav - fee - want.sum()
            entry = o.copy()
        if stop:
            for j in np.flatnonzero(qty):
                level = entry[j] * (1 - stop)
                if L.iloc[i, j] <= level:
                    px = min(level, o[j])
                    cash += qty[j] * px * (1 - COST)
                    qty[j] = 0.0
        eq.append(cash + qty @ C.iloc[i].fillna(0).values)
    e = pd.Series(eq, index=days)
    r = e.pct_change()
    r.iloc[0] = e.iloc[0] - 1
    return r, traded / (len(days) / 252)


def main():
    P = load()
    C = P["close"]
    qqq, spy = C["QQQ"].pct_change().fillna(0), C["SPY"].pct_change().fillna(0)
    start = pd.Timestamp("2011-01-03")
    on, _ = signals(C)
    mix = round(float(on[on.index >= start].mean()) * 0.5, 3)
    runs = {
        "published rules (8% stop)": simulate(P, targets(C, "lev"), start, STOP),
        "no stop": simulate(P, targets(C, "lev"), start),
        "control: same signal, plain QQQ": simulate(P, targets(C, "unlevered"), start),
        f"control: always {mix:.0%} in 3x funds": simulate(P, targets(C, "static", mix), start),
    }
    n = S.registry_rows() + S.PRIOR_ROTATION_TRIALS + len(runs)
    bench = {"QQQ buy & hold": qqq, "SPY buy & hold": spy}
    windows = {"2011-2025": ("2011-01-03", "2025-11-21"), "2016-05..2025-11 (FinLab's)": ("2016-05-02", "2025-11-21"),
               "2011..2016-04 (before theirs)": ("2011-01-03", "2016-04-29"), "2022": ("2022-01-01", "2022-12-31")}
    reg = []
    print(f"trials counted for the luck check: {n}; risk-on {on[on.index >= start].mean():.0%} of days")
    for wn, (a, b) in windows.items():
        a, b = pd.Timestamp(a), pd.Timestamp(b)
        print(f"\n{wn}")
        for name, r in {**{k: v[0] for k, v in runs.items()}, **bench}.items():
            m = S.metrics(r, spy, start=a, end=b)
            x = r[(r.index >= a) & (r.index <= b)]
            q = qqq.reindex(x.index)
            beta = x.cov(q) / q.var()
            alpha = (x - beta * q)
            t = alpha.mean() / alpha.std() * len(x) ** 0.5
            print(f"  {name:36s} CAGR {m['cagr']:6.1%}  Sharpe {m['sharpe']:.2f}  maxDD {m['maxdd']:6.1%}  "
                  f"beta(QQQ) {beta:.2f}  alpha t {t:5.2f}" +
                  (f"  luck-adjusted {S.deflated_sharpe(x, n, S.SR_VAR):.2f}" if wn == "2011-2025" else ""))
            if wn == "2011-2025" and name in runs:
                reg.append(dict(ts=S.now_ts(), lab="finlab_replica", strategy=name,
                                config_hash=S.config_hash("finlab_replica", name), universe="TQQQ,TECL,IEF,GLD,SHY,QQQ",
                                start=m["start"], end=m["end"], cagr=round(m["cagr"], 4), sharpe=round(m["sharpe"], 3),
                                maxdd=round(m["maxdd"], 4), turnover=round(runs[name][1], 2),
                                notes="public FinLab US momentum rules; next open, 5 bps"))
    if "--registry" in sys.argv:
        S.append_registry(reg)
        print("\nregistry rows added:", len(reg))


if __name__ == "__main__":
    main()
