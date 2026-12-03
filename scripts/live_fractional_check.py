#!/usr/bin/env python3
"""Prove, with one tiny REAL order pair, that this Webull account accepts fractional orders.

RUN ONLY ON AN EXPLICIT COMMAND FROM THE ACCOUNT OWNER. It can place real orders with real money.

What it does (the bot service must be stopped; run it on a trading day during the regular session,
for example 10:30 ET):

  1. Always (also in the default dry run): connect, print the environment, accounts, chosen account,
     balance, positions and the broker's price for the symbol. Then stop unless --send is given.
  2. --send: ask you to type  BUY $<amount> <SYMBOL> LIVE  and place ONE dollar-amount (fractional)
     BUY of at most $20, then wait for it to fill.
  3. Ask you to type  SELL <qty> <SYMBOL> LIVE  and sell exactly the shares that BUY added, as a
     decimal-quantity order. Wait for it to fill.
  4. Print a summary and a "Recommended .env" block (SLEEVE_FRACTIONAL=true|false ...).

Refuses (exit 2) when: amount is above $20 or below $1, BROKER_MODE is not webull, the environment
is not prod (unless --allow-uat), --send is used while the regular (CORE) session is not open (the
read-only dry run works at any time and only prints a note), several stock accounts exist
and WEBULL_ACCOUNT_ID is unset, or MAX_ORDER_USD is below the amount. Writes
data/live_fractional_check_<UTC timestamp>.json with every raw broker reply (no secrets).

    .venv/bin/python scripts/live_fractional_check.py --symbol AAPL --amount 10          # dry run
    .venv/bin/python scripts/live_fractional_check.py --symbol AAPL --amount 10 --send   # real
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import market  # noqa: E402
from app.broker import Broker  # noqa: E402
from app.broker.errors import BrokerError  # noqa: E402
from app.broker.parsers import STOCK_ACCOUNT_CLASSES, parse_accounts  # noqa: E402
from app.config import load_settings  # noqa: E402
from app.config.env import DATA_DIR  # noqa: E402
from app.portfolio_parsing import parse_balance, parse_orders  # noqa: E402

MAX_AMOUNT = 20.0
MIN_AMOUNT = 1.0
POLL_SECONDS = 3.0
DONE_STATUSES = {"FILLED"}
DEAD_STATUSES = {"CANCELLED", "CANCELED", "REJECTED", "FAILED", "EXPIRED"}


def _sleep(seconds: float) -> None:      # module-level so tests can replace it
    time.sleep(seconds)


def _yahoo_last(sym: str) -> float | None:
    """Latest Yahoo price (today's in-progress bar; nothing off yesterday's close during the session)."""
    try:
        from app.sleeves import data
        key = data.to_broker(sym)
        v = data.last_prices([key]).get(key)
        return float(v) if v and v > 0 else None
    except Exception as e:  # noqa: BLE001
        print(f"(Yahoo price lookup failed: {e})")
        return None


async def _balance_snap(broker) -> dict:
    """USD cash / buying power now (learn whether SG 'Cash Balance' moves at fill or at settlement)."""
    try:
        b = parse_balance(await broker.balance_text())
        return {"cash": b.get("cash"), "buying_power": b.get("buying_power")}
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)}


def _decimals_of(x: float) -> int:
    s = f"{x:.6f}".rstrip("0")
    return len(s.split(".")[1]) if "." in s else 0


def _find_order(text: str, coid: str) -> dict | None:
    for o in parse_orders(text or ""):
        if o.get("client_order_id") == coid:
            return o
    return None


def _filled_qty(o: dict | None) -> float:
    try:
        return float((o or {}).get("filled_qty") or 0)
    except (TypeError, ValueError):
        return 0.0


def _fill_price(o: dict | None):
    o = o or {}
    try:
        v = float(o.get("filled_price") or o.get("avg_fill_price") or 0)
    except (TypeError, ValueError):
        return None
    return v if v > 0 else None


def _fmt_order(o: dict | None) -> str:
    if not o:
        return "(not in order history yet)"
    return (f"status={o.get('status')} filled_qty={o.get('filled_qty')} "
            f"avg_price={o.get('avg_fill_price') or o.get('filled_price')} "
            f"qty={o.get('quantity')} type={o.get('order_type')}")


async def _wait_for(broker, coid: str, timeout: float, record: dict, label: str) -> tuple[str, dict | None]:
    """Poll the order history every POLL_SECONDS. Returns (filled|dead|timeout, last parsed row)."""
    deadline = time.monotonic() + timeout
    row = None
    while True:
        text = await broker.order_history_text()
        record.setdefault("history_polls", []).append(text)
        row = _find_order(text, coid)
        if row:
            status = str(row.get("status") or "").upper()
            print(f"  {label}: {_fmt_order(row)}")
            if status in DONE_STATUSES:
                return "filled", row
            if status in DEAD_STATUSES:
                return "dead", row
        if time.monotonic() >= deadline:
            return "timeout", row
        _sleep(POLL_SECONDS)


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Tiny real fractional-order check (see module docstring).")
    ap.add_argument("--symbol", default="AAPL")
    ap.add_argument("--amount", type=float, required=True, help=f"dollars to buy, {MIN_AMOUNT:g}..{MAX_AMOUNT:g}")
    ap.add_argument("--send", action="store_true", help="really place the orders (default: dry run)")
    ap.add_argument("--buy-type", choices=["limit", "market"], default="limit")
    ap.add_argument("--sell-type", choices=["limit", "market"], default="limit")
    ap.add_argument("--allow-uat", action="store_true", help="allow the Webull sandbox (for rehearsal)")
    ap.add_argument("--price-source", choices=["auto", "broker", "yahoo"], default="auto",
                    help="auto: broker, then Yahoo when the broker has no price (e.g. no market-data subscription)")
    ap.add_argument("--timeout", type=float, default=60.0, help="seconds to wait for each fill")
    return ap.parse_args(argv)


def _write_log(record: dict) -> Path | None:
    try:
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        path = Path(DATA_DIR) / f"live_fractional_check_{ts}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record, indent=2, default=str), encoding="utf-8")
        return path
    except Exception as e:  # noqa: BLE001
        print(f"(could not write the JSON log: {e})")
        return None


async def _run(args, s, input_fn, broker_factory, record: dict) -> int:
    from app.sleeves.data import to_broker
    sym = to_broker(args.symbol)
    amount = round(float(args.amount), 2)
    broker = broker_factory(s)
    try:
        await broker.start()
        # ---- Step 1: read-only facts -------------------------------------------------------
        print(f"Environment: {s.webull_environment} (broker mode {s.broker_mode})")
        accounts_text = await broker.call("get_account_list")
        accounts = parse_accounts(accounts_text)
        record["accounts_raw"] = accounts_text
        print("Accounts (raw):")
        print(accounts_text)
        stock = [a for a in accounts if a["account_class"] in STOCK_ACCOUNT_CLASSES] or accounts
        if not s.webull_account_id and len(stock) > 1:
            print("refused: more than one stock account and WEBULL_ACCOUNT_ID is not set. Accounts:")
            for a in stock:
                print(f"  {a['account_id']}  ({a['account_class']})")
            print("Set WEBULL_ACCOUNT_ID=<id> in .env and run again.")
            return 2
        account_id = await broker.account_id()
        record["account_id"] = account_id
        print(f"Chosen account id: {account_id}")

        bal_text = await broker.balance_text()
        record["balance_raw"] = bal_text
        bal = parse_balance(bal_text)
        print("Balance (raw):")
        print(bal_text)
        print(f"Parsed: cash={bal.get('cash')} buying_power={bal.get('buying_power')} "
              f"net_liq={bal.get('net_liq')}")
        if bal.get("account_currency"):
            print(f"Account currency: {bal.get('account_currency')}")

        before = float((await broker.positions_raw(fresh=True)).get(sym, 0.0))
        record["position_before"] = before
        print(f"Position in {sym} before: {before}")
        last = None
        broker_err = None
        snap = None
        mode = getattr(args, "price_source", "auto")
        if mode != "yahoo":
            try:
                last = await broker.last_price(sym)
            except BrokerError as e:
                broker_err = str(e)
            try:
                snap = await broker.get_snapshot(sym)
            except BrokerError as e:
                broker_err = broker_err or str(e)
                print(f"Snapshot call failed: {e}")
            if last is not None and last <= 0:
                last = None
            if last is None and snap and snap.get("price"):
                last = float(snap["price"])
        record["snapshot"] = snap
        record["broker_price_available"] = last is not None
        if last is not None:
            record["price_source_used"] = "broker"
            print(f"Broker price: yes ${last:,.2f}")
        elif mode == "broker":
            print(f"Broker price: NO ({broker_err or 'none returned'}). --price-source broker: "
                  "cannot size the test order, stopping.")
            record["last_price"] = None
            return 1
        else:
            ypx = _yahoo_last(sym)
            if ypx is None:
                print(f"Broker price: NO ({broker_err or 'none returned'}) and Yahoo has no price either. "
                      "Cannot size the test order: stopping.")
                record["last_price"] = None
                return 1
            why = "not requested" if mode == "yahoo" else f"NO ({broker_err or 'none returned'})"
            print(f"Broker price: {why} - using Yahoo ${ypx:,.2f}")
            last = ypx
            record["price_source_used"] = "yahoo"
        record["last_price"] = last
        record["broker_error"] = broker_err

        if not args.send:
            print("\nDry run: nothing was sent. Re-run with --send to place the real test orders.")
            return 0

        bp = bal.get("buying_power")
        if bp is not None and float(bp) < float(amount):
            print(f"refused: parsed USD buying power {float(bp):,.2f} is below the test amount "
                  f"${float(amount):g}. Nothing was sent.")
            return 2

        # ---- Step 2: BUY by dollar amount ---------------------------------------------------
        want = f"BUY ${amount:g} {sym} LIVE"
        print(f"\nThis will place a REAL dollar-amount BUY of ${amount:g} {sym}. Type exactly:  {want}")
        if input_fn("> ").strip() != want:
            print("Confirmation did not match; aborted, nothing was sent.")
            return 1
        buy_coid = "t" + uuid.uuid4().hex[:31]
        record["buy_coid"] = buy_coid
        buy_type = args.buy_type.upper()
        summary: dict = {"buy_accepted": False, "buy_filled": False, "sell_accepted": False,
                         "sell_filled": False}
        try:
            reply = await broker.place_order(
                sym, "BUY", round(amount / last, 4), round(last * 1.005, 2), buy_coid,
                entrust_type="AMOUNT", total_cash_amount=amount, trading_session="CORE",
                order_type=buy_type)
            record["buy_reply"] = reply
            summary["buy_accepted"] = True
            print("BUY reply (raw):")
            print(reply)
        except BrokerError as e:
            record["buy_error"] = str(e)
            print(f"BUY rejected: {e}")
            if buy_type == "LIMIT":
                print("If the message says LIMIT is not supported for amount orders, re-run with "
                      "--buy-type market (no automatic retry).")
            return _finish(s, record, summary, sym, before, None, 1)

        outcome, row = await _wait_for(broker, buy_coid, args.timeout, record, "BUY")
        record["buy_final"] = row
        if outcome == "timeout":
            print("BUY did not fill in time; cancelling it.")
            try:
                record["buy_cancel_reply"] = await broker.cancel_order(buy_coid)
                print(record["buy_cancel_reply"])
            except BrokerError as e:
                print(f"Cancel failed: {e}  -> check the Webull app NOW.")
            _, row = await _wait_for(broker, buy_coid, 6.0, record, "BUY after cancel")
            return _finish(s, record, summary, sym, before, None, 1)
        if outcome == "dead":
            print("BUY ended without filling.")
            return _finish(s, record, summary, sym, before, None, 1)
        summary["buy_filled"] = True

        # ---- Step 4: how many shares did we get -------------------------------------------
        after = before
        delta = 0.0
        for attempt in range(6):          # the position read can lag the fill: ~15 s
            after = float((await broker.positions_raw(fresh=True)).get(sym, 0.0))
            delta = round(after - before, 6)
            if delta > 0:
                break
            if attempt < 5:
                _sleep(POLL_SECONDS)
        if delta <= 0:
            hist_row = _find_order(await broker.order_history_text(), buy_coid)
            hq = _filled_qty(hist_row)
            if hq > 0:
                delta = round(hq, 6)
                print(f"Position read did not show the shares; using the BUY history filled qty {delta}.")
        record["position_after_buy"] = after
        record["balance_after_buy"] = await _balance_snap(broker)
        print(f"Balance after BUY fill: {record['balance_after_buy']}")
        record["delta"] = delta
        print(f"Position in {sym} after BUY: {after} (delta {delta})")
        if delta <= 0:
            print("!!! WARNING: the BUY filled but the share quantity could not be determined. "
                  f"SELL the {sym} shares in the Webull app NOW.")
            return _finish(s, record, summary, sym, before, after, 1)
        summary["decimals_seen"] = _decimals_of(delta)

        # ---- Step 5: SELL exactly that quantity --------------------------------------------
        qty_str = f"{delta:.6f}".rstrip("0").rstrip(".")
        want = f"SELL {qty_str} {sym} LIVE"
        print(f"\nNow sell back exactly what was bought. Type exactly:  {want}")
        if input_fn("> ").strip() != want:
            print(f"Confirmation did not match; NOT selling. You hold {delta} extra {sym}: sell it in the "
                  "Webull app if you want it gone.")
            return _finish(s, record, summary, sym, before, after, 1)
        sell_coid = "t" + uuid.uuid4().hex[:31]
        record["sell_coid"] = sell_coid
        sell_type = args.sell_type.upper()
        record["sell_type"] = args.sell_type
        try:
            reply = await broker.place_order(
                sym, "SELL", delta, round(last * 0.995, 2), sell_coid,
                trading_session="CORE", order_type=sell_type)
            record["sell_reply"] = reply
            summary["sell_accepted"] = True
            print("SELL reply (raw):")
            print(reply)
        except BrokerError as e:
            record["sell_error"] = str(e)
            print(f"SELL rejected: {e}")
            print(f"Sell the {delta} {sym} in the Webull app, or re-run with --sell-type market.")
            return _finish(s, record, summary, sym, before, after, 1)
        outcome, row = await _wait_for(broker, sell_coid, args.timeout, record, "SELL")
        record["sell_final"] = row
        if outcome == "timeout":
            print("SELL did not fill in time; cancelling it. Sell in the Webull app if needed.")
            try:
                record["sell_cancel_reply"] = await broker.cancel_order(sell_coid)
            except BrokerError as e:
                print(f"Cancel failed: {e}  -> check the Webull app NOW.")
        elif outcome == "filled":
            summary["sell_filled"] = True

        record["balance_after_sell"] = await _balance_snap(broker)
        print(f"Balance after SELL fill: {record['balance_after_sell']}")

        # ---- Step 6: final state ----------------------------------------------------------
        final = float((await broker.positions_raw(fresh=True)).get(sym, 0.0))
        record["position_final"] = final
        record["open_orders_raw"] = await broker.open_orders_text()
        print(f"\nFinal position in {sym}: {final} (before the test: {before})")
        print("Open orders (raw):")
        print(record["open_orders_raw"])
        hist = await broker.order_history_text()
        for label, coid in (("BUY", buy_coid), ("SELL", sell_coid)):
            print(f"{label} history row: {_fmt_order(_find_order(hist, coid))}")
        buy_row = _find_order(hist, buy_coid)
        summary["history_ok"] = _filled_qty(buy_row) > 0 and bool(_fill_price(buy_row))
        ok = summary["buy_filled"] and summary["sell_filled"]
        return _finish(s, record, summary, sym, before, final, 0 if ok else 1)
    finally:
        try:
            await broker.stop()
        except Exception:  # noqa: BLE001
            pass



def _finish(s, record: dict, summary: dict, sym: str, before: float, final: float | None, code: int) -> int:
    record["summary"] = summary
    leftover = None if final is None else round(final - before, 6)
    print("\n==== Summary ====")
    print(f"BUY dollar-amount order accepted: {summary['buy_accepted']}, filled: {summary['buy_filled']}")
    print(f"SELL decimal-quantity order accepted: {summary['sell_accepted']}, filled: {summary['sell_filled']}")
    print(f"Decimals seen in the position: {summary.get('decimals_seen', 'unknown')}")
    bpa = record.get("broker_price_available")
    print(f"Broker price available: {'not checked' if record.get('price_source_used') == 'yahoo' and bpa is False and (record.get('args') or {}).get('price_source') == 'yahoo' else bpa}")
    print(f"Leftover {sym} quantity vs. before the test: {leftover}")
    hist_ok = bool(summary.get("history_ok"))
    works = bool(summary["buy_filled"] and summary["sell_filled"] and hist_ok)
    print(f"Order history reports filled qty/price for AMOUNT orders: {'yes' if hist_ok else 'no'}")
    print(f"Decimal-quantity SELL filled: {'yes' if summary['sell_filled'] else 'no'}")
    if not works:
        print("The check did NOT fully pass: keep fractional trading off and send this output for review.")
    print("\nRecommended .env (copy into the live .env):")
    print(f"WEBULL_ACCOUNT_ID={record.get('account_id', '')}")
    print(f"SLEEVE_FRACTIONAL={'true' if works else 'false'}")
    print(f"SLEEVE_FRACTIONAL_ORDER_TYPE={'market' if 'market' in (record.get('buy_type'), record.get('sell_type')) or not record.get('broker_price_available') else 'limit'}")
    print("SLEEVE_FRACTIONAL_SELL=qty")
    print(f"SLEEVE_FRACTIONAL_DECIMALS={summary.get('decimals_seen', 4) or 4}")
    print(f"SLEEVE_PRICE_FALLBACK_YAHOO={'false' if record.get('broker_price_available') else 'true'}")
    return code


def main(argv: list[str] | None = None, input_fn=input, broker_factory=Broker) -> int:
    args = _parse_args(argv)
    record: dict = {"started_utc": datetime.now(timezone.utc).isoformat(), "args": vars(args)}
    record["buy_type"] = args.buy_type
    code = 2
    try:
        if not math.isfinite(args.amount) or not (MIN_AMOUNT <= args.amount <= MAX_AMOUNT):
            print(f"refused: amount must be between ${MIN_AMOUNT:g} and ${MAX_AMOUNT:g} "
                  "(max $20: this is a tiny test, not a trade)")
            return 2
        print("Make sure the live service is stopped: systemctl --user stop ai-trader-live")
        s = load_settings()
        if s.broker_mode != "webull":
            print("refused: BROKER_MODE is not webull (the mock broker proves nothing)")
            return 2
        if s.webull_environment != "prod" and not args.allow_uat:
            print(f"refused: WEBULL_ENVIRONMENT is {s.webull_environment}, not prod (use --allow-uat to rehearse)")
            return 2
        if market.order_session() != "CORE":
            if args.send:
                print("refused: the regular (CORE) session is not open now; dollar-amount orders only work "
                      "in the regular session (9:30-16:00 ET, trading days)")
                return 2
            print("Note: Market is not in the regular session now; this dry run only reads. "
                  "Run with --send during 9:30-16:00 ET (after 10:00 recommended).")
        if s.max_order_usd and s.max_order_usd < args.amount:
            print(f"refused: MAX_ORDER_USD={s.max_order_usd:g} is below the amount ${args.amount:g}. "
                  f"Set MAX_ORDER_USD={max(args.amount, 1):g} or higher in .env.")
            return 2
        code = asyncio.run(_run(args, s, input_fn, broker_factory, record))
        return code
    except KeyboardInterrupt:
        print("Interrupted. Check the Webull app for open orders.")
        code = 1
        return 1
    finally:
        record["exit_code"] = code
        if code != 2 or "accounts_raw" in record:
            path = _write_log(record)
            if path:
                print(f"Log written: {path}")


if __name__ == "__main__":
    sys.exit(main())
