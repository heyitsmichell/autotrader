"""Target-weight rebalance diff and order chunking (pure)."""
from __future__ import annotations

import math


def missing_prices(holdings, targets, prices):
    """Held or target symbols (held qty > 0 or target weight > 0) with no usable price."""
    out = []
    for sym in sorted(set(holdings) | set(targets)):
        if not (float(holdings.get(sym, 0) or 0) > 0 or float(targets.get(sym, 0) or 0) > 0):
            continue
        px = prices.get(sym)
        if not px or px <= 0:
            out.append(sym)
    return out


def floor_dec(x, d):
    return math.floor(x * 10 ** d + 1e-9) / 10 ** d


def diff(holdings, targets, equity, prices, min_trade_usd=1000, band_pct=0,
         fractional=False, decimals=4, whole_only=frozenset()):
    sells, buys = [], []
    for sym in sorted(set(holdings) | set(targets)):
        px = prices.get(sym)
        if not px or px <= 0:
            continue
        held = round(float(holdings.get(sym, 0) or 0), 6)
        w = targets.get(sym, 0.0)
        if w <= 0:
            tgt = 0
        elif fractional and sym not in whole_only:
            tgt = floor_dec(equity * w / px, decimals)
        else:
            tgt = math.floor(equity * w / px)   # whole shares for buys
        delta = round(tgt - held, 6)
        if delta == 0:
            continue
        if fractional and delta < 0:
            q = floor_dec(abs(delta), decimals)
            if q < 10 ** -decimals - 1e-12:
                continue                        # dust: nothing sellable at this precision
            delta = -q
        if sym in targets:  # symbols dropped from targets are full sells regardless of thresholds
            if abs(delta * px) < min_trade_usd:
                continue
            if band_pct > 0 and equity > 0 and abs(held * px / equity - w) < band_pct / 100:
                continue
        (buys if delta > 0 else sells).append((sym, "BUY" if delta > 0 else "SELL", abs(delta)))
    return sells + buys


def chunks(qty, price, max_order_usd, max_order_qty):
    if qty <= 0:
        return []
    cap = qty
    if max_order_qty and max_order_qty > 0:
        cap = min(cap, int(max_order_qty))
    if max_order_usd and max_order_usd > 0 and price > 0:
        cap = min(cap, int(max_order_usd // price))
    cap = max(1, cap)
    out = [cap] * (qty // cap)
    if qty % cap:
        out.append(qty % cap)
    return out


def frac_chunks(qty, unit, cap_usd, max_qty, decimals):
    """Split a fractional quantity under the per-order share and dollar caps."""
    cap = qty
    if max_qty and max_qty > 0:
        cap = min(cap, max_qty)
    if cap_usd and cap_usd > 0 and unit > 0:
        cap = min(cap, floor_dec(cap_usd / unit, decimals))
    cap = floor_dec(cap, decimals)
    if cap <= 0 or qty <= 0:
        return []
    minq = 10 ** -decimals
    out, rest = [], floor_dec(qty, decimals)   # never more than qty
    while rest >= cap - 1e-9 and rest > 0:
        out.append(round(cap, decimals))
        rest = round(rest - cap, decimals)
    if rest > 0:
        out.append(round(rest, decimals))
    return [q for q in out if q >= minq - 1e-12]


def chunks_usd(amount, cap_usd):
    """Split a dollar amount into pieces of at most cap_usd (floored to cents)."""
    amount = math.floor(amount * 100 + 1e-6) / 100
    if amount <= 0:
        return []
    if not cap_usd or cap_usd <= 0 or amount <= cap_usd:
        return [amount]
    cap = math.floor(cap_usd * 100) / 100
    n = math.ceil(amount / cap - 1e-9)
    piece = math.floor(amount / n * 100 + 1e-6) / 100
    out = [piece] * (n - 1)
    out.append(round(amount - piece * (n - 1), 2))
    return out


FRACTIONAL_REST_HEADROOM = 0.97


def split_buy(dollars, price, buffer_pct=0.0, min_usd=5.0):
    """Split a fractional-account BUY of ``dollars`` into (whole shares, remainder dollars or None).

    Webull: fractional orders are MARKET and an AMOUNT order must be below one share's price and
    at least ``min_usd``. The whole part is sized with the MARKET guard buffer so it fits."""
    if dollars <= 0 or price <= 0:
        return 0, None
    whole = int(math.floor(dollars / (price * (1 + buffer_pct / 100)) + 1e-9))
    rest = dollars - whole * price
    if rest >= price:                       # rounding: keep it strictly below one share
        rest = price - 0.01
    rest = min(rest, price * FRACTIONAL_REST_HEADROOM)   # a cent of Yahoo/Webull drift must not reach 1 share
    rest = math.floor(rest * 100 + 1e-6) / 100
    if rest < min_usd or rest >= price:
        return whole, None
    return whole, rest


def split_sell(qty, price, decimals=4, full_exit=False, min_usd=5.0):
    """Split a SELL of ``qty`` shares into (whole shares, fractional rest or 0.0, rest_below_min).

    The rest is 0 < r < 1 shares. Below ``min_usd`` it is skipped for a trim and still attempted
    for a full exit (``rest_below_min`` is then True so the caller can write it off if refused)."""
    whole = int(math.floor(qty + 1e-9))
    rest = floor_dec(max(0.0, qty - whole), decimals)
    if rest <= 0:
        return whole, 0.0, False
    below = rest * price < min_usd
    if below and not full_exit:
        return whole, 0.0, False
    return whole, rest, below
