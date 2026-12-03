"""Fail-closed live lock: sleeves trade on a live account only with ALLOW_LIVE_AUTO_TRADING."""
from __future__ import annotations

from tests.test_sleeve_manager import env, logs, seed_targets  # noqa: F401
from tests.test_sleeve_manager import FakeBroker


class LiveBroker(FakeBroker):
    async def balance_text(self):
        return "Buying Power: 1000000\n"


def build(e, **kw):
    e.broker.__class__ = LiveBroker
    e.broker.prices = {"BBB": 50.0}
    seed_targets(e.db, "momentum", {"BBB": 1.0}, cash=1000.0)
    kw.setdefault("sleeve_momentum_enabled", True)
    kw.setdefault("sleeve_min_trade_usd", 5.0)
    return e.build(**kw)


LIVE = dict(broker_mode="webull", webull_environment="prod")


async def test_live_without_allow_places_nothing(env):
    eng, mgr = build(env, allow_live_auto=False, **LIVE)
    await mgr.tick()
    await mgr.tick()
    assert env.broker.placed == []
    errs = [m for m in logs(env.db) if "ALLOW_LIVE_AUTO_TRADING" in m]
    assert len(errs) == 1


async def test_live_with_allow_trades_and_alerts_once(env):
    eng, mgr = build(env, allow_live_auto=True, **LIVE)
    await mgr.tick()
    assert env.broker.placed
    assert sum("LIVE Momentum: rebalancing now" in m for m in logs(env.db)) == 1
    assert not any("ALLOW_LIVE_AUTO_TRADING" in m for m in logs(env.db))


async def test_paper_unchanged(env):
    eng, mgr = build(env)
    await mgr.tick()
    assert env.broker.placed
    assert not any("rebalancing now" in m for m in logs(env.db))


async def test_live_second_tick_same_month_no_second_alert(env):
    eng, mgr = build(env, allow_live_auto=True, **LIVE)
    await mgr.tick()
    n = len(env.broker.placed)
    for o in env.db.sleeve_orders("momentum", 20):
        env.db.update_sleeve_order(o["id"], status="filled")
    mgr._last_tick = 0.0
    await mgr.tick()
    assert len(env.broker.placed) > n
    assert sum("LIVE Momentum: rebalancing now" in m for m in logs(env.db)) == 1
    await mgr.rebalance_now("momentum")
    assert not env.db.get_kv("sleeve_live_alert:momentum")


async def test_locked_putwrite_exits_only_branch_sends_nothing(env):
    from tests.test_sleeve_sole_mode import Portfolio
    from tests.test_sleeve_manager import FakeEngine, SleeveManager, make_settings
    env.broker.__class__ = LiveBroker
    s = make_settings(allow_live_auto=False, sleeve_putwrite_enabled=True, sleeve_start_capital=500000.0, **LIVE)
    mgr = SleeveManager(FakeEngine(s, env.db, env.broker, Portfolio(1000.0, 1000.0)))

    async def boom(*a, **k):
        raise AssertionError("putwrite step must not run while locked")
    mgr._putwrite_step = boom
    await mgr.tick()
    assert env.broker.placed == [] and env.broker.opt_placed == []
