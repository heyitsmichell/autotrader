"""SleeveManager: runs the momentum, put-write and VAA sleeves next to the swing engine.

Design (docs/SLEEVES_ARCHITECTURE.md):
- ``tick()`` runs about once a minute as a background task from the risk loop. It never raises.
- Each tick: settle the sleeve's working orders, value every sleeve, record equity, apply the
  drawdown pause, then advance at most ONE trading step per sleeve (a state machine, so a restart
  in the middle of a rebalance simply carries on from the holdings that are recorded).
- Share bookkeeping always errs toward the swing engine seeing MORE shares than it owns, never
  fewer: a BUY adds sleeve shares only once filled; a SELL removes them when it is sent (and adds
  any unfilled rest back). Seeing fewer shares could make swing code think its position is gone.
- Orders are marketable limits in the CORE session, split to respect MAX_ORDER_USD /
  MAX_ORDER_QTY / OPTIONS_MAX_CONTRACTS_PER_ORDER so the broker guard never refuses them.
"""

from __future__ import annotations

from ._common import *  # noqa: F401,F403  (re-exports every name importers rely on)
from .orders import OrdersMixin
from .putwrite_ops import PutWriteMixin
from .rebalance_ops import RebalanceMixin
from .valuation import ValuationMixin
from .views import ViewsMixin


class SleeveManager(ValuationMixin, OrdersMixin, RebalanceMixin, PutWriteMixin, ViewsMixin):
    def __init__(self, eng) -> None:
        self.eng = eng
        self.s = eng.s
        self.db = eng.db
        self.broker = eng.broker
        self.running = False
        self.capital_hold: str | None = None      # set while the sleeves are over-allocated (read by trading steps)
        self._last_tick = 0.0
        self.last_error: str | None = None
        self.last_values: dict[str, dict] = {}
        self._retry_after: dict[str, float] = {}
        self._unsent_retry_after: dict[str, float] = {}
        self._dd_hits: dict[str, int] = {}
        self._last_eq: dict[str, float] = {}
        self._over_ticks = 0
        self._cash_lag_ticks = 0
        try:            # the swing daily-loss limit subtracts the other sleeves' day P&L (risk.py)
            self.broker.__dict__["sleeve_day_pnl"] = self.others_day_pnl
            self.broker.sleeve_day_pnl_provider = self.others_day_pnl
        except (AttributeError, TypeError):
            pass

    # ------------------------------------------------------------------ scheduling
    def due(self) -> bool:
        return (self.s.sleeves_enabled and not self.running
                and time.monotonic() - self._last_tick >= TICK_SECONDS)

    async def tick(self) -> None:
        if self.running:
            return
        self.running = True
        self._last_tick = time.monotonic()
        try:
            await self._tick()
            self.last_error = None
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - the sleeves must never disturb the swing engine
            self.last_error = f"{type(e).__name__}: {e}"
            log.exception("sleeve tick failed")
        finally:
            self.running = False

    def enabled_ids(self) -> list[str]:
        s = self.s
        on = {"momentum": s.sleeve_momentum_enabled, "putwrite": s.sleeve_putwrite_enabled,
              "vaa": s.sleeve_vaa_enabled}
        return [i for i in registry.NON_SWING if on.get(i)]

    def sole_sleeve(self) -> str | None:
        """The one enabled sleeve that owns the whole account (swing off), else None."""
        if self.s.swing_enabled:
            return None
        ids = self.enabled_ids()
        return ids[0] if len(ids) == 1 else None

    def _sole_external_flow(self, sole: str, broker_cash: float, pre_cash: float | None) -> None:
        """Sole mode: USD cash that moved without the strategy (the user's own trades, a conversion)
        is an external flow, not P&L. Detected on a tick with no open sleeve order and no booked fill
        (the ledger cash is then exactly the expected cash); start capital and peak shift with it."""
        if pre_cash is None or not self.db.get_kv(f"sleeve_sole_init:{sole}"):
            return
        st = self.db.sleeve_state(sole) or {}
        ledger = round(float(st.get("cash") or 0.0), 2)
        if abs(ledger - pre_cash) > 0.005 or self.db.sleeve_orders(sole, 20, OPEN_STATUSES):
            return                              # a fill/fee was booked or an order is open: plain sync
        diff = round(broker_cash - ledger, 2)
        equity = float((self.last_values.get(sole) or {}).get("equity") or 0.0) or (
            ledger + float(st.get("invested") or 0.0))
        if abs(diff) <= max(5.0, 0.01 * max(equity, 0.0)):
            return
        day = now_et().date().isoformat()
        with self.db.transaction():
            self._shift_capital(sole, diff)
            flows = list(self.db.get_kv("sleeve_flows") or [])
            flows.append({"day": day, "key": sole, "amount": diff})
            self.db.set_kv("sleeve_flows", flows)
        text = f"external USD cash change ${diff:+,.2f} (not strategy P&L)"
        self._event(sole, "flow", text)
        self.db.log("warn", f"Sleeve {sole}: {text}", alert=True)

    def _cash_unposted(self, sole: str, broker_cash: float) -> bool:
        """Sole mode: True while broker cash does not show a recent fill the ledger has already booked.

        Copying that cash would make the equity look smaller (a sale's proceeds missing: the rebalance
        would then sell the other stocks too) or bigger (a buy's debit missing), and the correction
        would later be booked as an external flow. A sale gets until the end of the next trading day
        (T+1); after that the difference is treated as an external flow."""
        diff = broker_cash - self._cash(sole)
        side = "SELL" if diff < 0 else "BUY"
        last = None
        if abs(diff) > CASH_LAG_USD:
            last = max((datetime.fromisoformat(o["updated_at"] or o["ts"])
                        for o in self.db.sleeve_orders(sole, 200)
                        if o["side"] == side and float(o.get("filled_qty") or 0) > 0), default=None)
        if last is None:
            waiting = False
        elif side == "BUY":
            waiting = (now_utc() - last).total_seconds() < BUY_CASH_LAG_SECONDS
        else:
            settles = last.astimezone(now_et().tzinfo).date() + timedelta(days=1)
            while not is_trading_day(settles):
                settles += timedelta(days=1)
            waiting = now_et().date() <= settles
        self._cash_lag_ticks = self._cash_lag_ticks + 1 if waiting else 0
        if self._cash_lag_ticks >= CASH_LAG_ALERT_TICKS and self._once_per_day(f"sleeve_cash_lag:{sole}"):
            what = "sale proceeds" if side == "SELL" else "the cost of a buy"
            self.db.log("warn", f"Sleeve {sole}: broker cash ${broker_cash:,.2f} does not show {what} yet "
                                f"(${abs(diff):,.2f} difference); no orders until it does", alert=True)
        return waiting

    def _once_per_day(self, key: str) -> bool:
        day = now_et().date().isoformat()
        if self.db.get_kv(key) == day:
            return False
        self.db.set_kv(key, day)
        return True

    async def _tick(self) -> None:
        if not self.s.sleeves_enabled:
            return
        self._ensure_states()
        self._check_kill_switch()
        self._check_settings_once()
        pre_cash = None
        _sole = self.sole_sleeve()
        if _sole:
            pre_cash = round(float((self.db.sleeve_state(_sole) or {}).get("cash") or 0.0), 2)
        await self.sync_orders()
        if not self.s.swing_enabled and len(self.enabled_ids()) != 1:
            if self._once_per_day("sleeves_sole_warned"):
                self.db.log("error", "SWING_ENABLED=false needs exactly one sleeve enabled; sleeves will not trade",
                            alert=True)
            return
        # fail-closed live lock: a live account only trades sleeves when auto trading is allowed
        locked = bool(self.s.is_live and not self.s.allow_live_auto)
        if locked and self._once_per_day("sleeves_live_lock_warned"):
            self.db.log("error", "LIVE sleeves are off: set ALLOW_LIVE_AUTO_TRADING=true to let strategies "
                                 "trade on the live account", alert=True)
        snap = await self._snapshot()
        sole = self.sole_sleeve()
        cash_unposted = bool(sole and snap.get("stale"))    # an old balance: no orders sized from it
        if sole:
            if snap.get("net_liq") is None or snap.get("cash") is None:
                return
            # Not overwritten by: a stale (last-good) balance; a balance read while an order is open (it
            # may hold a fill that is booked next tick, which would then count twice); a late one.
            started = bool(self.db.get_kv(f"sleeve_sole_init:{sole}"))
            if not snap.get("stale") and not (started and self.db.sleeve_orders(sole, 1, OPEN_STATUSES)):
                cash_unposted = started and self._cash_unposted(sole, float(snap["cash"]))
                if not cash_unposted:
                    self._sole_external_flow(sole, float(snap["cash"]), pre_cash)
                    self.db.upsert_sleeve_state(sole, cash=round(float(snap["cash"]), 2))
        values = self._value(snap)
        if sole and sole in values:
            # The sole sleeve's equity is its cash (synced to the broker's cash above) plus the value
            # of its OWN holdings. Broker net liq is deliberately not used: it also counts positions
            # the bot does not own (e.g. the user's own option), which are ignored here. A withdrawal
            # still shows as a drawdown; run the rebase after withdrawing cash.
            eq0 = round(float(values[sole]["equity"]), 2)
            if not self.db.get_kv(f"sleeve_sole_init:{sole}"):
                self.db.upsert_sleeve_state(sole, start_capital=eq0, peak_equity=eq0,
                                            start_date=now_et().date().isoformat())
                self.db.set_kv(f"sleeve_sole_init:{sole}", True)
        self.last_values = values
        short = self.capital_shortfall(snap.get("net_liq"))
        if short:
            # the account cannot fund the sleeves: never trade, never record a negative swing sleeve
            day = now_et().date().isoformat()
            if self.db.get_kv("sleeves_capital_warned") != day:
                self.db.set_kv("sleeves_capital_warned", day)
                self.db.log("error", short, alert=True)
            if (not locked and self._trading_window() and "putwrite" in self.enabled_ids()
                    and not self.db.sleeve_orders("putwrite", 20, OPEN_STATUSES)):
                try:        # exits (expiry settlement, ITM buy-back) must still run; only opening is skipped
                    await self._putwrite_step(values, snap, exits_only=True)
                except BrokerError as e:
                    self.db.log("warn", f"Sleeve putwrite: broker error ({e}); will retry next minute")
            return
        sw = (values.get("swing") or {}).get("equity")
        nl = snap.get("net_liq")
        raw_over = sw is not None and sw < -1000 and not sole
        self._over_ticks = self._over_ticks + 1 if raw_over else 0
        over = raw_over and self._over_ticks >= 2       # two consecutive ticks before holding
        if over:
            self.capital_hold = (
                f"Sleeves over-allocated by ${-sw:,.0f}: the other sleeves' books exceed net liquidation "
                f"(${nl:,.0f}), likely an external cash change at the broker. Sleeve buys and new puts are on "
                "hold; run POST /api/sleeves/rebase with the change day.")
            day = now_et().date().isoformat()
            if self.db.get_kv("sleeves_overalloc_warned") != day:
                self.db.set_kv("sleeves_overalloc_warned", day)
                self.db.log("error", self.capital_hold, alert=True)
        else:
            self.capital_hold = None
        try:
            await self._price("SPY", snap)    # SPY is rarely held, so the snapshot lacks it
        except Exception as exc:  # noqa: BLE001 - the benchmark line is optional, never block the tick
            log.debug("SPY benchmark price failed: %s", exc)
            pass
        if over:    # no swing row, no swing drawdown pause from a broken remainder
            held = {k: v for k, v in values.items() if k != "swing"}
            self._record(held, snap)
            await self._drawdown_checks(held)
        else:
            self._record(values, snap)
            await self._drawdown_checks(values)
        self._drift_checks()
        if locked or cash_unposted or not self._trading_window():
            return
        for sid in self.enabled_ids():
            if self.db.sleeve_orders(sid, 20, OPEN_STATUSES):
                continue                     # one step at a time: wait for working orders
            try:
                if sid == "putwrite":
                    await self._putwrite_step(values, snap)
                else:
                    await self._rebalance_step(sid, values, snap)
            except BrokerError as e:
                self.db.log("warn", f"Sleeve {sid}: broker error ({e}); will retry next minute")

    # ------------------------------------------------------------------ events (never raise)
    def _event(self, sleeve: str | None, kind: str, text: str, ts: str | None = None) -> None:
        try:
            self.db.add_sleeve_event(sleeve, kind, text, ts=ts)
        except Exception:  # noqa: BLE001 - an event is a nicety, never a reason to fail
            log.warning("could not record sleeve event %s", kind, exc_info=True)

    def _check_kill_switch(self) -> None:
        try:
            on = bool(self.eng.kill_switch)
            seen = self.db.get_kv("sleeves_kill_seen")
            self.db.set_kv("sleeves_kill_seen", on)
            if seen is None or bool(seen) == on:
                return
            self._event(None, "kill_on" if on else "kill_off",
                        "Kill switch turned ON" if on else "Kill switch turned off")
        except Exception:  # noqa: BLE001
            log.debug("kill switch event check failed", exc_info=True)

    @staticmethod
    def _fmt(v) -> str:
        if isinstance(v, float) and v == int(v):
            return str(int(v))
        return str(v)

    def _check_settings_once(self) -> None:
        if getattr(self, "_settings_checked", False):
            return
        self._settings_checked = True
        try:
            cur = {k: v for k, v in dataclasses.asdict(self.s).items()
                   if k.startswith(("sleeve_", "max_", "kill_", "risk_")) or k == "size_from_risk"}
            cur = {k: v if isinstance(v, (int, float, str, bool, type(None))) else str(v) for k, v in cur.items()}
            prev = self.db.get_kv("sleeves_settings_snapshot")
            self.db.set_kv("sleeves_settings_snapshot", cur)
            if not isinstance(prev, dict):
                return
            changes = [f"{k.upper()} {self._fmt(prev[k])} -> {self._fmt(cur[k])}"
                       for k in sorted(cur) if k in prev and prev[k] != cur[k]]
            if changes:
                self._event(None, "settings", "; ".join(changes))
        except Exception:  # noqa: BLE001
            log.debug("settings snapshot check failed", exc_info=True)

    def _drift_checks(self) -> None:
        # Once a day per sleeve: live return below the p5 band for >= 5 trading days -> alert + event.
        try:
            today = now_et().date().isoformat()
            if self.db.get_kv("sleeves_drift_day") == today:
                return
            self.db.set_kv("sleeves_drift_day", today)
            last = self.db.get_kv("sleeves_drift_last") or {}
            series = self.db.sleeve_equity_series(3650)
            ids = [*(["swing"] if self.s.swing_enabled else []), *self.enabled_ids()]
            for sid in ids:
                pts = [(r["day"], r[sid]) for r in series if r.get(sid) is not None]
                band = analytics.band_for(sid, pts)
                status, below = analytics.drift_status(band)
                if status != "below" or below < 5:
                    continue
                prev = last.get(sid)
                if prev and (date.fromisoformat(today) - date.fromisoformat(prev)).days < 7:
                    continue
                last[sid] = today
                pt = band["points"][-1]
                msg = (f"Sleeve {registry.get(sid).name} is below its expected range for {below} trading days "
                       f"(live {pt['live']:+.1%} vs 5th percentile {pt['p5']:+.1%})")
                self.db.log("warn", msg, alert=True)
                self._event(sid, "drift", msg)
            self.db.set_kv("sleeves_drift_last", last)
        except Exception:  # noqa: BLE001
            log.debug("drift check failed", exc_info=True)

    def capital_shortfall(self, net_liq: float | None) -> str | None:
        """A message when net liq cannot cover every enabled sleeve plus a full swing sleeve."""
        if net_liq is None or self.sole_sleeve():
            return None
        need = float(self.s.sleeve_start_capital) * (len(self.enabled_ids()) + 1)
        if net_liq + 1e-6 < need * 0.95:
            return (f"Sleeves NOT running: net liquidation ${net_liq:,.0f} is below the ${need:,.0f} needed for "
                    f"{len(self.enabled_ids()) + 1} sleeves of ${self.s.sleeve_start_capital:,.0f}. "
                    "Lower SLEEVE_START_CAPITAL or turn sleeves off.")
        return None

    def _trading_window(self) -> bool:
        now = now_et()
        if not market_is_open(now):
            return False
        hh, mm = (self.s.sleeve_rebalance_after_et or "10:00").split(":")
        return now.time() >= now.time().replace(hour=int(hh), minute=int(mm), second=0, microsecond=0)

    # ------------------------------------------------------------------ state
    def _ensure_states(self) -> None:
        today = now_et().date().isoformat()
        cap = float(self.s.sleeve_start_capital)
        states = self.db.sleeve_states()
        ids = self.enabled_ids() if not self.s.swing_enabled else registry.NON_SWING
        for sid in ids:
            if sid not in states:
                self.db.upsert_sleeve_state(sid, cash=cap, start_capital=cap, start_date=today,
                                            peak_equity=cap, paused=False)
                self.db.log("info", f"Sleeve {registry.get(sid).name} started with ${cap:,.0f} virtual cash")
        if "swing" not in states:
            self.db.upsert_sleeve_state("swing", start_date=today, paused=False)

    def _cash(self, sid: str) -> float:
        return float((self.db.sleeve_state(sid) or {}).get("cash") or 0.0)

    def _add_cash(self, sid: str, delta: float) -> None:
        self.db.upsert_sleeve_state(sid, cash=round(self._cash(sid) + delta, 2))

    # ------------------------------------------------------------------ controls
    async def set_paused(self, sid: str, on: bool, reason: str) -> None:
        registry.get(sid)
        self.db.upsert_sleeve_state(sid, paused=on, pause_reason=reason if on else None)
        name = registry.get(sid).name
        self.db.log("warn" if on else "info",
                    f"Sleeve {name} {'PAUSED' if on else 'resumed'}: {reason}", alert=on)
        self._event(sid, "pause" if on else "resume", f"{name} {'paused' if on else 'resumed'}: {reason}")
        if sid == "swing":           # the swing sleeve is the engine: pause/resume its scheduler
            try:
                if on:
                    await self.eng.stop_scheduler()
                    self.eng.scheduler_stopped_by_user = True
                else:
                    self.eng.start_scheduler()
            except Exception:  # noqa: BLE001
                log.warning("could not change the swing scheduler", exc_info=True)

    async def rebase_after_withdrawal(self, cut_day: str, apply: bool = False,
                                      resume_swing: bool = False) -> dict:
        """One-time re-base after an external cash change: keep every holding, set each sleeve's cash
        to its put collateral (0 otherwise), give the rest to swing, and restart the history on cut_day."""
        if not self.s.sleeves_enabled:
            raise ValueError("Multi-strategy mode is off (SLEEVES_ENABLED=false)")
        try:
            cut = date.fromisoformat(cut_day)
        except (TypeError, ValueError) as e:
            raise ValueError(f"cut_day must be an ISO date (YYYY-MM-DD), got {cut_day!r}") from e
        today = now_et().date()
        if cut > today:
            raise ValueError("cut_day cannot be in the future")
        if self.running:
            raise ValueError("A sleeve tick is running; try again in a minute")
        for sid in ("swing", *registry.NON_SWING):
            if self.db.sleeve_orders(sid, 1, OPEN_STATUSES):
                raise ValueError(f"Sleeve {sid} has working orders; wait until they are filled or cancelled")
        if (self.db.get_kv("sleeves_era") or {}).get("start") == cut_day:
            raise ValueError(f"already re-based for {cut_day}")
        self.running = True
        try:
            snap = await self._snapshot()
            nl = snap.get("net_liq")
            if nl is None:
                raise ValueError("net liquidation is not available from the broker")
            values = self._value(snap)
            sole = self.sole_sleeve()
            plan: dict[str, dict] = {}
            for sid, st in self.db.sleeve_states().items():
                if sid == "swing":
                    continue
                collateral = sum(abs(float(h["qty"])) * (parse_occ(h["symbol"]) or {}).get("strike", 0.0) * 100
                                 for h in self.db.sleeve_holdings(sid) if h["kind"] == "option" and float(h["qty"]) < 0)
                new_cash = round(collateral, 2)
                if sid == sole:
                    if snap.get("cash") is None:
                        raise ValueError("broker cash is not available")
                    new_cash = round(float(snap["cash"]), 2)
                cash = float(st.get("cash") or 0.0)
                inv = float((values.get(sid) or {}).get("invested") or 0.0)
                plan[sid] = {"cash_before": round(cash, 2), "cash_after": new_cash,
                             "delta": round(new_cash - cash, 2), "equity_after": round(new_cash + inv, 2)}
            swing_after = round(nl - sum(p["equity_after"] for p in plan.values()), 2)
            if swing_after < -(max(5.0, 0.01 * nl) if sole else 0.0):
                raise ValueError(f"holdings exceed net liquidation (swing would be ${swing_after:,.2f})")
            est = self._withdrawal_estimate(cut_day)
            result = {"cut_day": cut_day, "net_liq": nl, "sleeves": plan, "swing_after": swing_after,
                      "withdrawal_estimate": est, "applied": bool(apply)}
            if not apply:
                return result
            now_day = today.isoformat()
            with self.db.transaction():
                for sid, p in plan.items():
                    self.db.upsert_sleeve_state(sid, cash=p["cash_after"])
                self.db.set_kv("sleeves_era", {"start": cut_day, "applied_at": now_utc().isoformat(timespec="seconds"),
                                               "net_liq": nl, "withdrawal_estimate": est})
                flows = list(self.db.get_kv("sleeve_flows") or [])
                flows += [{"day": now_day, "key": sid, "amount": p["delta"]} for sid, p in plan.items() if p["delta"]]
                flows.append({"day": now_day, "key": "swing", "amount": round(-sum(p["delta"] for p in plan.values()), 2)})
                self.db.set_kv("sleeve_flows", flows)
                first = (self.db.sleeve_equity_series(3650) or [{}])[0]
                after = {sid: p["equity_after"] for sid, p in plan.items()}
                after["swing"] = swing_after
                for sid, eq in after.items():
                    f = first.get(sid)
                    start = float(f) if f is not None else eq
                    self.db.upsert_sleeve_state(sid, start_capital=start, start_date=cut_day,
                                                peak_equity=max(start, eq))
            values2 = self._value(snap)     # no second broker call: re-reads the DB cash just written
            self.last_values = values2
            self._dd_hits.clear()
            self._last_eq.clear()
            self.capital_hold = None
            self._over_ticks = 0
            self._record(values2, snap)
            if resume_swing and (self.db.sleeve_state("swing") or {}).get("paused"):
                await self.set_paused("swing", False, "resumed after the withdrawal re-base")
            amt = f"~${abs(est):,.0f}" if est is not None else "amount unknown"
            kind = "deposit" if (est or 0) > 0 else "withdrawal"
            text = (f"External {kind} {amt} on {cut_day} (account change at the broker): sleeves re-based; "
                    "history restarts here")
            self._event(None, "withdrawal", text, ts=f"{cut_day}T21:00:00+00:00")
            self.db.log("warn", f"Sleeves re-based after the external cash change on {cut_day}: " + ", ".join(
                f"{sid} cash ${p['cash_before']:,.0f} -> ${p['cash_after']:,.0f}" for sid, p in plan.items())
                + f"; swing ${swing_after:,.0f}", alert=True)
            return result
        finally:
            self.running = False

    def _withdrawal_estimate(self, cut_day: str) -> float | None:
        """Net liq change across the cut day minus the broker's own day P&L (negative = money left)."""
        try:
            rows = [r for r in self.db.benchmark_daily() if r.get("net_liq") is not None]
            on = next((r for r in rows if r["day"] == cut_day), None)
            prev = [r for r in rows if r["day"] < cut_day]
            if on is None or not prev:
                return None
            return round(float(on["net_liq"]) - float(prev[-1]["net_liq"]) - float(on.get("day_pnl") or 0.0), 2)
        except Exception:  # noqa: BLE001
            return None

    async def rebalance_now(self, sid: str) -> str:
        if sid == "swing":
            raise ValueError("The swing sleeve trades continuously; there is nothing to rebalance.")
        registry.get(sid)
        st = self.db.sleeve_state(sid) or {}
        meta = _meta(st)
        meta.pop("targets", None)
        meta.pop("targets_month", None)
        meta["passes"] = meta["refused"] = 0
        self.db.upsert_sleeve_state(sid, last_rebalance=None, meta=meta)
        self._retry_after.pop(sid, None)
        self._unsent_retry_after.pop(sid, None)
        self.db.set_kv(f"sleeve_whole_only:{sid}", None)
        self.db.set_kv(f"sleeve_live_alert:{sid}", None)    # a new live alert for this manual rebalance
        self._last_tick = 0.0
        return "queued: the next minute's tick rebalances it (CORE session, after the start time)"

    async def summary(self) -> dict:
        values = self.last_values
        if self.s.sleeves_enabled and not values:
            try:
                snap = await self._snapshot()
                values = self.last_values = self._value(snap)
            except Exception as exc:  # noqa: BLE001
                log.warning("sleeve snapshot failed: %s", exc)
                values = {}
        total = values.get("total", {}).get("equity")
        sleeves = [self._sleeve_view(d, values) for d in registry.SLEEVES]
        short = self.capital_shortfall(total) if self.s.sleeves_enabled else None
        if short:
            for x in sleeves:
                x.update(status="disabled", status_reason=short)
                if x["id"] == "swing":
                    x.update(equity=total, start_capital=None, peak_equity=None, drawdown_pct=None,
                             total_return_pct=None, invested_pct=None)
        if self.capital_hold:
            for x in sleeves:
                if x["id"] == "swing":
                    x.update(status="on hold", status_reason=self.capital_hold, equity=None, cash=None,
                             drawdown_pct=None, total_return_pct=None, invested_pct=None, target_note=None)
        tgt = self.target_equity_from(total)
        for x in sleeves:
            self._add_target(x, tgt)
        return {
            "enabled": bool(self.s.sleeves_enabled), "as_of": now_utc().isoformat(timespec="seconds"),
            "benchmark": "SPY", "last_error": short or self.last_error,
            "account": {"net_liq": total, "target_per_sleeve": tgt,
                        "sleeves_equity": round(sum(x["equity"] or 0 for x in sleeves), 2),
                        "day_pnl": (round(sum(x["day_pnl"] for x in sleeves if x["day_pnl"] is not None), 2)
                                    if any(x["day_pnl"] is not None for x in sleeves) else None)},
            "sleeves": sleeves,
        }

    async def detail(self, sid: str) -> dict:
        d = registry.get(sid)
        base = self._sleeve_view(d, self.last_values)
        eq = base.get("equity") or 0
        st = self.db.sleeve_state(sid) or {}
        tg = _meta(st).get("targets") or {}
        holdings = []
        if sid == "swing" and self.eng.portfolio is not None:
            for r in (self.eng.portfolio._cache or {}).get("positions", []):
                holdings.append({"symbol": r["symbol"], "kind": "stock", "qty": r["qty"], "avg_cost": r.get("cost"),
                                 "last": r.get("last"), "market_value": r.get("market_value"),
                                 "weight_pct": round(float(r.get("market_value") or 0) / eq * 100, 2) if eq else None,
                                 "target_weight_pct": None, "unrealized_pnl": r.get("unrealized"),
                                 "unrealized_pct": r.get("unrealized_pct"), "note": None})
        else:
            text = await self.broker.positions_text()
            rows = {r["symbol"]: r for r in parse_position_rows(text or "")}
            try:
                from ..engine.option_exits import parse_held_options
                opts = {h.symbol.upper(): h for h in parse_held_options(text or "")}
            except Exception as exc:  # noqa: BLE001
                log.warning("held-option parse failed: %s", exc)
                opts = {}
            for h in self.db.sleeve_holdings(sid):
                q, cost = float(h["qty"]), _f(h.get("avg_cost"))
                if h["kind"] == "option":
                    o = opts.get(h["symbol"].upper())
                    last = _f(getattr(o, "mark", None)) if o else None
                    mv = q * 100 * (last if last is not None else (cost or 0))
                    upl = (cost - last) * abs(q) * 100 if (cost is not None and last is not None) else None
                    note = "short put (premium received)"
                else:
                    last = _f(rows.get(h["symbol"], {}).get("last"))
                    mv = q * (last if last is not None else (cost or 0))
                    upl = (last - cost) * q if (cost and last) else None
                    note = None
                holdings.append({"symbol": h["symbol"], "kind": h["kind"], "qty": q, "avg_cost": cost, "last": last,
                                 "market_value": round(mv, 2),
                                 "weight_pct": round(mv / eq * 100, 2) if eq else None,
                                 "target_weight_pct": round(tg[h["symbol"]] * 100, 2) if h["symbol"] in tg else None,
                                 "unrealized_pnl": round(upl, 2) if upl is not None else None,
                                 "unrealized_pct": (round(upl / abs(cost * q * (100 if h["kind"] == "option" else 1))
                                                          * 100, 2) if upl is not None and cost else None),
                                 "note": note})
        orders = [{"ts": o["ts"], "symbol": o["symbol"], "side": o["side"], "qty": o["qty"],
                   "limit_price": o["limit_price"], "status": o["status"], "filled_qty": o["filled_qty"],
                   "avg_fill_price": o["avg_fill_price"], "reason": o["reason"]}
                  for o in self.db.sleeve_orders(sid, 20)]
        month = _meta(st).get("targets_month")
        targets = [{"symbol": k, "weight_pct": round(v * 100, 2), "reason": f"ranked for {month}" if month else None}
                   for k, v in sorted(tg.items(), key=lambda kv: -kv[1])]
        return {**base, "holdings": holdings, "targets": targets, "orders": orders}

    def equity_series(self, days: int = 365) -> dict:
        """Daily equity per sleeve plus 'total' and 'spy', with a start baseline row.

        The baseline row (``baseline: True``) sits on the last stored close before the
        sleeves' common start date: each sleeve at its start capital, total = that
        close's net liq, swing = net liq minus the other sleeves' capital, spy = that
        day's SPY close. Every line is then indexed from the same starting point.
        """
        series = self.db.sleeve_equity_series(days)
        start = self.common_start_date()
        if not start:
            return {"series": series, "start_date": None}
        series = [r for r in series if r["day"] >= start]
        if (self.db.get_kv("sleeves_era") or {}).get("start") == start:
            base = None                      # after a re-base the first row is the baseline
        else:
            base = self._baseline_row(start)
        return {"series": ([base] if base else []) + series, "start_date": start}

    def common_start_date(self) -> str | None:
        """Earliest start date among the live sleeves (they all go live together)."""
        dates = [st.get("start_date") for sid in ("swing", *self.enabled_ids())
                 if (st := self.db.sleeve_state(sid)) and st.get("start_date")]
        return min(dates) if dates else None

    def _baseline_row(self, start: str) -> dict | None:
        try:
            prev = [r for r in self.db.benchmark_daily() if r["day"] < start
                    and r.get("net_liq") is not None and r.get("spy_close") is not None]
        except Exception as exc:  # noqa: BLE001 - no baseline, lines index from their first day
            log.debug("benchmark baseline unavailable: %s", exc)
            prev = []
        others = {}
        for sid in self.enabled_ids():
            st = self.db.sleeve_state(sid) or {}
            cap = _f(st.get("start_capital"))
            if cap:
                others[sid] = cap
        if not prev:
            if not others:
                return None
            day = (date.fromisoformat(start) - timedelta(days=1)).isoformat()
            return {"day": day, "baseline": True, **others}
        last = prev[-1]
        nl = float(last["net_liq"])
        return {"day": last["day"], "baseline": True, **others,
                **({"swing": round(nl - sum(others.values()), 2)} if self.s.swing_enabled else {}),
                "total": round(nl, 2), "spy": float(last["spy_close"])}
