"""Point-in-time S&P 500: link renamed tickers and fetch prices for every past member (research only).

    python scripts/fetch_pit_prices.py            # link, download what is missing, report coverage
    python scripts/fetch_pit_prices.py --report   # report only

Membership: data/pit/source (github.com/fja05680/sp500, MIT). Prices: Yahoo, adjusted, in data/pit/bars.
A series counts for a membership spell only on the days it really covers: old tickers get reused by
other companies, so a series that starts after the spell ended is never used for it.
"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
PIT = ROOT / "data" / "pit"
OLD = ROOT / "data" / "bars_yahoo_ext"
START = pd.Timestamp("2009-12-31")


def norm(t: str) -> str:
    return t.strip().replace(".", "-")


def spells() -> pd.DataFrame:
    """One row per ticker spell in the index after START, with every ticker the company used later."""
    iv = pd.read_csv(PIT / "source" / "intervals.csv", parse_dates=["start_date", "end_date"])
    ch = pd.read_csv(PIT / "source" / "changes.csv", parse_dates=["date"])
    ren = {(r.ticker, r.date): r.related for r in
           ch[(ch.action == "remove") & (ch.reason == "rename") & ch.related.notna()].itertuples()}
    rows = []
    for r in iv[iv.end_date.isna() | (iv.end_date > START)].itertuples():
        chain, t, end = [r.ticker], r.ticker, r.end_date
        while pd.notna(end) and (t, end) in ren:
            t = ren[(t, end)]
            nxt = iv[(iv.ticker == t) & (iv.start_date == end)]
            if t in chain or nxt.empty:
                break
            chain.append(t)
            end = nxt.end_date.iloc[0]
        rows.append({"ticker": norm(r.ticker), "company": r.company, "start": r.start_date, "end": r.end_date,
                     "names": [norm(x) for x in reversed(chain)]})
    return pd.DataFrame(rows)


def bar_ranges() -> dict[str, tuple]:
    out = {}
    for folder in (OLD, PIT / "bars"):
        for p in folder.glob("*.csv"):
            try:
                d = pd.read_csv(p, usecols=["date"]).date
            except ValueError:
                continue
            if len(d):
                a, b = pd.Timestamp(d.iloc[0]), pd.Timestamp(d.iloc[-1])
                if p.stem not in out or a < out[p.stem][0]:
                    out[p.stem] = (a, b, str(p.relative_to(ROOT)))
    return out


def match(sp: pd.DataFrame, have: dict) -> pd.DataFrame:
    """Best series per spell and the share of the spell (after START) it covers."""
    last = max(v[1] for v in have.values())
    best = []
    for r in sp.itertuples():
        a, b = max(r.start, START), min(r.end if pd.notna(r.end) else last, last)
        pick, share = None, 0.0
        for n in r.names:
            if n in have:
                lo, hi = max(a, have[n][0]), min(b, have[n][1])
                s = max(0.0, (hi - lo).days / max(1, (b - a).days))
                if s > share + 0.02:
                    pick, share = n, min(1.0, s)
        best.append((pick, round(share, 3)))
    sp = sp.copy()
    sp["series"], sp["covered"] = [x[0] for x in best], [x[1] for x in best]
    return sp


def download(symbols: list[str]) -> tuple[int, list[str]]:
    import yfinance as yf
    ok, none = 0, []
    for i in range(0, len(symbols), 40):
        part = symbols[i:i + 40]
        df = yf.download(part, start="2008-06-01", auto_adjust=True, group_by="ticker", threads=4, progress=False)
        for s in part:
            try:
                d = df[s].dropna(subset=["Close"])
            except KeyError:
                d = pd.DataFrame()
            if len(d) < 30:
                none.append(s)
                continue
            d = d[["Open", "High", "Low", "Close", "Volume"]].rename(columns=str.lower)
            d.index = pd.to_datetime(d.index).strftime("%Y-%m-%d")
            d.to_csv(PIT / "bars" / f"{s}.csv", index_label="date")
            ok += 1
        time.sleep(1)
    return ok, none


def report(sp: pd.DataFrame) -> None:
    for y in range(2010, 2027):
        t = pd.Timestamp(y, 6, 30)
        m = sp[(sp.start <= t) & (sp.end.isna() | (sp.end > t))]
        ok = (m.covered >= 0.95).sum()
        print(f"{y}: members {len(m)}, full prices {ok}, partial {((m.covered > 0) & (m.covered < .95)).sum()}, "
              f"none {(m.covered == 0).sum()} ({(m.covered == 0).mean():.0%})")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--report", action="store_true")
    a = ap.parse_args()
    sp = match(spells(), bar_ranges())
    print("== with the old files, renames linked")
    report(sp)
    if not a.report:
        tried = PIT / "not_on_yahoo.json"
        skip = set(json.loads(tried.read_text())) if tried.exists() else set()
        want = sorted({n for r in sp[sp.covered < 0.95].itertuples() for n in r.names} - skip
                      - {p.stem for p in (PIT / "bars").glob("*.csv")})
        ok, none = download(want)
        tried.write_text(json.dumps(sorted(skip | set(none))))
        print(f"asked Yahoo for {len(want)}: {ok} found, {len(none)} not found")
        sp = match(spells(), bar_ranges())
        print("== after the download")
        report(sp)
    sp.assign(names=sp.names.str.join(" ")).to_csv(PIT / "spells.csv", index=False)


if __name__ == "__main__":
    main()
