"""真实第三方价接入 signals 的验证（离线，用注入的假价格）."""
from __future__ import annotations

from decimal import Decimal

import pytest

from app.collect.collector import DEFAULT_TARGETS, SyntheticCollector
from app.core.timeutil import epoch, utcnow
from app.db.repo import ItemRepo
from app.strategy.signals import build_signals, _name_from_key


@pytest.fixture
async def seeded(session):
    """构造确定性的「低价期」场景: 长期 100 附近波动, 最后 10 点跌到 90.

    这样最后一个时点必然满足 LOW regime (pct_rank 低 + z 很负 + 买盘厚),
    A 线才会真正生成计划.
    """
    keys = []
    for name, category in DEFAULT_TARGETS[:3]:
        key = ItemRepo.make_key(730, name)
        keys.append(key)
        await ItemRepo.upsert(session, item_key=key, appid=730,
                              market_hash_name=name, category=category)
        base = epoch(utcnow()) - 200 * 3600
        rows = []
        for i in range(200):
            px = 100.0 + (i % 7) * 0.2
            if i >= 190:
                px = 90.0
            rows.append({
                "item_key": key, "source": "steam_market", "ts": base + i * 3600,
                "lowest_price": px, "median_price": px, "volume_24h": 500,
                "sell_orders": 20, "buy_orders": 60,
                "spread": 0.5, "fee_rate": 0.15,
                "sell_qty_5": 100, "buy_qty_5": 400,
            })
        from app.db.repo import TickRepo

        await TickRepo.write_many(session, rows)
    await session.commit()
    return session


class TestNameFromKey:
    def test_strip_appid(self):
        assert _name_from_key("730:AK-47 | Redline (FT)") == "AK-47 | Redline (FT)"

    def test_no_prefix(self):
        assert _name_from_key("plain name") == "plain name"

    def test_colon_in_name(self):
        assert _name_from_key("730:a:b") == "a:b"


class TestRealPriceInjection:
    async def test_estimated_when_no_prices(self, seeded):
        sigs = await build_signals(seeded, cross_discount=0.20)
        plans = [p for x in sigs for p in x.plans]
        assert plans
        for p in plans:
            if p.route.value == "A":
                assert p.detail["third_party_source"] == "estimated"

    async def test_real_price_used_when_provided(self, seeded):
        keys = [k for k in await _keys(seeded)]
        name = _name_from_key(keys[0])
        # 给一个极低的第三方价 → A 线必然高 ROI, 且 source 标为 real
        fake = {name: Decimal("1.00"), keys[0]: Decimal("1.00")}
        sigs = await build_signals(seeded, cross_discount=0.20,
                                   third_party_prices=fake)
        a_plans = [p for x in sigs for p in x.plans if p.route.value == "A"]
        assert a_plans
        target = [p for p in a_plans if p.item_key == keys[0]]
        assert target, "应能找到被注入价格的标的"
        for p in target:
            assert p.detail["third_party_source"] == "real"
            assert p.detail["third_party_price"] == pytest.approx(1.0)
            assert p.roi > Decimal("0.5")      # 1 元买入必然暴利

    async def test_partial_prices_fall_back(self, seeded):
        """只给一部分标的价，其余自动回落，不整体失败."""
        keys = [k for k in await _keys(seeded)]
        fake = {keys[0]: Decimal("1.00")}
        sigs = await build_signals(seeded, cross_discount=0.20,
                                   third_party_prices=fake)
        sources = {(p.item_key, p.route.value): p.detail["third_party_source"]
                   for x in sigs for p in x.plans}
        assert any(v == "real" for v in sources.values())
        assert any(v == "estimated" for v in sources.values())

    async def test_zero_price_ignored(self, seeded):
        keys = [k for k in await _keys(seeded)]
        fake = {keys[0]: Decimal("0")}
        sigs = await build_signals(seeded, cross_discount=0.20,
                                   third_party_prices=fake)
        for x in sigs:
            for p in x.plans:
                if p.item_key == keys[0] and p.route.value == "A":
                    assert p.detail["third_party_source"] == "estimated"


async def _keys(session):
    from app.db.repo import TickRepo

    return await TickRepo.distinct_items(session)
