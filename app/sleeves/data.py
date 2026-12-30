"""Price history for the monthly sleeves (momentum, VAA).

Daily adjusted closes from Yahoo Finance in one batched download (blocking; call it through
``asyncio.to_thread``). Orders still go to Webull; Yahoo is only used to rank.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pandas as pd

log = logging.getLogger("app.sleeves")
SP500_FILE = Path(__file__).with_name("sp500.txt")


def to_yahoo(sym: str) -> str:
    """Yahoo spells share classes with a dash (BRK-B)."""
    return str(sym).upper().replace(".", "-")


def to_broker(sym: str) -> str:
    """Webull spells share classes with a dot (BRK.B); sleeves use this form everywhere but Yahoo downloads."""
    return str(sym).upper().replace("-", ".")


def sp500_symbols() -> list[str]:
    return [ln.strip().upper() for ln in SP500_FILE.read_text(encoding="utf-8").splitlines()
            if ln.strip() and not ln.startswith("#")]


def drop_incomplete_today(df: pd.DataFrame, at=None) -> pd.DataFrame:
    """Drop a row dated today (ET) while that day's session has not closed: rank on the last
    COMPLETED daily bar."""
    from .. import market
    if df is None or df.empty:
        return df
    now = at or market.now_et()
    today = now.date()
    last = pd.Timestamp(df.index[-1]).date()
    close = market.session_close(today)
    if last == today and close is not None and now.time() < close:
        return df.iloc[:-1]
    return df


def clean_closes(df: pd.DataFrame, at=None) -> pd.DataFrame:
    """Completed bars only, forward-filling at most one missing value per series."""
    if df is None or df.empty:
        return df
    return drop_incomplete_today(df, at).ffill(limit=1)


def daily_closes(symbols: list[str], period: str = "18mo") -> pd.DataFrame:
    """Adjusted daily closes, index ascending, one column per symbol (missing ones dropped)."""
    import yfinance as yf
    syms = sorted(set(symbols))
    if not syms:
        return pd.DataFrame()
    raw = yf.download(syms, period=period, interval="1d", auto_adjust=True, progress=False,
                      threads=True, group_by="column")
    if raw is None or raw.empty:
        return pd.DataFrame()
    close = raw["Close"] if isinstance(raw.columns, pd.MultiIndex) else raw[["Close"]].rename(
        columns={"Close": syms[0]})
    close = close.dropna(how="all").sort_index()
    close.columns = [str(c).upper() for c in close.columns]
    missing = sorted(set(syms) - set(close.columns[close.notna().any()]))
    if missing:
        log.info("sleeve data: no Yahoo history for %d symbol(s): %s", len(missing), ", ".join(missing[:20]))
    return clean_closes(close.dropna(axis=1, how="all"))


def last_prices(symbols: list[str], at=None) -> dict[str, float]:
    """Latest known price per symbol (unadjusted), for PRICING orders (not ranking).

    Unlike ``daily_closes`` this keeps today's in-progress bar. While the regular session is open a
    symbol whose last bar is not dated today (ET) is skipped, so nothing is priced off yesterday's close.
    """
    import yfinance as yf
    from .. import market
    syms = sorted({to_yahoo(x) for x in symbols})
    if not syms:
        return {}
    raw = yf.download(syms, period="5d", interval="1d", auto_adjust=False, progress=False,
                      ignore_tz=True, threads=True, group_by="column")
    if raw is None or raw.empty:
        return {}
    close = raw["Close"] if isinstance(raw.columns, pd.MultiIndex) else raw[["Close"]].rename(
        columns={"Close": syms[0]})
    close = close.sort_index()
    close.columns = [str(c).upper() for c in close.columns]
    now = at or market.now_et()
    core = market.order_session(now) == "CORE"
    today = now.date()
    out: dict[str, float] = {}
    for sym in close.columns:
        col = close[sym].dropna()
        if not len(col):
            continue
        if core and pd.Timestamp(col.index[-1]).date() != today:
            continue
        v = float(col.iloc[-1])
        if v > 0:
            out[to_broker(sym)] = v
    return out


def daily_ohlc(symbols: list[str], period: str = "18mo") -> dict[str, pd.DataFrame]:
    """Adjusted daily opens and closes: {"open": DataFrame, "close": DataFrame}, same layout as daily_closes."""
    import yfinance as yf
    syms = sorted(set(symbols))
    empty = {"open": pd.DataFrame(), "close": pd.DataFrame()}
    if not syms:
        return empty
    raw = yf.download(syms, period=period, interval="1d", auto_adjust=True, progress=False,
                      threads=True, group_by="column")
    if raw is None or raw.empty:
        return empty
    out = {}
    for key, col in (("open", "Open"), ("close", "Close")):
        df = raw[col] if isinstance(raw.columns, pd.MultiIndex) else raw[[col]].rename(columns={col: syms[0]})
        df = df.dropna(how="all").sort_index()
        df.columns = [str(c).upper() for c in df.columns]
        out[key] = df.dropna(axis=1, how="all")
    return out


def dividends(symbols: list[str], after: str, upto: str) -> list[tuple[str, str, float]]:
    """(symbol, ex-date, cash per share) with after < ex-date <= upto (ISO dates), from Yahoo."""
    import yfinance as yf
    out = []
    for sym in sorted(set(symbols)):
        for ts, amount in yf.Ticker(sym).dividends.items():
            day = ts.date().isoformat()
            if after < day <= upto and amount > 0:
                out.append((sym, day, float(amount)))
    return out


def daily_ohlcv(symbols: list[str], period: str = "2y") -> dict[str, pd.DataFrame]:
    """Adjusted daily bars: {"open","high","low","close","volume"} DataFrames, same layout as daily_closes."""
    import yfinance as yf
    syms = sorted(set(symbols))
    keys = (("open", "Open"), ("high", "High"), ("low", "Low"), ("close", "Close"), ("volume", "Volume"))
    empty = {k: pd.DataFrame() for k, _ in keys}
    if not syms:
        return empty
    raw = yf.download(syms, period=period, interval="1d", auto_adjust=True, progress=False,
                      threads=True, group_by="column")
    if raw is None or raw.empty:
        return empty
    out = {}
    for key, col in keys:
        df = raw[col] if isinstance(raw.columns, pd.MultiIndex) else raw[[col]].rename(columns={col: syms[0]})
        df = df.dropna(how="all").sort_index()
        df.columns = [str(c).upper() for c in df.columns]
        out[key] = df.dropna(axis=1, how="all")
    return out
