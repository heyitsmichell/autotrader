from app.broker.parsers import STOCK_ACCOUNT_CLASSES, parse_accounts

US = "1. ID: ACC1 Class: INDIVIDUAL_MARGIN\n2. ID: ACC2 Class: INDIVIDUAL_CASH\n"
SG = "1. ID: SG1 Class: INDIVIDUAL_MRGN\n2. ID: SG2 Class: INDIVIDUAL_US_MARGIN\n"


def _stock(text):
    return [a for a in parse_accounts(text) if a["account_class"] in STOCK_ACCOUNT_CLASSES]


def test_sg_classes_recognised():
    assert [a["account_id"] for a in _stock(SG)] == ["SG1", "SG2"]


def test_us_unchanged():
    assert [a["account_id"] for a in _stock(US)] == ["ACC1", "ACC2"]
    assert _stock("1. ID: X Class: OTHER\n") == []
