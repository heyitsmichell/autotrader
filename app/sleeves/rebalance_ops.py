"""SleeveManager mixin: monthly rebalance step (momentum/VAA)."""
from __future__ import annotations

from ._common import *  # noqa: F401,F403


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
            return meta["targets"]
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
            tg = momentum.targets(closes, n=int(self.s.sleeve_momentum_n))
        else:
            closes = await asyncio.to_thread(data.daily_closes, VAA_SYMBOLS)
            tg = vaa.targets(closes)
        if not tg:
            self._retry_after[sid] = time.monotonic() + 1800
            self.db.log("warn", f"Sleeve {sid}: could not compute targets (price history missing); "
                                "retrying in 30 min")
            return None
        meta.update({"targets": tg, "targets_month": month, "passes": 0,
                     "targets_at": now_utc().isoformat(timespec="seconds")})
        self.db.upsert_sleeve_state(sid, meta=meta)
        return tg

    async def _rebalance_step(self, sid: str, values: dict, snap: dict) -> None:
        st = self.db.sleeve_state(sid) or {}
        if st.get("paused") or not self._due_month(sid) or self.eng.kill_switch:
            return
        holdings = {h["symbol"]: float(h["qty"]) for h in self.db.sleeve_holdings(sid) if h["kind"] == "stock"}
        if not holdings and (values.get(sid, {}).get("equity") or self._cash(sid)) < self.s.sleeve_min_trade_usd:
            return                              # nothing to rebalance (e.g. VAA waiting at $0): no quotes
        tg = await self._targets(sid)
        if tg is None:
            return
        meta = _meta(self.db.sleeve_state(sid))
        prices = {}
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
        trades = rebalance.diff(holdings, tg, size_eq * 0.995, prices, self.s.sleeve_min_trade_usd)
        top = ", ".join(f"{k} {v:.0%}" for k, v in sorted(tg.items(), key=lambda kv: -kv[1]))
        used_up = bool(trades) and meta.get("passes", 0) >= MAX_PASSES_PER_MONTH
        if not trades or used_up:
            self.db.upsert_sleeve_state(sid, last_rebalance=now_utc().isoformat(timespec="seconds"))
            if used_up:
                self.db.log("warn", f"Sleeve {sid}: rebalance stopped after {MAX_PASSES_PER_MONTH} passes "
                                    f"with {len(trades)} trade(s) not done; partly rebalanced", alert=True)
                self._event(sid, "rebalance", f"Partly rebalanced ({len(trades)} trade(s) not done) toward {top}"[:200])
            else:
                self.db.log("info", f"Sleeve {registry.get(sid).name}: rebalanced to " + top)
                self._event(sid, "rebalance", f"Rebalanced to {top}"[:200])
            if tgt and equity - tgt >= 1:
                self.release_cash(sid, min(self._cash(sid), equity - tgt), "above target after the rebalance")
            return
        sells = [t for t in trades if t[1] == "SELL"]
        if sells:                               # sells first; buys in a later pass, from the cash raised
            meta["passes"] = meta.get("passes", 0) + 1
            self.db.upsert_sleeve_state(sid, meta=meta)
            for sym, side, qty in sells:
                await self._send_chunks(sid, sym, side, qty, prices[sym], "rebalance")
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
            # the shortfall is the sleeve's own cash: nothing more can be bought, so the pass counts
            meta["passes"] = meta.get("passes", 0) + 1
            self.db.upsert_sleeve_state(sid, meta=meta)
            self.db.log("info", f"Sleeve {sid}: sleeve cash ${cash:,.2f} too small for the remaining buys "
                                f"(${need:,.2f} needed)")
            return
        scale = min(1.0, (budget * 0.995) / need) if need > 0 else 0.0
        meta["passes"] = meta.get("passes", 0) + 1
        self.db.upsert_sleeve_state(sid, meta=meta)
        for sym, side, qty in trades:
            q = int(math.floor(qty * scale))
            if q >= 1 and q * prices[sym] >= min(self.s.sleeve_min_trade_usd, budget):
                await self._send_chunks(sid, sym, side, q, prices[sym], "rebalance")

    # ------------------------------------------------------------------ gradual targets
    def target_equity(self) -> float | None:
        """Equal share of live net liquidation across the enabled non-swing sleeves plus swing."""
        nl = (self.last_values.get("total") or {}).get("equity")
        return nl / (len(self.enabled_ids()) + 1) if nl and nl > 0 else None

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
            meta["passes"] = 0
            self.db.upsert_sleeve_state("vaa", last_rebalance=None, meta=meta)

    async def _send_chunks(self, sid: str, sym: str, side: str, qty: int, price: float, why: str) -> None:
        s = self.s
        cap_usd = min([c for c in (s.max_order_usd, getattr(s, "max_order_notional", 0)) if c] or [0])
        unit = price * (1 + 2 * OFFSET_BPS / 1e4)
        if side == "BUY" and cap_usd and unit > cap_usd:
            # one share already breaks MAX_ORDER_USD: the guard would refuse every piece
            self.db.log("warn", f"Sleeve {sid}: cannot buy {sym} at ~${unit:,.2f}/share with MAX_ORDER_USD="
                                f"{cap_usd:,.0f}; raise it before enabling sleeves", alert=True)
            return
        whole = int(math.floor(qty + 1e-9))
        for q in rebalance.chunks(whole, unit, cap_usd, s.max_order_qty):
            await self._place_stock(sid, sym, side, int(q), price, why)

