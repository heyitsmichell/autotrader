"""Alerts on the real-money account carry a LIVE prefix; paper alerts are unchanged."""
import asyncio
import dataclasses

import pytest

from app.alerts import Alerts


async def _titles(settings, db, level="info", title=None):
    s = dataclasses.replace(settings, alert_ntfy_topic="t", alert_dedupe_minutes=30)
    al = Alerts(s, db)
    sent = []

    async def fake_ntfy(t, body, lvl):
        sent.append(t)
    al._ntfy = fake_ntfy
    await al.send("hello", level=level, title=title)
    return sent


@pytest.mark.asyncio
async def test_live_titles_are_tagged(test_settings, test_db):
    live = dataclasses.replace(test_settings, broker_mode="webull", webull_environment="prod")
    assert live.is_live
    assert await _titles(live, test_db) == ["LIVE Trader"]
    assert await _titles(live, test_db, level="error") == ["LIVE Trader ERROR"]
    assert await _titles(live, test_db, title="LIVE Momentum") == ["LIVE Momentum"]   # no double tag
    assert await _titles(live, test_db, title="Daily summary") == ["LIVE Daily summary"]


@pytest.mark.asyncio
async def test_paper_titles_unchanged(test_settings, test_db):
    assert not test_settings.is_live
    assert await _titles(test_settings, test_db) == ["Trader"]
    assert await _titles(test_settings, test_db, level="error") == ["Trader ERROR"]
    uat = dataclasses.replace(test_settings, broker_mode="webull", webull_environment="uat")
    assert await _titles(uat, test_db) == ["Trader"]
