"""SleeveManager mixin: monthly rebalance step (momentum/VAA)."""
from __future__ import annotations

from ._common import *  # noqa: F401,F403


def distinct_chunks(pieces: list[int]) -> list[int]:
    """Make every whole-share chunk of one split a different size: Webull refuses an equal order for the
    same symbol and side as DUPLICATE_ORDER (HTTP 417).

    The largest piece is the per-order cap (share and dollar caps already applied). The sum is unchanged
    and more pieces are used only when needed. Returned unchanged when already distinct, or when no
    distinct split exists (more than cap * (cap + 1) / 2 shares)."""
    if len(set(pieces)) == len(pieces):
        return pieces
    total, cap, k = sum(pieces), max(pieces), len(pieces)
    while k <= cap and k * cap - k * (k - 1) // 2 < total:
        k += 1
    if k > cap or k * (k + 1) // 2 > total:
        return pieces
    down, extra = divmod(k * cap - k * (k - 1) // 2 - total, k)
    return [cap - i - down - (i >= k - extra) for i in range(k)]


class RebalanceMixin:
    # ------------------------------------------------------------------ momentum / VAA
    def _due_month(self, sid: str) -> bool:
        st = self.db.sleeve_state(sid) or {}
        last = st.get("last_rebalance")
        if not last:
            return True
        d = datetime.fromisoformat(last).date()
        today = now_et().date()
        return (d.year, d.month) != (today.year, today.month)

    async def _targets(self, sid: str) -> dict[str, float] | None:
        st = self.db.sleeve_state(sid) or {}
        meta = _meta(st)
        month = now_et().strftime("%Y-%m")
        if meta.get("targets_month") == month and meta.get("targets") is not None:
            from . import data as _d
            return {_d.to_broker(k): v for k, v in meta["targets"].items()}
        if time.monotonic() < self._retry_after.get(sid, 0):
            return None
        from . import data
        if sid == "momentum":
            syms = data.sp500_symbols()
            closes = await asyncio.to_thread(data.daily_closes, syms)
            got = 0 if closes is None else len(getattr(closes, "columns", []))
            if syms and got < 0.9 * len(syms):
                # M18: partial download would rank a shrunken universe; don't cache the month.
                self._retry_after[sid] = time.monotonic() + 1800
                self.db.log("warn", f"Sleeve {sid}: downloaded {got}/{len(syms)} symbols (<90%); "
                                    "targets not cached, retrying in 30 min")
                return None
            # a held stock that cannot be ranked would drop out of the targets and be sold: wait instead
            held = {h["symbol"] for h in self.db.sleeve_holdings(sid) if h["kind"] == "stock" and h["qty"] > 0}
            gaps = momentum.unranked(closes, [x for x in syms if data.to_broker(x) in held])
            if gaps:
                self._retry_after[sid] = time.monotonic() + 1800
                self.db.log("warn", f"Sleeve {sid}: no usable price history for held {', '.join(gaps)}; "
                                    "rebalance waits, retrying in 30 min",
                            alert=self._once_per_day(f"sleeve_history_gap:{sid}"))
                return None
            tg = momentum.targets(closes, n=int(self.s.sleeve_momentum_n))
        else:
            closes = await asyncio.to_thread(data.daily_closes, VAA_SYMBOLS)
            tg = vaa.targets(closes)
        if not tg:
            self._retry_after[sid] = time.monotonic() + 1800
            self.db.log("warn", f"Sleeve {sid}: could not compute targets (price history missing); "
                                "retrying in 30 min")
            return None
        tg = {data.to_broker(k): v for k, v in tg.items()}   # Webull spells BRK-B as BRK.B
        meta.update({"targets": tg, "targets_month": month, "passes": 0, "refused": 0,
                     "targets_at": now_utc().isoformat(timespec="seconds")})
        self.db.upsert_sleeve_state(sid, meta=meta)
        return tg

    async def _rebalance_step(self, sid: str, values: dict, snap: dict) -> None:
        st = self.db.sleeve_state(sid) or {}
        if st.get("paused") or not self._due_month(sid) or self.eng.kill_switch:
            return
        if time.monotonic() < self._unsent_retry_after.get(sid, 0):
            return
        holdings = {h["symbol"]: float(h["qty"]) for h in self.db.sleeve_holdings(sid) if h["kind"] == "stock"}
        if not holdings and (values.get(sid, {}).get("equity") or self._cash(sid)) < self.s.sleeve_min_trade_usd:
            return                              # nothing to rebalance (e.g. VAA waiting at $0): no quotes
        tg = await self._targets(sid)
        if tg is None:
            return
        meta = _meta(self.db.sleeve_state(sid))
        prices = {}
        await self._prefetch_prices(set(tg) | set(holdings), snap, force=True)
        for sym in set(tg) | set(holdings):
            p = await self._price(sym, snap)
            if p:
                prices[sym] = p
        missing = rebalance.missing_prices(holdings, tg, prices)
        if missing:
            self.db.log("warn", f"Sleeve {sid}: no price for {', '.join(missing)}; "
                                "rebalance deferred, retrying next tick")
            return
        equity = values.get(sid, {}).get("equity") or self._cash(sid)
        tgt = self.target_equity()
        size_eq = min(equity, tgt) if tgt else equity
        frac = bool(self.s.sleeve_fractional)
        dec = int(self.s.sleeve_fractional_decimals)
        whole_only = set(self.db.get_kv(f"sleeve_whole_only:{sid}") or [])
        if frac:
            # dust write-off: a dropped symbol with less than one tradable unit left would block
            # every later pass (nothing sellable); remove it from the sleeve book
            for sym in sorted(set(holdings) - set(tg)):
                q0 = holdings[sym]
                if 0 < q0 and (q0 < 10 ** -dec - 1e-12 or q0 * prices[sym] < 0.01):
                    self.db.set_sleeve_holding(sid, sym, "stock", 0, None)
                    del holdings[sym]
                    self._event(sid, "dust", f"Wrote off {q0:g} {sym} (below the minimum order size)")
                    self.db.log("info", f"Sleeve {sid}: wrote off dust {q0:g} {sym}")
        trades = rebalance.diff(holdings, tg, size_eq * 0.995, prices, self.s.sleeve_min_trade_usd,
                                fractional=frac, decimals=dec, whole_only=whole_only)
        top = ", ".join(f"{k} {v:.0%}" for k, v in sorted(tg.items(), key=lambda kv: -kv[1]))
        refused = meta.get("refused", 0) >= MAX_REFUSED_PER_MONTH
        used_up = bool(trades) and (refused or meta.get("passes", 0) >= MAX_PASSES_PER_MONTH)
        if not trades or used_up:
            self.db.upsert_sleeve_state(sid, last_rebalance=now_utc().isoformat(timespec="seconds"))
            if used_up:
                self.db.log("warn", f"Sleeve {sid}: rebalance stopped after "
                                    + (f"{MAX_REFUSED_PER_MONTH} refused tries " if refused
                                       else f"{MAX_PASSES_PER_MONTH} passes ") +
                                    f"with {len(trades)} trade(s) not done; partly rebalanced", alert=True)
                self._event(sid, "rebalance", f"Partly rebalanced ({len(trades)} trade(s) not done) toward {top}"[:200])
            else:
                self.db.log("info", f"Sleeve {registry.get(sid).name}: rebalanced to " + top)
                self._event(sid, "rebalance", f"Rebalanced to {top}"[:200])
            if tgt and equity - tgt >= 1 and not self.sole_sleeve():
                self.release_cash(sid, min(self._cash(sid), equity - tgt), "above target after the rebalance")
            return
        sells = [t for t in trades if t[1] == "SELL"]
        if sells:                               # sells first; buys in a later pass, from the cash raised
            sent = 0
            for sym, side, qty in sells:
                qty = self._sellable(sid, sym, qty, snap)
                if qty <= 0:
                    continue
                sent += await self._send_chunks(sid, sym, side, qty, prices[sym], "rebalance",
                                                full_exit=sym not in tg)
            if sent:
                meta["passes"] = meta.get("passes", 0) + 1
                self.db.upsert_sleeve_state(sid, meta=meta)
                self._live_rebalance_alert(sid, trades, prices)
                return
            self._none_went_out(sid, meta, f"none of the {len(sells)} rebalance sell(s) went out")
            if not frac:
                return
            # fractional: nothing sellable went out (caps too small); do not block the buys forever
            trades = [t for t in trades if t[1] == "BUY"]
            if not trades:
                return
        if getattr(self, "capital_hold", None):
            return
        try:
            bp = await _fresh_buying_power(self.s, self.broker)
        except ValueError as exc:
            self._warn_once(sid, f"Sleeve {sid}: buys not sent: {exc}")
            return
        cash = self._cash(sid)
        need = sum(q * prices[s] * (1 + OFFSET_BPS / 1e4) for s, _, q in trades)
        budget = cash if bp is None else min(cash, max(0.0, bp))
        if budget < min(self.s.sleeve_min_trade_usd, need):
            if bp is not None and bp < cash:
                self._warn_once(sid, f"Sleeve {sid}: buys waiting for buying power (${budget:,.2f} available, "
                                     f"${need:,.2f} needed)")
                return
            if sells:
                return                          # no cash because the sells did not go out: not a pass
            # the shortfall is the sleeve's own cash: nothing more can be bought, so the pass counts
            meta["passes"] = meta.get("passes", 0) + 1
            self.db.upsert_sleeve_state(sid, meta=meta)
            self.db.log("info", f"Sleeve {sid}: sleeve cash ${cash:,.2f} too small for the remaining buys "
                                f"(${need:,.2f} needed)")
            return
        scale = min(1.0, (budget * 0.995) / need) if need > 0 else 0.0
        newest = max((o["id"] for o in self.db.sleeve_orders(sid, 1)), default=0)
        placed = 0
        for sym, side, qty in trades:
            if frac and sym not in whole_only:
                usd = math.floor(qty * scale * prices[sym] * 100 + 1e-6) / 100
                if usd >= max(float(self.s.sleeve_fractional_min_usd),
                              min(self.s.sleeve_min_trade_usd, budget)):
                    placed += await self._send_split_buy(sid, sym, usd, prices[sym], "rebalance")
                continue
            q = int(math.floor(qty * scale))
            if q >= 1 and q * prices[sym] >= min(self.s.sleeve_min_trade_usd, budget):
                placed += await self._send_chunks(sid, sym, side, q, prices[sym], "rebalance")
        # every order row counts here, also those of a buy that was refused on the spot
        rows = [o for o in self.db.sleeve_orders(sid, 200) if o["id"] > newest]
        if rows and all(o["status"] == "rejected" for o in rows):
            if not sells:                       # already counted when the sells did not go out
                self._none_went_out(sid, meta, f"all {len(rows)} rebalance buy(s) were refused")
            return
        if not frac:
            meta["passes"] = meta.get("passes", 0) + 1
            self.db.upsert_sleeve_state(sid, meta=meta)
        else:
            if not placed and bp is not None and bp < cash:
                self._warn_once(sid, f"Sleeve {sid}: waiting for buying power (${bp:,.2f} available, "
                                     f"sleeve cash ${cash:,.2f})")
                return                          # nothing sent: this is not a pass
            if sells and not placed:
                return                          # the sells did not go out and no buy did either
            meta["passes"] = meta.get("passes", 0) + 1
            self.db.upsert_sleeve_state(sid, meta=meta)
        if placed:
            self._live_rebalance_alert(sid, [(s, sd, q * scale) for s, sd, q in trades], prices)

    def _none_went_out(self, sid: str, meta: dict, what: str) -> None:
        """A pass whose orders were all refused is not a pass (12 of them would close the month within
        minutes): try again in 10 minutes, for about one trading day."""
        meta["refused"] = meta.get("refused", 0) + 1
        self.db.upsert_sleeve_state(sid, meta=meta)
        self._unsent_retry_after[sid] = time.monotonic() + UNSENT_RETRY_SECONDS
        if self._once_per_day(f"sleeve_orders_unsent:{sid}"):
            self.db.log("warn", f"Sleeve {sid}: {what}; retrying every 10 min", alert=True)

    def _sellable(self, sid: str, sym: str, qty: float, snap: dict) -> float:
        """``qty`` capped at the shares the broker reports (they were sold or moved outside the bot)."""
        held = (snap.get("raw_qty") or {}).get(sym)
        if not snap.get("raw_qty") or (held or 0.0) >= qty - 1e-6:
            return qty                          # no position list at all: nothing to compare with
        held = max(0.0, held or 0.0)
        if self._once_per_day(f"sleeve_sell_capped:{sid}:{sym}"):
            self.db.log("warn", f"Sleeve {sid}: the book sells {qty:g} {sym} but the broker holds {held:g}; "
                                f"selling {held:g}", alert=True)
        return held

    def _live_rebalance_alert(self, sid: str, trades: list, prices: dict) -> None:
        """Live account only: one warn alert per sleeve and month, once an order was actually placed."""
        if not self.s.is_live:
            return
        month = now_et().strftime("%Y-%m")
        key = f"sleeve_live_alert:{sid}"
        if self.db.get_kv(key) == month:
            return
        self.db.set_kv(key, month)
        sells = [(s, q) for s, side, q in trades if side == "SELL"]
        buys = [(s, q) for s, side, q in trades if side == "BUY"]
        sx = sum(q * prices[s] for s, q in sells)
        by = sum(q * prices[s] for s, q in buys)
        self.db.log("warn", f"LIVE {registry.get(sid).name}: rebalancing now ({len(sells)} sells ${sx:,.0f}, "
                            f"{len(buys)} buys ${by:,.0f})", alert=True)

    # ------------------------------------------------------------------ gradual targets
    def target_equity(self) -> float | None:
        """Equal share of live net liquidation across the enabled non-swing sleeves plus swing."""
        nl = (self.last_values.get("total") or {}).get("equity")
        n = len(self.enabled_ids()) + (1 if self.s.swing_enabled else 0)
        return nl / n if nl and nl > 0 and n else None

    def _shift_capital(self, sid: str, d: float) -> None:
        st = self.db.sleeve_state(sid) or {}
        if sid != "swing":
            self.db.upsert_sleeve_state(
                sid, cash=round(float(st.get("cash") or 0) + d, 2),
                start_capital=round(float(st.get("start_capital") or 0) + d, 2),
                peak_equity=round(float(st.get("peak_equity") or 0) + d, 2))
        else:
            kw = {k: round(float(st[k]) + d, 2) for k in ("start_capital", "peak_equity") if st.get(k) is not None}
            if kw:
                self.db.upsert_sleeve_state(sid, **kw)
        if sid in self._last_eq:
            self._last_eq[sid] += d

    def release_cash(self, sid: str, amount: float, why: str) -> None:
        """Move cash a sleeve no longer needs to VAA (up to its target), the rest to swing."""
        if self.sole_sleeve():
            return                              # the sleeve owns the whole account: nothing to release
        amount = round(min(amount, self._cash(sid)), 2)
        tgt = self.target_equity()
        floor = max(float(self.s.sleeve_min_trade_usd), 0.01 * tgt) if tgt else float(self.s.sleeve_min_trade_usd)
        if amount < 1 or amount < floor:
            return
        fund = 0.0
        vst = self.db.sleeve_state("vaa") or {}
        if sid != "vaa" and "vaa" in self.enabled_ids() and not vst.get("paused") and tgt:
            lv = self.last_values.get("vaa") or {}
            veq = max(float(lv.get("equity") or 0.0), self._cash("vaa") + float(lv.get("invested") or 0.0))
            fund = round(max(0.0, min(amount, tgt - veq)), 2)
        rest = round(amount - fund, 2)
        day = now_et().date().isoformat()
        with self.db.transaction():
            self._shift_capital(sid, -amount)
            if fund:
                self._shift_capital("vaa", fund)
            self._shift_capital("swing", rest)
            flows = list(self.db.get_kv("sleeve_flows") or [])
            flows.append({"day": day, "key": sid, "amount": -amount})
            if fund > 0:
                flows.append({"day": day, "key": "vaa", "amount": fund})
            if rest > 0:
                flows.append({"day": day, "key": "swing", "amount": rest})
            self.db.set_kv("sleeve_flows", flows)
        text = (f"{registry.get(sid).name} released ${amount:,.0f} ({why}): "
                f"${fund:,.0f} to VAA, ${rest:,.0f} to swing")
        self.db.log("info", f"Sleeve {text}")
        self._event(sid, "capital", text)
        if fund >= self.s.sleeve_min_trade_usd and not self.db.sleeve_orders("vaa", 1, OPEN_STATUSES):
            meta = _meta(self.db.sleeve_state("vaa"))
            meta["passes"] = meta["refused"] = 0
            self.db.upsert_sleeve_state("vaa", last_rebalance=None, meta=meta)

    def _cap_usd(self) -> float:
        s = self.s
        return min([c for c in (s.max_order_usd, getattr(s, "max_order_notional", 0)) if c] or [0])

    async def _send_amount(self, sid: str, sym: str, usd: float, price: float, why: str) -> int:
        cap_usd = self._cap_usd()
        placed = 0
        min_usd = float(self.s.sleeve_fractional_min_usd)
        for piece in rebalance.chunks_usd(usd, cap_usd):
            if piece < min_usd:
                continue
            if await self._place_stock(sid, sym, "BUY", 0, price, why, amount=piece):
                placed += 1
        return placed

    async def _send_split_buy(self, sid: str, sym: str, usd: float, price: float, why: str) -> int:
        """Webull fractional rules: whole shares as a normal order, the remainder (< one share,
        >= the minimum) as one AMOUNT order; a remainder below the minimum is skipped."""
        s = self.s
        whole, rest = rebalance.split_buy(usd, price, float(getattr(s, "market_notional_buffer_pct", 0) or 0),
                                          float(s.sleeve_fractional_min_usd))
        placed = 0
        if whole >= 1:
            placed += await self._send_chunks(sid, sym, "BUY", whole, price, why)
        if rest:
            placed += await self._send_amount(sid, sym, rest, price, why)
        return placed

    async def _send_chunks(self, sid: str, sym: str, side: str, qty: float, price: float, why: str,
                           full_exit: bool = False) -> int:
        s = self.s
        cap_usd = self._cap_usd()
        unit = price * (1 + 2 * OFFSET_BPS / 1e4)
        if (side == "BUY" and s.sleeve_fractional
                and getattr(s, "sleeve_fractional_order_type", "limit") == "market"):
            # the OrderGuard prices a MARKET order at last x 1.001 x (1 + buffer): size chunks to match
            unit *= 1 + float(getattr(s, "market_notional_buffer_pct", 0) or 0) / 100
        if side == "BUY" and cap_usd and unit > cap_usd:
            # one share already breaks MAX_ORDER_USD: the guard would refuse every piece
            self.db.log("warn", f"Sleeve {sid}: cannot buy {sym} at ~${unit:,.2f}/share with MAX_ORDER_USD="
                                f"{cap_usd:,.0f}; raise it before enabling sleeves", alert=True)
            return 0
        if side == "SELL" and s.sleeve_fractional:
            dec = int(s.sleeve_fractional_decimals)
            unit = price                        # a sell limit sits below the reference price
            # Webull: whole shares as normal orders, the fractional rest (< 1 share) as its own order.
            # "qty" and "split" behave the same (a fractional order must be <= 1 share).
            whole, rest, below = rebalance.split_sell(qty, price, dec, full_exit,
                                                      float(s.sleeve_fractional_min_usd))
            parts = [float(q) for q in distinct_chunks(rebalance.chunks(whole, unit, cap_usd, s.max_order_qty))]
            if rest > 0:
                parts += rebalance.frac_chunks(rest, unit, cap_usd, s.max_order_qty, dec)
            if not parts:
                self._warn_once(sid, f"Sleeve {sid}: cannot size a {sym} sell of {qty} (order caps too small)")
                return 0
            n = 0
            for q in parts:
                is_rest = rest > 0 and q == parts[-1] and abs(q - round(q)) > 1e-9
                oid = await self._place_stock(sid, sym, side, int(q) if abs(q - round(q)) < 1e-9 else q, price, why)
                row = next((o for o in self.db.sleeve_orders(sid, 20, ("rejected",)) if o["id"] == oid), None)                     if oid else None
                if oid and not row:             # an order rejected on the spot must not block the buys
                    n += 1
                if oid and is_rest and below:
                    if row:                     # refused: below Webull's minimum, cannot be sold from here
                        self._adjust_holding(sid, sym, -q, None)
                        self.db.log("warn", f"Sleeve {sid}: fractional remainder {sym} {q:g} shares "
                                            f"(${q * price:,.2f}) below Webull's $5 minimum; "
                                            "sell it in the Webull app", alert=True)
            return n
        whole = int(math.floor(qty + 1e-9))
        n = 0
        for q in distinct_chunks(rebalance.chunks(whole, unit, cap_usd, s.max_order_qty)):
            oid = await self._place_stock(sid, sym, side, int(q), price, why)
            if oid and not any(o["id"] == oid for o in self.db.sleeve_orders(sid, 20, ("rejected",))):
                n += 1
        return n
