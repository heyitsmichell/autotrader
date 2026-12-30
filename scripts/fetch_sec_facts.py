"""Company accounts from SEC XBRL with their filing dates, for past and present S&P 500 members (research only).

    python scripts/fetch_sec_facts.py [--limit N]     # resumes; one file per company in data/pit/facts

Every row keeps ``filed``: a backtest may use a number only after that date. About 5 requests a second
(SEC allows 10); a company without a known CIK is listed in data/pit/no_cik.csv, not guessed.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import json
import re
import time
import urllib.error
import urllib.request
from pathlib import Path

import pandas as pd

PIT = Path(__file__).resolve().parents[1] / "data" / "pit"
FACTS = PIT / "facts"
UA = {"User-Agent": "research-client/1.0", "Accept-Encoding": "gzip"}
TAGS = ["NetIncomeLoss", "ProfitLoss", "OperatingIncomeLoss", "GrossProfit",
        "Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax", "SalesRevenueNet",
        "NetCashProvidedByUsedInOperatingActivities",
        "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations",
        "PaymentsToAcquirePropertyPlantAndEquipment", "InterestExpense",
        "Assets", "Liabilities", "StockholdersEquity",
        "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
        "LongTermDebt", "LongTermDebtNoncurrent", "LongTermDebtCurrent", "DebtCurrent", "ShortTermBorrowings",
        "CashAndCashEquivalentsAtCarryingValue"]


def get(url: str) -> bytes:
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=60) as r:
        b = r.read()
        return gzip.decompress(b) if r.headers.get("Content-Encoding") == "gzip" else b


def _key(name: str) -> str:
    """Company name without punctuation and legal endings, for exact comparison only."""
    n = re.sub(r"\(.*?\)|/.*$", " ", str(name).lower()).replace("&", " and ")
    n = re.sub(r"[^a-z0-9 ]", "", n.replace("-", " ").replace(".", ""))
    drop = {"the", "inc", "corp", "corporation", "co", "company", "companies", "plc", "ltd", "limited", "llc", "lp",
            "nv", "sa", "and", "group", "holdings", "holding", "incorporated", "new"}
    return " ".join(w for w in n.split() if w not in drop)


def names() -> dict[str, set[int]]:
    """Name key -> CIKs of every company that reported total assets at a year end (SEC frames)."""
    cache = PIT / "sec_names.json"
    if cache.exists():
        return {k: set(v) for k, v in json.loads(cache.read_text()).items()}
    out: dict[str, set[int]] = {}
    for y in range(2009, 2026):
        for q in ("Q2I", "Q4I"):
            try:
                rows = json.loads(get(f"https://data.sec.gov/api/xbrl/frames/us-gaap/Assets/USD/CY{y}{q}.json"))["data"]
            except urllib.error.HTTPError as e:
                print("frame", y, q, e.code)
                continue
            for r in rows:
                out.setdefault(_key(r["entityName"]), set()).add(int(r["cik"]))
            time.sleep(0.2)
    cache.write_text(json.dumps({k: sorted(v) for k, v in out.items()}))
    return out


def ciks() -> tuple[dict[int, str], list[dict], list[dict]]:
    """CIK -> ticker from the current member list and SEC's ticker file (when it answers)."""
    cur = pd.read_csv(PIT / "source" / "current.csv")
    by = {str(t).replace(".", "-"): int(c) for t, c in zip(cur["Symbol"], cur["CIK"])}
    try:
        for r in json.loads(get("https://www.sec.gov/files/company_tickers.json")).values():
            by.setdefault(r["ticker"], int(r["cik_str"]))
    except (urllib.error.URLError, ValueError) as e:
        print("SEC ticker file not available:", e)
    out, missing, links, by_name = {}, [], [], names()
    for r in pd.read_csv(PIT / "spells.csv").itertuples():
        live = isinstance(r.series, str) and r.covered > 0
        # A delisted ticker may belong to another company today: use it only when its prices cover the spell.
        hit = next((by[n] for n in str(r.names).split() if n in by and (live or pd.isna(r.end))), None)
        if not hit and len(by_name.get(_key(r.company), ())) == 1:      # one company of that name, or none
            hit = next(iter(by_name[_key(r.company)]))
        if hit:
            out[hit] = r.ticker
            links.append({"ticker": r.ticker, "start": r.start, "cik": hit})
        else:
            missing.append({"ticker": r.ticker, "company": r.company, "start": r.start, "end": r.end,
                            "has_prices": live})
    return out, missing, links


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--limit", type=int, default=0)
    a = ap.parse_args()
    FACTS.mkdir(parents=True, exist_ok=True)
    want, missing, links = ciks()
    pd.DataFrame(links).to_csv(PIT / "cik_links.csv", index=False)
    pd.DataFrame(missing).to_csv(PIT / "no_cik.csv", index=False)
    todo = [c for c in want if not (FACTS / f"{c}.csv.gz").exists()]
    todo = todo[:a.limit] if a.limit else todo
    print(f"companies with a CIK {len(want)}, without {len(missing)}, to fetch {len(todo)}", flush=True)
    bad = 0
    for i, c in enumerate(todo):
        t0 = time.monotonic()
        try:
            g = json.loads(get(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{c:010d}.json"))["facts"].get("us-gaap", {})
        except urllib.error.HTTPError as e:
            if e.code in (403, 429):
                raise SystemExit(f"SEC refused ({e.code}) after {i} companies: stopped, run again later")
            bad += 1
            print("no facts:", want[c], e.code, flush=True)
            continue
        except (urllib.error.URLError, TimeoutError) as e:
            bad += 1
            print("failed:", want[c], e, flush=True)
            continue
        tmp = FACTS / f"{c}.tmp"
        with gzip.open(tmp, "wt", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["tag", "start", "end", "val", "form", "fp", "filed"])
            for tag in TAGS:
                for x in g.get(tag, {}).get("units", {}).get("USD", []):
                    w.writerow([tag, x.get("start", ""), x["end"], x["val"], x.get("form"), x.get("fp"), x["filed"]])
        tmp.replace(FACTS / f"{c}.csv.gz")
        if i % 100 == 99:
            print(i + 1, "done", flush=True)
        time.sleep(max(0.0, 0.2 - (time.monotonic() - t0)))
    print("finished,", bad, "without facts", flush=True)


if __name__ == "__main__":
    main()
