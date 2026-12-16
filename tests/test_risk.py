"""风控层: 熔断器 / 资金流 / 高危标的 / 冷却 / 集中度 单测."""
from __future__ import annotations

from decimal import Decimal

import pytest

from app.config import settings
from app.core.ratelimit import HumanPacer, PacedClient, AsyncTokenBucket, truncated_normal_ms
from app.core.timeutil import epoch, utcnow
from app.db.repo import AssetRepo, BlacklistRepo, CapitalRepo, ItemRepo, OrderRepo
from app.finance.pricing import Quote, Route, evaluate
from app.risk import guard
from app.risk.circuit import CircuitBreaker, classify_exception
from app.risk.fingerprint import AccountEnv, FingerprintRegistry


def mk_plan(p_buy="100", p_sell="140", route=Route.A, qty=1):
    q = Quote(item_key="730:test", category="rifle", route=route,
              p_buy=Decimal(p_buy), p_sell=Decimal(p_sell),
              buy_venue="third_party" if route == Route.A else "steam_market",
              sell_venue="steam_market" if route == Route.A else "third_party",
              liquidity=50000.0, volatility=0.02)
    return evaluate(q, qty=qty)


class TestCircuitBreaker:
    @pytest.fixture(autouse=True)
    def _clean(self):
        CircuitBreaker.reset()
        yield
        CircuitBreaker.reset()

    async def test_freeze_after_three(self, session):
        for i in range(2):
            r = await CircuitBreaker.record_failure(session, "acc", "429")
            assert not r["frozen"]
        r = await CircuitBreaker.record_failure(session, "acc", "429")
        assert r["frozen"]
        frozen, left = await CircuitBreaker.is_frozen(session, "acc")
        assert frozen and left > 0

    async def test_success_resets_streak(self, session):
        await CircuitBreaker.record_failure(session, "acc", "403")
        await CircuitBreaker.record_failure(session, "acc", "403")
        await CircuitBreaker.record_success(session, "acc")
        st = CircuitBreaker.status(["acc"])["acc"]
        assert st["fail_streak"] == 0
        assert not st["frozen"]

    async def test_ban_hint_freezes_immediately(self, session):
        r = await CircuitBreaker.record_failure(session, "acc", "BANNED")
        assert r["frozen"]

    async def test_frozen_persists_to_db(self, session):
        await CircuitBreaker.record_failure(session, "acc", "CAPTCHA", threshold=1)
        from app.db.repo import AccountRepo

        row = await AccountRepo.get(session, "acc")
        assert row["status"] == "FROZEN"
        assert int(row["frozen_until"]) > epoch()

    async def test_alert_emitted(self, session):
        from app.db.repo import AlertRepo

        await CircuitBreaker.record_failure(session, "acc", "429", threshold=1)
        alerts = await AlertRepo.recent(session)
        assert any(a["code"] == "RATE_LIMITED" for a in alerts)

    def test_classify_exception(self):
        from app.collect.client import (
            AuthExpired, BannedHint, CaptchaRequired, Forbidden, RateLimited,
        )

        assert classify_exception(RateLimited()) == "429"
        assert classify_exception(Forbidden()) == "403"
        assert classify_exception(AuthExpired()) == "AUTH_EXPIRED"
        assert classify_exception(CaptchaRequired()) == "CAPTCHA"
        assert classify_exception(BannedHint()) == "BANNED"
        assert classify_exception(ValueError()) == "UNKNOWN"


class TestRateLimit:
    def test_truncated_normal_bounds(self):
        vals = [truncated_normal_ms(1500, 600, 600, 4000) for _ in range(500)]
        assert all(600 <= v <= 4000 for v in vals)
        assert 1000 < sum(vals) / len(vals) < 2000

    def test_pacer_range(self):
        p = HumanPacer()
        ds = [p.sample_delay_s() for _ in range(200)]
        assert all(0.6 <= d <= 4.0 for d in ds)
        assert len(set(round(d, 3) for d in ds)) > 50   # 不是固定间隔

    async def test_token_bucket_rate(self):
        b = AsyncTokenBucket(rate_per_min=120, capacity=2)   # 2/秒
        import time

        t0 = time.monotonic()
        for _ in range(4):
            await b.acquire(1)
        elapsed = time.monotonic() - t0
        assert elapsed >= 0.8      # 4 个 token, 容量 2 → 需等约 1s


class TestGuardCapital:
    async def test_daily_turnover_cap(self, session):
        plan = mk_plan("1000", "1400")
        d = await guard.check_capital_flow(session, "acc", plan, Decimal("2000"))
        assert not d.ok
        assert "DAILY_TURNOVER" in d.flags

    async def test_reserve_floor(self, session):
        plan = mk_plan("600", "900")
        d = await guard.check_capital_flow(session, "acc", plan, Decimal("700"))
        assert not d.ok
        assert "WALLET_RESERVE" in d.flags

    async def test_zero_pool(self, session):
        d = await guard.check_capital_flow(session, "acc", mk_plan(), Decimal("0"))
        assert not d.ok
        assert "NO_POOL" in d.flags

    async def test_ok_when_room(self, session):
        plan = mk_plan("100", "140")
        d = await guard.check_capital_flow(session, "acc", plan, Decimal("10000"))
        assert d.ok
        assert d.adjust["pool"] == "cash"     # A 线走现金池

    async def test_route_b_uses_wallet(self, session):
        plan = mk_plan("100", "140", route=Route.B)
        d = await guard.check_capital_flow(session, "acc2", plan, Decimal("10000"))
        assert d.ok
        assert d.adjust["pool"] == "wallet"


class TestGuardItemSafety:
    async def test_blacklist_blocks(self, session):
        await BlacklistRepo.add(session, "730:test", "bad", "MANUAL")
        await session.commit()
        d = await guard.check_item_safety(session, "730:test")
        assert not d.ok and "BLACKLIST" in d.flags

    async def test_unknown_item_passes(self, session):
        d = await guard.check_item_safety(session, "730:unknown")
        assert d.ok

    def test_anomaly_low_price_and_spike(self):
        from app.strategy.indicators import build_series

        prices = [100.0] * 40 + [80.0] * 2
        rows = []
        for i, p in enumerate(prices):
            rows.append({"ts": 1_700_000_000 + i * 1800, "lowest_price": p,
                         "volume_24h": 100, "sell_orders": 10 if i < 40 else 200,
                         "buy_orders": 10, "sell_qty_5": 100, "buy_qty_5": 100})
        s = build_series("k", "steam_market", rows)
        bad, why = guard.detect_anomaly(s, len(s) - 1)
        assert bad
        assert "LOW_PRICE_ANOMALY" in why

    def test_no_history(self):
        from app.strategy.indicators import build_series

        s = build_series("k", "steam_market", [
            {"ts": 1_700_000_000 + i * 60, "lowest_price": 10.0, "volume_24h": 0}
            for i in range(5)])
        bad, why = guard.detect_anomaly(s, len(s) - 1)
        assert bad and "NO_HISTORY" in why

    async def test_normal_item_passes(self):
        from app.strategy.indicators import build_series

        rows = [{"ts": 1_700_000_000 + i * 1800, "lowest_price": 100 + (i % 5),
                 "volume_24h": 100, "sell_orders": 10, "buy_orders": 10,
                 "sell_qty_5": 100, "buy_qty_5": 100} for i in range(40)]
        s = build_series("k", "steam_market", rows)
        bad, why = guard.detect_anomaly(s, len(s) - 1)
        assert not bad


class TestGuardCooldown:
    async def test_cooldown_blocks(self, session):
        now = epoch()
        await AssetRepo.upsert(session, assetid="A1", account="acc",
                               item_key="730:x", acquired_at=now,
                               hold_until=now + 168 * 3600,
                               cost_basis=Decimal("100"), state="COOLDOWN")
        await session.commit()
        d = await guard.check_cooldown(session, "A1")
        assert not d.ok and "COOLDOWN" in d.flags

    async def test_matured_passes(self, session):
        now = epoch()
        await AssetRepo.upsert(session, assetid="A2", account="acc",
                               item_key="730:x", acquired_at=now - 200 * 3600,
                               hold_until=now - 3600,
                               cost_basis=Decimal("100"), state="AVAILABLE")
        await session.commit()
        d = await guard.check_cooldown(session, "A2")
        assert d.ok

    async def test_tampered_hold_detected(self, session):
        """hold_until 早于 acquired+168h → 判定状态被篡改."""
        now = epoch()
        await AssetRepo.upsert(session, assetid="A3", account="acc",
                               item_key="730:x", acquired_at=now - 3600,
                               hold_until=now - 60,      # 假的"已到期"
                               cost_basis=Decimal("100"), state="AVAILABLE")
        await session.commit()
        d = await guard.check_cooldown(session, "A3")
        assert not d.ok
        assert "COOLDOWN_TAMPERED" in d.flags

    async def test_untracked_asset(self, session):
        d = await guard.check_cooldown(session, "nope")
        assert not d.ok and "NO_ASSET" in d.flags


class TestGuardPortfolio:
    async def test_single_item_concentration(self, session):
        d = await guard.check_portfolio(session, "acc", "730:x",
                                        Decimal("2000"), Decimal("5000"))
        assert not d.ok and "SINGLE_CONCENTRATION" in d.flags

    async def test_max_positions(self, session):
        now = epoch()
        for i in range(settings.MAX_POSITIONS):
            await AssetRepo.upsert(session, assetid=f"p{i}", account="acc",
                                   item_key="730:x", acquired_at=now,
                                   hold_until=now + 100,
                                   cost_basis=Decimal("1"), state="LISTED")
        await session.commit()
        d = await guard.check_portfolio(session, "acc", "730:x",
                                        Decimal("10"), Decimal("5000"))
        assert not d.ok and "MAX_POSITIONS" in d.flags

    async def test_ok_small_position(self, session):
        d = await guard.check_portfolio(session, "acc", "730:x",
                                        Decimal("100"), Decimal("5000"))
        assert d.ok


class TestFingerprint:
    def test_isolated_proxy(self):
        reg = FingerprintRegistry()
        reg.register(AccountEnv(account="a1", proxy_id="p1",
                                user_agent="UA1", accept_language="zh-CN"))
        with pytest.raises(ValueError):
            reg.register(AccountEnv(account="a2", proxy_id="p1",
                                    user_agent="UA2", accept_language="zh-CN"))

    def test_stable_hash(self):
        e = AccountEnv(account="a", proxy_id="p", user_agent="ua",
                       accept_language="zh-CN", timezone="Asia/Shanghai")
        assert e.fingerprint_hash() == e.fingerprint_hash()
        assert len(e.fingerprint_hash()) == 16

    def test_load_missing_file(self, tmp_path):
        reg = FingerprintRegistry.load(tmp_path / "nope.json")
        assert len(reg) == 1
        assert reg.all()[0].account.startswith("synthetic")

    def test_load_from_json(self, tmp_path):
        import json

        p = tmp_path / "acc.json"
        p.write_text(json.dumps({"accounts": [
            {"account": "x1", "proxy_id": "px1", "user_agent": "UA", "cookies": {}},
        ]}), "utf-8")
        reg = FingerprintRegistry.load(p)
        assert reg.names() == ["x1"]
        assert reg.get("x1").proxy_id == "px1"


class TestNotifier:
    def test_first_alert_and_window_boundary(self, monkeypatch):
        from types import SimpleNamespace
        from app.risk import notify

        ticks = iter([0.0, notify.DEDUPE_WINDOW - 1, notify.DEDUPE_WINDOW])
        monkeypatch.setattr(notify, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
        n = notify.Notifier()
        assert n._should_send("first")
        assert not n._should_send("first")
        assert n._should_send("first")

    async def test_local_only_when_disabled(self, session):
        from app.risk.notify import Notifier

        n = Notifier(url="", enabled=False)
        assert await n.send("WARN", "TEST", "hello") is True

    async def test_dedupe(self, session):
        from app.risk.notify import Notifier

        n = Notifier(url="", enabled=False)
        assert await n.send("WARN", "DUP", "msg", account="a")
        assert await n.send("WARN", "DUP", "msg", account="a") is False
