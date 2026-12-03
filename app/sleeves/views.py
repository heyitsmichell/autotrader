"""SleeveManager mixin: sleeve view builder."""
from __future__ import annotations

from ._common import *  # noqa: F401,F403


class ViewsMixin:
    # ------------------------------------------------------------------ API views
    def _sleeve_view(self, d: registry.SleeveDef, values: dict) -> dict:
        s = self.s
        st = self.db.sleeve_state(d.id) or {}
        v = values.get(d.id) or {}
        eq = v.get("equity")
        enabled = s.sleeves_enabled and ((d.id == "swing" and s.swing_enabled) or d.id in self.enabled_ids())
        s0 = st.get("start_capital")
        if d.id == "swing":
            start = float(s0 or 0)
        else:
            start = float(s0) if s0 is not None else float(s.sleeve_start_capital or 0)
        series = [r for r in self.db.sleeve_equity_series(400) if r.get(d.id) is not None]
        if d.id == "swing" and not start:
            from .. import results
            start = results.swing_start(self.db) or 0.0
            if not start and series:
                start = float(series[0][d.id])
        prev = next((r[d.id] for r in reversed(series) if r["day"] < now_et().date().isoformat()), None)
        peak = _f(st.get("peak_equity")) or eq
        rets = []
        for a, b in zip(series, series[1:]):
            if a[d.id]:
                rets.append(b[d.id] / a[d.id] - 1)
        sharpe = vol = None
        if len(rets) >= 20:
            m = sum(rets) / len(rets)
            sd = (sum((x - m) ** 2 for x in rets) / (len(rets) - 1)) ** 0.5
            vol = sd * math.sqrt(252) * 100
            sharpe = (m / sd * math.sqrt(252)) if sd > 0 else None
        holds = self.db.sleeve_holdings(d.id) if d.id != "swing" else []
        status = "disabled" if not enabled else ("paused" if st.get("paused") else "active")
        reason = st.get("pause_reason") if st.get("paused") else None
        if d.id != "swing" and enabled and not st.get("paused"):
            if self.db.sleeve_orders(d.id, 5, OPEN_STATUSES):
                status, reason = "active", "orders working"
            elif not holds:
                status, reason = "waiting", "waiting for the first trade (CORE session, after " \
                                            f"{s.sleeve_rebalance_after_et} ET)"
        last_rb = st.get("last_rebalance")
        nxt = None
        if d.id in ("momentum", "vaa"):
            base = datetime.fromisoformat(last_rb).date() if last_rb else None
            nxt = (next_rebalance_day(base).isoformat() if base else now_et().date().isoformat())
        elif d.id == "putwrite":
            put = next((h for h in holds if h["kind"] == "option"), None)
            occ = parse_occ(put["symbol"]) if put else None
            nxt = occ["expiration"] if occ else now_et().date().isoformat()
        invested = v.get("invested")
        if d.id == "putwrite":      # what is committed is the cash securing the puts, not their mark
            invested = round(sum(abs(float(h["qty"])) * 100 * (parse_occ(h["symbol"]) or {}).get("strike", 0)
                                 for h in holds if h["kind"] == "option"), 2) or (invested if holds else 0.0)
        if d.id == "swing" and self.eng.portfolio is not None and self.eng.portfolio._cache:
            invested = sum(float(r.get("market_value") or 0) for r in self.eng.portfolio._cache.get("positions", []))
        return {
            "id": d.id, "name": d.name, "color_slot": d.color_slot, "description": d.description,
            "rebalance_rule": d.rebalance_rule, "expected": d.expected,
            "status": status, "status_reason": reason,
            "start_capital": start or None, "start_date": st.get("start_date"),
            "equity": eq, "cash": v.get("cash"), "invested": invested,
            "invested_pct": round(invested / eq * 100, 1) if eq and invested is not None else None,
            "day_pnl": round(eq - prev, 2) if eq is not None and prev else None,
            "day_pnl_pct": round((eq / prev - 1) * 100, 2) if eq is not None and prev else None,
            "total_return_pct": round((eq / start - 1) * 100, 2) if eq and start else None,
            "peak_equity": peak, "drawdown_pct": round((eq / peak - 1) * 100, 2) if eq and peak else None,
            "pause_dd_pct": s.sleeve_pause_dd_pct,
            "positions_n": (len(holds) if d.id != "swing" else
                            len((self.eng.portfolio._cache or {}).get("positions", []))
                            if self.eng.portfolio is not None else None),
            "last_rebalance": last_rb, "next_rebalance": nxt,
            "live": {"days": len(rets), "sharpe": round(sharpe, 2) if sharpe is not None else None,
                     "vol": round(vol, 1) if vol is not None else None},
        }


    # ------------------------------------------------------------------ targets
    def target_equity_from(self, net_liq: float | None) -> float | None:
        """Every sleeve (swing included) aims for net liq / (enabled non-swing sleeves + 1)."""
        if not net_liq or net_liq <= 0 or not self.s.sleeves_enabled:
            return None
        n = len(self.enabled_ids()) + (1 if self.s.swing_enabled else 0)
        return round(net_liq / n, 2) if n else None

    def _add_target(self, x: dict, tgt: float | None) -> None:
        x["target"], x["target_note"] = None, None
        eq = x.get("equity")
        if tgt is None or x.get("status") == "disabled" or eq is None:
            if tgt is not None and x.get("status") != "disabled":
                x["target"] = tgt
            return
        x["target"] = tgt
        sid, nxt = x["id"], x.get("next_rebalance")
        if abs(eq - tgt) <= 0.02 * tgt:
            note = "at target"
        elif eq > tgt:
            if sid == "putwrite":
                held_put = any(h["kind"] == "option" for h in self.db.sleeve_holdings("putwrite"))
                note = (f"moves to target at the {nxt} put expiry" if held_put
                        else "moves to target when the next put is sold")
            elif sid == "swing":
                note = "account remainder"
            else:
                note = f"moves to target at the {nxt} rebalance"
        elif sid == "vaa":
            note = "funded from cash freed by strategies above target, then buys"
        elif sid == "swing":
            note = "grows from freed cash that VAA does not need"
        else:
            note = "below target; not topped up (only VAA and swing receive freed cash)"
        x["target_note"] = note
