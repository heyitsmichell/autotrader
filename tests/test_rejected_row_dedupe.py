"""Repeated rejected entries are recorded once per ET day and category."""
from __future__ import annotations

from app.db import DB
from app.engine.proposals import ProposalsMixin, _failed_names


def _checks(name, detail):
    return [{"name": name, "ok": False, "detail": detail}]


def test_category_ignores_changing_numbers():
    assert _failed_names([], _checks("Daily loss", "-$10")) == _failed_names(
        "[]", _checks("Daily loss", "-$99"))
    assert _failed_names([], _checks("Spread", "1%")) != _failed_names(
        [], _checks("Daily loss", "x"))


def test_rejected_today_matches_symbol_side_and_category(tmp_path):
    engine = ProposalsMixin()
    engine.db = DB(tmp_path / "t.db")
    p = {"symbol": "AAPL", "side": "BUY", "quantity": 1, "limit_price": 100.0}
    category = _failed_names([], _checks("Daily loss", "-$10"))
    assert engine._rejected_today(p, category) is None
    pid = engine.db.add_proposal(None, p, "rejected", "x", consensus=[],
                                 risk_checks=_checks("Daily loss", "-$10"))
    assert engine._rejected_today(p, category) == pid
    assert engine._rejected_today({**p, "side": "SELL"}, category) is None
    assert engine._rejected_today({**p, "symbol": "MSFT"}, category) is None
    assert engine._rejected_today(p, _failed_names([], _checks("Spread", "1%"))) is None
