"""SleeveManager mixin: stock order placement, sync, fills."""
from __future__ import annotations

from ._common import *  # noqa: F401,F403


class OrdersMixin:
    # ------------------------------------------------------------------ orders
    async def _place_stock(self, sid: str, sym: str, side: str, qty: float, ref: float, why: str,
                           amount: float | None = None) -> int:
        """Send one marketable limit (already chunked). Returns the sleeve order id.

        ``amount`` (fractional BUY only) sends a dollar-amount order; ``qty`` is then the estimate.
        """
        s = self.s
        frac = bool(getattr(s, "sleeve_fractional", False))
        dec = int(getattr(s, "sleeve_fractional_decimals", 4))
        market = getattr(s, "sleeve_fractional_order_type", "limit") == "market"
        q = await self._quote(sym)
        bid, ask = (q.bid, q.ask) if q else (None, None)
        if side == "BUY":
            px = (ask or ref) * (1 + OFFSET_BPS / 1e4)
        else:
            px = (bid or ref) * (1 - OFFSET_BPS / 1e4)
        px = round(px, 2)
        if amount is not None:
            qty = rebalance.floor_dec(amount / px, dec)
        if side == "BUY":
            try:
                buying_power = await _fresh_buying_power(self.s, self.broker)
            except ValueError as exc:
                self._warn_once(sid, f"Sleeve {sid}: BUY {qty} {sym} not sent: {exc}")
                return 0
            if amount is not None:
                if buying_power is not None and amount > max(0.0, buying_power) + 0.005:
                    fit = math.floor(max(0.0, buying_power) * 0.995 * 100) / 100
                    if fit >= float(s.sleeve_fractional_min_usd) and fit > 0:
                        self.db.log("info", f"Sleeve {sid}: BUY ${amount:,.2f} {sym} reduced to ${fit:,.2f} "
                                            f"to fit buying power ${buying_power:,.2f}")
                        amount = fit
                        qty = rebalance.floor_dec(amount / px, dec)
                    else:
                        self._warn_once(sid, f"Sleeve {sid}: buys waiting for buying power "
                                             f"(${buying_power:,.2f} available, {sym} needs ${amount:,.2f})")
                        return 0
            elif buying_power is not None and float(qty) * px > max(0.0, buying_power) + 0.005:
                fit = int(max(0.0, buying_power) // px)
                if fit >= 1 and fit * px >= self.s.sleeve_min_trade_usd:
                    self.db.log("info", f"Sleeve {sid}: BUY {qty} {sym} reduced to {fit} to fit buying power "
                                        f"${buying_power:,.2f}")
                    qty = fit
                else:
                    self._warn_once(sid, f"Sleeve {sid}: buys waiting for buying power "
                                         f"(${buying_power:,.2f} available, {sym} needs ${qty * px:,.2f})")
                    return 0
        coid = registry.coid_for(sid)
        fractional_sell = side == "SELL" and frac and abs(qty - round(qty)) > 1e-9
        meta = {"entrust": "AMOUNT", "amount": amount} if amount is not None else None
        oid = self.db.add_sleeve_order(sid, sym, "stock", side, qty, px, coid, reason=why, meta=meta)
        if side == "SELL":          # shares leave the sleeve when the sell is sent (see module doc)
            self._adjust_holding(sid, sym, -qty, None)
        try:
            if amount is not None:
                await self.broker.place_order(sym, "BUY", qty, px, coid, entrust_type="AMOUNT",
                                              total_cash_amount=amount, trading_session="CORE",
                                              order_type="MARKET")   # Webull: fractional is MARKET only
            elif fractional_sell:
                await self.broker.place_order(sym, side, qty, px, coid, trading_session="CORE",
                                              order_type="MARKET")
            else:
                if frac and market:
                    await self.broker.place_order(sym, side, qty, px, coid, trading_session="CORE",
                                                  order_type="MARKET")
                else:
                    await self.broker.place_order(sym, side, qty, px, coid, trading_session="CORE")
        except BrokerError as e:
            if e.transport:
                self.db.update_sleeve_order(oid, status="working", reason=f"{why}; no reply: {e}")
            else:
                self.db.update_sleeve_order(oid, status="rejected", reason=f"{why}; rejected: {e}")
                if side == "SELL":
                    self._adjust_holding(sid, sym, qty, None)
                self.db.log("warn", f"Sleeve {sid}: {side} {qty} {sym} rejected: {e}")
                if (amount is not None and re.search(r"fraction", str(e), re.I)
                        and re.search(r"not support|not allow|ineligible|unsupported|not eligible", str(e), re.I)):
                    key = f"sleeve_whole_only:{sid}"
                    cur = list(self.db.get_kv(key) or [])
                    if sym not in cur:
                        cur.append(sym)
                        self.db.set_kv(key, cur)
                    msg = f"{sym} refuses fractional orders; it will be bought in whole shares when affordable"
                    self.db.log("warn", f"Sleeve {sid}: {msg}", alert=True)
                    self._event(sid, "fractional", msg)
            return oid
        self.db.update_sleeve_order(oid, status="working")
        if amount is not None:
            self.db.log("info", f"Sleeve {registry.get(sid).name}: BUY ${amount:,.2f} of {sym} "
                                f"(~{qty} sh @ {px:.2f}) ({why})")
        else:
            self.db.log("info", f"Sleeve {registry.get(sid).name}: {side} {qty} {sym} @ {px:.2f} ({why})")
        return oid

    def _warn_once(self, sid: str, msg: str) -> None:
        """Alert the first time per sleeve and ET day; stay quiet afterwards."""
        day = now_et().date().isoformat()
        seen = self.__dict__.setdefault("_bp_warned", {})
        if seen.get(sid) == day:
            return
        seen[sid] = day
        self.db.log("warn", msg, alert=True)

    async def _quote(self, sym: str):
        try:
            return await self.broker.quote(sym)
        except BrokerError:
            return None

    def _adjust_holding(self, sid: str, sym: str, dq: float, fill_px: float | None,
                        kind: str = "stock") -> None:
        cur = next((h for h in self.db.sleeve_holdings(sid) if h["symbol"] == sym.upper()), None)
        q0 = float(cur["qty"]) if cur else 0.0
        c0 = _f(cur.get("avg_cost")) if cur else None
        q1 = q0 + dq
        cost = c0
        if fill_px is not None and abs(q1) > abs(q0):        # adding to the position: blend the cost
            cost = ((abs(q0) * (c0 or fill_px)) + abs(dq) * fill_px) / abs(q1)
        self.db.set_sleeve_holding(sid, sym, kind, round(q1, 6), round(cost, 4) if cost else cost)

    async def sync_orders(self) -> None:
        """Settle working sleeve orders from the broker's open orders and history."""
        rows = self.db.sleeve_orders(None, 200, OPEN_STATUSES)
        if not rows:
            return
        self._alert_stuck_orders(rows)
        try:
            seen = {o["client_order_id"]: o for o in parse_orders(await self.broker.order_history_text())}
            seen.update({o["client_order_id"]: o for o in parse_orders(await self.broker.open_orders_text())})
        except BrokerError as e:
            log.debug("sleeve sync: %s", e)
            return
        for r in rows:
            o = seen.get(r["client_order_id"])
            age = (now_utc() - datetime.fromisoformat(r["ts"])).total_seconds()
            if o is None and age > LOOKUP_SECONDS:
                o = await self._look_up_order(r["client_order_id"])
            if o is None:
                if age > GIVE_UP_SECONDS and self._order_unknown(r["client_order_id"]):
                    self._finish(r, "failed", "never seen at the broker")
                continue
            st = (o.get("status") or "").upper()
            filled = float(o.get("filled_qty") or 0)
            px = _f(o.get("avg_fill_price")) or _f(o.get("filled_price"))
            new = filled - float(r.get("filled_qty") or 0)
            if new > 1e-9 and not px:
                log.warning("sleeve sync: %s filled %s but no fill price reported; retrying next sync",
                            r["client_order_id"], new)
                continue                         # never book at the limit price
            if st == "FILLED" and _meta(r).get("entrust") == "AMOUNT" and (filled <= 1e-9 or not px)                     and float(r.get("filled_qty") or 0) <= 1e-9:
                # never mark an AMOUNT order filled while booking nothing: leave it working and alert once
                alerted = self.__dict__.setdefault("_amount_alerted", set())
                if r["client_order_id"] not in alerted:
                    alerted.add(r["client_order_id"])
                    self.db.log("error", f"AMOUNT order {r['client_order_id']} FILLED without fill qty/price; "
                                         "not booked", alert=True)
                continue
            if new > 1e-9 and px:
                self._apply_fill(r, new, px)
                self.db.update_sleeve_order(r["id"], filled_qty=filled, avg_fill_price=px)
                r = {**r, "filled_qty": filled}
            if st == "FILLED" or filled >= float(r["qty"]) - 1e-9:
                self.db.update_sleeve_order(r["id"], status="filled")
            elif st in ACTIVE or st.startswith(("PENDING", "PARTIAL", "WORKING", "SUBMITTED", "NEW")):
                if age > CANCEL_AFTER_SECONDS:
                    try:
                        await self.broker.cancel_order(r["client_order_id"])
                    except BrokerError as e:
                        log.debug("sleeve cancel %s: %s", r["client_order_id"], e)
                if filled > 0:
                    self.db.update_sleeve_order(r["id"], status="partial")
            else:                                # cancelled / rejected / expired / failed
                self._finish(r, "cancelled" if "CANCEL" in st else st.lower() or "failed",
                             f"broker status {st}")

    async def _look_up_order(self, coid: str) -> dict | None:
        """One order asked for by its id: the history page is short and can lag. None when the broker
        does not return it. Only a real "no such order" counts as a miss: not a lost connection, a login
        problem, a busy server or the broker client repeating a cached failure."""
        fn = getattr(self.broker, "order_detail_text", None)
        if fn is None:
            return None
        misses = self.__dict__.setdefault("_lookup_misses", {})
        try:
            found = next((o for o in parse_orders(await fn(coid) or "")
                          if o.get("client_order_id") == coid and o.get("status")), None)
        except BrokerError as e:
            log.debug("sleeve order lookup %s: %s", coid, e)
            if e.transport or not re.search(r"HTTP 4(?!01|03|08|29)\d\d|not.?found", str(e), re.I):
                if "cached failure" not in str(e):      # the last answer repeated: neither a new miss nor a reset
                    misses.pop(coid, None)              # no real answer about this order
                return None
            found = None
        if found:
            misses.pop(coid, None)
        else:
            misses[coid] = misses.get(coid, 0) + 1
        return found

    def _order_unknown(self, coid: str) -> bool:
        """May the order be booked as failed? Only after the broker said several times it has no such order."""
        return (getattr(self.broker, "order_detail_text", None) is None
                or self.__dict__.get("_lookup_misses", {}).get(coid, 0) >= LOOKUP_MISSES)

    def _alert_stuck_orders(self, rows: list[dict]) -> None:
        for r in rows:
            minutes = (now_utc() - datetime.fromisoformat(r["ts"])).total_seconds() / 60
            if minutes * 60 > STUCK_ORDER_SECONDS and self._once_per_day(f"sleeve_order_stuck:{r['sleeve']}"):
                self.db.log("warn", f"Sleeve {r['sleeve']}: the {r['side']} {r['symbol']} order is still open after "
                                    f"{minutes:.0f} min; this strategy does not trade until it is settled. "
                                    "Check it in the Webull app", alert=True)

    def _finish(self, r: dict, status: str, why: str) -> None:
        rest = float(r["qty"]) - float(r.get("filled_qty") or 0)
        if rest > 1e-9 and r["side"] == "SELL" and r["kind"] == "stock":
            px = float(r.get("price") or r.get("limit_price") or 0)
            if (status in ("rejected", "failed") and getattr(self.s, "sleeve_fractional", False)
                    and 0 < rest < 1 and rest * px < float(self.s.sleeve_fractional_min_usd)):
                # sub-minimum remainder refused: it can never be sold from here, write it off
                self.db.log("warn", f"Sleeve {r['sleeve']}: fractional remainder {r['symbol']} {rest:g} shares "
                                    f"(${rest * px:,.2f}) below Webull's $5 minimum; "
                                    "sell it in Webull app", alert=True)
            else:
                self._adjust_holding(r["sleeve"], r["symbol"], rest, None)   # unsold shares come back
        self.db.update_sleeve_order(r["id"], status=status, reason=f"{r.get('reason') or ''}; {why}".strip("; "))

    def _apply_fill(self, r: dict, q: float, px: float) -> None:
        self._apply_fill_trade(r, q, px)
        # the broker order detail carries no fee field, so the fee is an estimate
        if r["kind"] == "option":
            fee = abs(q) * OPTION_FEE_PER_CONTRACT
        elif r["side"] == "SELL":
            fee = abs(q) * px * STOCK_SELL_FEE_RATE
        else:
            fee = 0.0
        if fee > 0:
            self._add_cash(r["sleeve"], -round(fee, 4))

    def _apply_fill_trade(self, r: dict, q: float, px: float) -> None:
        sid, sym = r["sleeve"], r["symbol"]
        if r["kind"] == "option":
            intent = (r.get("position_intent") or "").upper()
            if intent == "SELL_TO_OPEN":
                self._adjust_holding(sid, sym, -q, px, kind="option")
                self._add_cash(sid, q * 100 * px)
            else:                                   # BUY_TO_CLOSE
                self._adjust_holding(sid, sym, q, None, kind="option")
                self._add_cash(sid, -q * 100 * px)
            return
        if r["side"] == "BUY":
            self._adjust_holding(sid, sym, q, px)
            self._add_cash(sid, -q * px)
        else:                                       # shares were removed when the sell was sent
            self._add_cash(sid, q * px)

