"""采集层解析 / 端点 / 状态机 / 执行层 / 回测 单测 (全离线)."""
from __future__ import annotations

import json
from decimal import Decimal

import pytest

from app.collect.endpoints import (
    MarketApi, OrderBook, book_to_raw, market_listings_url, orders_histogram_url,
    parse_int, parse_price, priceoverview_url, search_render_url,
)
from app.core.timeutil import epoch, utcnow


class TestParsePrice:
    @pytest.mark.parametrize("raw,expected", [
        ("¥ 123.45", "123.45"),
        ("$1,234.56", "1234.56"),
        ("1.234,56€", "1234.56"),
        ("CDN$ 3.45", "3.45"),
        ("12.34", "12.34"),
        ("¥ 9.999,00", "9999.00"),
        ("1,234", "1234"),
        ("0.03", "0.03"),
    ])
    def test_parses(self, raw, expected):
        assert parse_price(raw) == Decimal(expected)

    @pytest.mark.parametrize("raw", [None, "", "--", "-", "n/a", "null", "0"])
    def test_invalid(self, raw):
        assert parse_price(raw) is None

    def test_numeric_passthrough(self):
        assert parse_price(12.5) == Decimal("12.5")
        assert parse_price(0) is None


class TestParseInt:
    def test_basic(self):
        assert parse_int("1,234") == 1234
        assert parse_int(42) == 42
        assert parse_int("24" + "\u00a0" + "vol") == 24
        assert parse_int(None) is None
        assert parse_int("abc") is None


class TestUrls:
    def test_priceoverview(self):
        u = priceoverview_url("AK-47 | Redline (Field-Tested)")
        assert "market/priceoverview" in u
        assert "appid=730" in u
        assert "currency=23" in u
        assert "AK-47%20%7C%20Redline" in u

    def test_listings(self):
        u = market_listings_url("AWP | Asiimov", start=100, count=10)
        assert "/listings/730/" in u
        assert "start=100" in u and "count=10" in u
        assert "country=CN" in u and "currency=23" in u

    def test_histogram(self):
        u = orders_histogram_url(17643325)
        assert "itemordershistogram" in u
        assert "item_nameid=17643325" in u
        assert "two_factor=0" in u

    def test_search(self):
        u = search_render_url(sort_column="popular")
        assert "search/render" in u and "sort_column=popular" in u
        assert "norender=1" in u


class TestOrderBook:
    def test_parse_graph_cumulative(self):
        """Steam graph 第二列是累计量, 必须差分."""
        data = {
            "success": True,
            "sell_order_graph": [["100.00", 10, "10 @ 100"], ["101.00", 25, "15 @ 101"],
                                 ["102.00", 45, "20 @ 102"]],
            "buy_order_graph": [["99.00", 8, "8 @ 99"], ["98.00", 20, "12 @ 98"]],
            "sell_order_count": "45",
            "buy_order_count": "20",
        }
        book = MarketApi._parse_book("730:x", "1", data)
        assert [p for p, _ in book.sell_graph] == [Decimal("100"), Decimal("101"),
                                                   Decimal("102")]
        assert [q for _, q in book.sell_graph] == [10, 15, 20]
        assert book.lowest_sell == Decimal("100.00")
        assert book.highest_buy == Decimal("99.00")
        assert book.sell_qty_5 == 45
        assert book.buy_qty_5 == 20

    def test_spread(self):
        book = OrderBook("730:x", "1", [(Decimal("99"), 5)], [(Decimal("101"), 5)],
                         Decimal("101"), Decimal("99"), 5, 5, 5, 5)
        assert book.spread == Decimal("2")

    def test_imbalance(self):
        book = OrderBook("730:x", "1", [], [], None, None, 10, 10, 300, 100)
        assert book.imbalance == pytest.approx(0.25)

    def test_imbalance_no_liquidity(self):
        book = OrderBook("730:x", "1", [], [], None, None, 0, 0, 0, 0)
        assert book.imbalance is None

    def test_empty_graph(self):
        book = MarketApi._parse_book("730:x", "1", {"success": True})
        assert book.sell_graph == []
        assert book.lowest_sell is None
        assert book.imbalance is None

    def test_book_to_raw(self):
        book = OrderBook("730:x", "9", [(Decimal("99"), 5)], [(Decimal("101"), 5)],
                         Decimal("101"), Decimal("99"), 5, 5, 5, 5)
        raw = json.loads(book_to_raw(book))
        assert raw["nameid"] == "9"
        assert Decimal(raw["sell_top5"][0][0]) == Decimal("101.00")
        assert raw["sell_top5"][0][1] == 5


class TestClientGuards:
    def test_ban_patterns(self):
        from app.collect.client import looks_banned

        assert looks_banned("You have been banned from the Steam Community Market")
        assert looks_banned("操作过于频繁，请稍后再试")
        assert not looks_banned("normal page content")

    def test_extract_wallet_var(self):
        from app.collect.client import _extract_var

        html = 'var g_rgWalletInfo = {"wallet_balance": "12345", "wallet_currency": 23};'
        out = _extract_var(html, "g_rgWalletInfo")
        assert out["wallet_balance"] == "12345"
        assert out["wallet_currency"] == 23

    def test_extract_missing(self):
        from app.collect.client import _extract_var

        assert _extract_var("<html>nothing</html>", "g_rgWalletInfo") is None

    def test_jsonp_unwrap(self):
        from app.collect.client import _maybe_jsonp

        assert _maybe_jsonp(')]}\'\n{"a":1}') == {"a": 1}
        assert _maybe_jsonp('{"b":2}') == {"b": 2}
        assert _maybe_jsonp("not json") is None


class TestMarketListingSplit:
    def test_split(self):
        from app.exec.market import listing_price_split

        net, fee = listing_price_split(10000)     # 100 元, 15% 费
        assert fee == 1500
        assert net == 8500

    def test_min_fee(self):
        from app.exec.market import listing_price_split

        net, fee = listing_price_split(10)        # 0.10 元 → 费 0.015 → 1.5分 → 2分?
        assert fee >= 1
        assert net + fee == 10


class TestExecutionEngine:
    async def test_client_order_id_stable(self):
        from app.exec.engine import make_client_order_id

        a = make_client_order_id("acc", "BUY", "730:x", 10000, run_tag="t1")
        b = make_client_order_id("acc", "BUY", "730:x", 10000, run_tag="t1")
        c = make_client_order_id("acc", "BUY", "730:x", 10000, run_tag="t2")
        d = make_client_order_id("acc", "SELL", "730:x", 10000, run_tag="t1")
        assert a == b
        assert a != c
        assert a != d
        assert len(a) == 32

    async def test_dry_run_buy_full_chain(self, session):
        """DRY_RUN 下跑通: 选品 → 风控 → 建单 → 资产登记."""
        from app.db.repo import AssetRepo, CapitalRepo, ItemRepo

        await ItemRepo.upsert(session, item_key="730:testitem", appid=730,
                              market_hash_name="AK-47 | Redline (Field-Tested)",
                              category="rifle")
        await CapitalRepo.init_pool(session, "cash", "dryacc", Decimal("10000"))
        await session.commit()

        from app.exec.engine import ExecutionEngine
        from app.exec.state import register_acquisition
        from app.finance.knapsack import Pick
        from app.risk.fingerprint import AccountEnv

        env = AccountEnv(account="dryacc", proxy_id="p0", user_agent="UA",
                         accept_language="zh-CN")
        eng = ExecutionEngine(session, [env], dry_run=True, run_tag="unittest")

        from app.finance.pricing import Quote, Route, evaluate

        q = Quote(item_key="730:testitem", category="rifle", route=Route.A,
                  p_buy=Decimal("100"), p_sell=Decimal("140"),
                  buy_venue="third_party", sell_venue="steam_market",
                  liquidity=50000.0, volatility=0.02)
        plan = evaluate(q)
        assert plan.passes
        pick = Pick(item_key="730:testitem", category="rifle", qty=1,
                    unit_cost=Decimal("100"), unit_profit=plan.net_per_unit,
                    plan=plan)

        await eng.open(validate=False)
        try:
            out = await eng.execute_pick(pick, account="dryacc")
        finally:
            await eng.close()

        assert out and out[0]["ok"]
        assert out[0]["dry_run"] is True
        assets = await AssetRepo.by_state(session, "COOLDOWN")
        assert len(assets) == 1
        assert assets[0]["item_key"] == "730:testitem"

    async def test_dry_run_idempotent(self, session):
        from app.db.repo import CapitalRepo, ItemRepo

        await ItemRepo.upsert(session, item_key="730:idem", appid=730,
                              market_hash_name="X", category="rifle")
        await CapitalRepo.init_pool(session, "cash", "idem", Decimal("10000"))
        await session.commit()

        from app.exec.engine import ExecutionEngine
        from app.finance.knapsack import Pick
        from app.finance.pricing import Quote, Route, evaluate
        from app.risk.fingerprint import AccountEnv

        env = AccountEnv(account="idem", proxy_id="p1", user_agent="UA",
                         accept_language="zh-CN")
        q = Quote(item_key="730:idem", category="rifle", route=Route.A,
                  p_buy=Decimal("100"), p_sell=Decimal("140"),
                  buy_venue="third_party", sell_venue="steam_market",
                  liquidity=50000.0, volatility=0.02)
        plan = evaluate(q)
        pick = Pick("730:idem", "rifle", 1, Decimal("100"),
                    plan.net_per_unit, plan)

        eng = ExecutionEngine(session, [env], dry_run=True, run_tag="fixed")
        await eng.open(validate=False)
        try:
            first = await eng.execute_pick(pick, account="idem")
            second = await eng.execute_pick(pick, account="idem")
        finally:
            await eng.close()
        assert first[0]["ok"]
        # 同一 run_tag + 同参数 → 第二次是幂等命中, 不下单
        assert not second[0]["ok"]
        assert "duplicate" in (second[0].get("reason") or "")


class TestBacktest:
    async def test_synthetic_backtest_runs(self, session):
        """完整跑一遍: 生成 → 回测 → 有统计输出."""
        from app.collect.collector import DEFAULT_TARGETS, SyntheticCollector
        from app.strategy.backtest import BtConfig, backtest_from_db

        await SyntheticCollector(seed=5, step_min=60).run(
            session, DEFAULT_TARGETS[:4], days=45, step_min=60)
        await session.commit()

        end = epoch(utcnow())
        cfg = BtConfig(step_hours=6, start_ts=end - 45 * 86400, end_ts=end)
        res = await backtest_from_db(session, cfg)
        s = res.summary()
        assert s["signals"] > 0
        assert s["trades"] >= 0
        assert 0.0 <= s["win_rate"] <= 1.0
        assert "by_route" in s and "by_regime" in s
        for tr in res.passed:
            assert tr.p_buy > 0 and tr.p_sell > 0
            assert tr.hold_days >= 7

    async def test_no_data(self, session):
        from app.strategy.backtest import BtConfig, backtest_from_db

        res = await backtest_from_db(session, BtConfig(start_ts=0, end_ts=1))
        assert "error" in res.config

    async def test_regime_filter_effect(self, session):
        from app.collect.collector import DEFAULT_TARGETS, SyntheticCollector
        from app.db.repo import TickRepo
        from app.strategy.backtest import (
            BtConfig, regime_filter_effect, threshold_sweep,
        )
        from app.strategy.indicators import build_series

        await SyntheticCollector(seed=7, step_min=60).run(
            session, DEFAULT_TARGETS[:3], days=40, step_min=60)
        await session.commit()
        smap = {}
        for k in await TickRepo.distinct_items(session):
            rows = await TickRepo.series(session, k)
            smap[k] = build_series(k, "steam_market", rows)

        end = epoch(utcnow())
        cfg = BtConfig(step_hours=6, start_ts=end - 40 * 86400, end_ts=end)
        eff = regime_filter_effect(smap, cfg)
        assert "with_filter" in eff and "without_filter" in eff
        assert eff["with_filter"]["signals"] <= eff["without_filter"]["signals"]

        sweep = threshold_sweep(smap, cfg, roi_grid=(0.02, 0.04, 0.06))
        assert len(sweep) == 3
        trades = [r["trades"] for r in sweep]
        assert trades == sorted(trades, reverse=True)   # 门槛越高成交越少


class TestStateMachineTarget:
    async def test_full_lifecycle(self, session):
        """COOLDOWN → AVAILABLE → LISTED → SOLD, 状态不回退."""
        from app.db.repo import AssetRepo
        from app.exec.state import mark_listed, mark_sold, tick, view

        now = epoch()
        await AssetRepo.upsert(session, assetid="L1", account="acc",
                               item_key="730:x", acquired_at=now - 200 * 3600,
                               hold_until=now - 3600, cost_basis=Decimal("100"),
                               state="COOLDOWN")
        await session.commit()
        await tick(session)
        assert (await view(session, "L1")).state == "AVAILABLE"
        assert await mark_listed(session, "L1", Decimal("150"))
        assert await mark_sold(session, "L1", Decimal("160"))
        v = await view(session, "L1")
        assert v.state == "SOLD"
        assert float(v.listed_price) == 150.0
