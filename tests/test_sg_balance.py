"""Webull Singapore multi-currency balance text: the sleeves see the USD section."""
from app.portfolio_parsing import parse_balance

SG = """=== Account Balance ===
Currency: SGD
Total Cash Balance: 1366.17
Total Market Value: 36.82
Total Unrealized P&L: -141.01
--- HKD ---
Cash Balance: 0.00
Settled Cash: N/A
Unsettled Cash: N/A
Market Value: 0.00
Buying Power: 0.00
Unrealized P&L: 0.00
Available Withdrawal:N/A
--- SGD ---
Cash Balance: 72.16
Settled Cash: N/A
Unsettled Cash: N/A
Market Value: 0.00
Buying Power: 72.16
Unrealized P&L: 0.00
Available Withdrawal:N/A
--- USD ---
Cash Balance: 1001.61
Settled Cash: N/A
Unsettled Cash: N/A
Market Value: 28.50
Buying Power: 1001.60
Unrealized P&L: -109.15
Available Withdrawal:N/A
--- CNH ---
Cash Balance: 0.00
Settled Cash: N/A
Unsettled Cash: N/A
Market Value: 0.00
Buying Power: 0.00
Unrealized P&L: 0.00
Available Withdrawal:N/A
"""

US = """=== Account Balance ===
Currency: USD
Total Cash Balance: 1000.00
Total Market Value: 250.00
Net Liquidation: 1250.00
Buying Power: 900.00
"""


def test_sg_uses_usd_section():
    b = parse_balance(SG)
    assert b["currency"] == "USD"
    assert b["cash"] == 1001.61 and b["buying_power"] == 1001.60
    assert b["market_value"] == 28.5 and b["unrealized"] == -109.15
    assert b["net_liq"] == 1030.11
    assert b["settled_cash"] is None and b["available_withdrawal"] is None
    assert b["account_currency"] == "SGD" and b["account_total_cash"] == 1366.17
    assert b["multi_currency"] is True and not b.get("net_liq_derived")


def test_flat_us_text_unchanged():
    assert parse_balance(US) == {"currency": "USD", "cash": 1000.0, "market_value": 250.0,
                                 "net_liq": 1250.0, "buying_power": 900.0}


def test_flat_text_without_net_liq_still_derived():
    b = parse_balance("Currency: USD\nTotal Cash Balance: 10\nTotal Market Value: 5\n")
    assert b["net_liq"] == 15 and b["net_liq_derived"] is True


def test_multi_currency_without_usd_section_fails_closed():
    txt = SG.split("--- USD ---")[0] + "--- CNH ---\nCash Balance: 0.00\nBuying Power: 0.00\n"
    b = parse_balance(txt)
    assert b == {"currency": "SGD", "account_currency": "SGD", "multi_currency": True}
    from app.portfolio_parsing import balance_is_empty
    assert balance_is_empty(b)


def test_non_usd_flat_sections_without_usd_fail_closed():
    b = parse_balance("Currency: SGD\nTotal Cash Balance: 500\n--- SGD ---\nCash Balance: 500\nBuying Power: 500\n")
    assert b.get("cash") is None and b.get("buying_power") is None and b.get("net_liq") is None


def test_net_liquidation_line_is_not_multi_currency():
    txt = US + "--- USD ---\nCash Balance: 1.0\n--- SGD ---\nCash Balance: 2.0\n"
    b = parse_balance(txt)
    assert b["net_liq"] == 1250.0 and "multi_currency" not in b
