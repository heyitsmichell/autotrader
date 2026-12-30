""""Is it working?" scorecard: each strategy against its backtest, against SPY, and against luck.

Read-only. Everything comes from rows already in the database plus the packaged reference returns.
"""
from __future__ import annotations

import math
from datetime import timedelta
from statistics import NormalDist

from .learning import _entry_day
from .market import now_et, now_utc
from .sleeves import analytics, registry

MIN_DAYS = 126            # about six months of trading days before a verdict
T_CLEAR = 2.0             # daily excess return over SPY must be this many standard errors from zero
LUCK_PASS = 0.95
# Ideas backtested in the research labs: trials_registry.csv (1,261 rows) + 304 earlier rotation trials.
# The registry stays on the research PC, so the count is kept here; raise it when more trials are run.
TRIALS = 1565
TRIAL_SR_VAR = 1.728e-04  # variance of the daily Sharpe across trials (rotation lab report)
MISSED_DAYS = 90

_REASONS = (              # first match wins; the text is what the risk checks write into proposals.reason
    ("daily loss limit", "Daily loss limit"),
    ("kill switch", "Kill switch"),
    ("bid/ask spread", "Price gap too wide after hours"),
    ("No extended-hours price", "No after-hours price"),
    ("buying power", "Not enough cash"),
    ("MAX_ADDS", "Position already full"),
    ("broker rejected", "Rejected by Webull"),
    ("preview failed", "Rejected by Webull"),
)


def luck_adjusted(rets: list[float], trials: int = TRIALS, sr_var: float = TRIAL_SR_VAR) -> float | None:
    """Deflated Sharpe (Bailey & Lopez de Prado): chance the edge is real given how many ideas were tried."""
    n = len(rets)
    if n < 50 or trials < 2:
        return None
    m = sum(rets) / n
    sd = math.sqrt(sum((r - m) ** 2 for r in rets) / n)
    if sd == 0:
        return None
    sr, g, nd = m / sd, 0.5772156649, NormalDist()
    best_by_luck = math.sqrt(sr_var) * ((1 - g) * nd.inv_cdf(1 - 1 / trials)
                                        + g * nd.inv_cdf(1 - 1 / (trials * math.e)))
    skew = sum(((r - m) / sd) ** 3 for r in rets) / n
    kurt = sum(((r - m) / sd) ** 4 for r in rets) / n
    den = math.sqrt(max(1 - skew * sr + (kurt - 1) / 4 * sr ** 2, 1e-9))
    return nd.cdf((sr - best_by_luck) * math.sqrt(n - 1) / den)


def versus_spy(rows: list[dict], sid: str) -> dict:
    """Cumulative return of the sleeve and of SPY over the same days, and how clear the difference is."""
    pts = [(r[sid], r["spy"]) for r in rows if r.get(sid) and r.get("spy")]
    out = {"days": max(len(pts) - 1, 0), "ret": None, "spy_ret": None, "t": None}
    if len(pts) < 2:
        return out
    out["ret"] = pts[-1][0] / pts[0][0] - 1
    out["spy_ret"] = pts[-1][1] / pts[0][1] - 1
    ex = [(b[0] / a[0]) - (b[1] / a[1]) for a, b in zip(pts, pts[1:])]
    if len(ex) >= 20:
        m = sum(ex) / len(ex)
        sd = math.sqrt(sum((x - m) ** 2 for x in ex) / (len(ex) - 1))
        out["t"] = m / sd * math.sqrt(len(ex)) if sd > 0 else None
    return out


def verdict(vs: dict, band: dict) -> tuple[str, str]:
    """(code, sentence). A result below the backtest range is flagged even before six months are up."""
    days = vs["days"]
    if days < 1:
        return "none", "No money in it yet."
    if band.get("status") == "below":
        return "below", "Doing worse than the backtest said was likely. Do not add money."
    if days < MIN_DAYS:
        return "early", f"Too early to tell: {days} of {MIN_DAYS} trading days."
    t = vs["t"]
    if t is not None and t >= T_CLEAR:
        return "yes", "Beating SPY by more than luck would explain."
    if t is not None and t <= -T_CLEAR:
        return "no", "Losing to SPY by more than bad luck would explain."
    return "unclear", "No clear difference from simply holding SPY."


def _bucket(row: dict) -> str | None:
    if row["status"] == "placed":
        return "Order never filled"
    reason = row.get("reason") or ""
    if reason.startswith("Working entry"):      # already being bought: not a missed trade
        return None
    return next((label for key, label in _REASONS if key in reason), "Other")


def missed_trades(rows: list[dict]) -> dict:
    """Buy ideas that never became a position, one per symbol and day (blocked ideas repeat all day)."""
    def key(r):
        return r["symbol"], _entry_day(r["created_at"])

    bought = {key(r) for r in rows if (r.get("quantity_filled") or 0) > 0}
    seen: dict[tuple, tuple[str, dict]] = {}
    for r in rows:
        k = key(r)
        if k in bought or r["status"] in ("pending", "submitting", "unknown"):
            continue
        label = _bucket(r)
        if label and k not in seen:
            seen[k] = (label, r)
    groups: dict[str, list[dict]] = {}
    for label, r in seen.values():
        groups.setdefault(label, []).append(r)

    def summary(items: list[dict]) -> dict:
        done = [r for r in items if r.get("ret_5d") is not None and r.get("spy_5d") is not None]
        n = len(done)
        return {"n": len(items), "scored": n,
                "avg_ret_5d": round(sum(r["ret_5d"] for r in done) / n, 2) if n else None,
                "avg_vs_spy_5d": round(sum(r["ret_5d"] - r["spy_5d"] for r in done) / n, 2) if n else None}

    return {"bought": len(bought), **summary([r for _, r in seen.values()]),
            "reasons": sorted(({"reason": k, **summary(v)} for k, v in groups.items()),
                              key=lambda x: -x["n"])}


def _from_first_trade(db, rows: list[dict]) -> list[dict]:
    """Blank each sleeve's leading all-cash days (money moved in later is restated into those older rows).

    A day is all cash only when `invested` is exactly 0; unknown (swing) days are kept."""
    starts = db._rows("SELECT sleeve, MIN(CASE WHEN invested IS NULL OR invested != 0 THEN day END) AS start "
                      "FROM sleeve_equity WHERE ns=? GROUP BY sleeve", db._sleeve_ns)
    for x in starts:
        for row in rows:
            if x["start"] is None or row["day"] < x["start"]:
                row.pop(x["sleeve"], None)
    return rows


def build_scorecard(db) -> dict:
    rows = _from_first_trade(db, db.sleeve_equity_series(3650))
    out = []
    for s in registry.SLEEVES:
        band = analytics.band_for(s.id, [(r["day"], r.get(s.id) or None) for r in rows])
        last = band["points"][-1] if band["points"] else {}
        vs = versus_spy(rows, s.id)
        code, text = verdict(vs, band)
        if code == "none" and last:
            text = "Just started: no full trading day yet."
        try:
            luck = luck_adjusted([r for _, r in analytics.load_reference_returns(s.id)])
        except (OSError, ValueError, KeyError):
            luck = None
        out.append({"id": s.id, "name": s.name, "color_slot": s.color_slot, "verdict": code, "text": text, **vs,
                    "min_days": MIN_DAYS, "low": last.get("p5"), "high": last.get("p95"),
                    "range_status": band["status"], "luck": luck,
                    "luck_pass": None if luck is None else luck >= LUCK_PASS})
    since = (now_utc() - timedelta(days=MISSED_DAYS)).isoformat(timespec="seconds")
    return {"as_of": now_et().isoformat(timespec="seconds"), "trials": TRIALS, "luck_needed": LUCK_PASS,
            "strategies": out, "missed": {"days": MISSED_DAYS, **missed_trades(db.buy_ideas_since(since))}}
