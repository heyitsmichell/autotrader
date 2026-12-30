"""12-1 momentum: top-n by close[-22]/close[-253]-1 (matches rotation_lab mom_12_1)."""
from __future__ import annotations

import logging

import pandas as pd

log = logging.getLogger("app.sleeves")


def scores(closes: pd.DataFrame) -> pd.Series:
    """12-1 return per symbol; NaN where the history has a gap at a needed day."""
    closes = closes.ffill(limit=1)
    return (closes.shift(21) / closes.shift(252) - 1).iloc[-1]


def unranked(closes: pd.DataFrame, symbols) -> list[str]:
    """The ``symbols`` that cannot be ranked: no column in ``closes``, or no score."""
    ok = set() if closes is None or closes.empty else set(scores(closes).dropna().index)
    return sorted(set(symbols) - ok)


def targets(closes: pd.DataFrame, n: int = 10) -> dict[str, float]:
    if closes is None or closes.empty:
        return {}
    score = scores(closes)
    dropped = sorted(score[score.isna()].index)
    if dropped:
        log.info("momentum: excluded %d symbol(s) with missing data: %s", len(dropped), ", ".join(map(str, dropped[:20])))
    score = score.dropna()
    if n <= 0 or len(score) < n:
        return {}
    top = score.sort_values(ascending=False, kind="stable").index[:n]
    return {str(s): 1.0 / n for s in top}
