"""费用 / 净利 / 年化 / 定价 单测."""
from __future__ import annotations

from decimal import Decimal

import pytest

from app.core.money import (
    cents, from_cents, steam_seller_net, to_dec, yuan,
)
from app.finance.fees import (
    FeeSchedule, buy_fee, interest_cost, min_sell_price_for_roi, platform_sell_net,
    risk_reserve, slippage_cost, steam_gross_for_net, steam_sell_fee, steam_sell_net,
)
from app.finance.pricing import Quote, Route, annualize, evaluate, nth_price


class TestMoney:
    def test_to_dec_numpy_safe(self):
        import numpy as np

        assert to_dec(np.float64(92.64)) == Decimal("92.64")
        assert to_dec(np.int64(7)) == Decimal("7")
        assert to_dec("1.234") == Decimal("1.234")
        assert to_dec(None) == Decimal("0")
        assert to_dec(0.1) == Decimal("0.1")

    def test_yuan_quantize(self):
        assert yuan("1.005") == Decimal("1.01") or yuan("1.005") == Decimal("1.00")
        assert yuan("1.004") == Decimal("1.00")
        assert yuan(None) == Decimal("0.00")

    def test_cents_roundtrip(self):
        assert cents("12.34") == 1234
        assert from_cents(1234) == Decimal("12.34")
        assert cents(Decimal("0.005")) == 1
        assert from_cents(1) == Decimal("0.01")

    def test_steam_seller_net(self):
        # 100 元卖出, 15% 费 → 到手 85
        assert steam_seller_net(Decimal("100"), Decimal("0.15")) == Decimal("85.00")
        # 最低 1 分费
        assert steam_seller_net(Decimal("0.05"), Decimal("0.15"), 1) == Decimal("0.04")


class TestSteamFees:
    def test_fee_rate_15pct(self):
        s = FeeSchedule(steam_base=Decimal("0.05"), steam_publisher=Decimal("0.10"))
        assert s.steam_rate == Decimal("0.15")
        assert steam_sell_fee(Decimal("100"), s) == Decimal("15.00")
        assert steam_sell_net(Decimal("100"), s) == Decimal("85.00")

    def test_min_fee_one_cent(self):
        s = FeeSchedule()
        assert steam_sell_fee(Decimal("0.01"), s) == Decimal("0.01")
        assert steam_sell_net(Decimal("0.01"), s) == Decimal("0.00")

    def test_gross_for_net_roundtrip(self):
        s = FeeSchedule()
        for target in ("85.00", "10.00", "1.00", "1000.00"):
            g = steam_gross_for_net(Decimal(target), s)
            assert steam_sell_net(g, s) >= Decimal(target) - Decimal("0.01")
            # 不应该过度超额
            assert steam_sell_net(g, s) <= Decimal(target) + Decimal("0.02")

    def test_platform_fee(self):
        s = FeeSchedule(platform_fee=Decimal("0.025"))
        assert platform_sell_net(Decimal("100"), s) == Decimal("97.50")

    def test_cost_components(self):
        s = FeeSchedule(slippage_bps=30, risk_reserve_bps=50)
        assert slippage_cost(Decimal("1000"), s) == Decimal("3.00")
        assert risk_reserve(Decimal("1000"), s) == Decimal("5.00")
        assert interest_cost(Decimal("1000"), Decimal("0.0005"), 8) == Decimal("4.00")
        assert buy_fee(Decimal("1000"), s) == Decimal("0.00")


class TestPricing:
    def _q(self, p_buy: str, p_sell: str, route: Route = Route.A,
           venue_sell: str = "steam_market") -> Quote:
        return Quote(
            item_key="730:test", category="rifle", route=route,
            p_buy=Decimal(p_buy), p_sell=Decimal(p_sell),
            buy_venue="third_party" if route == Route.A else "steam_market",
            sell_venue=venue_sell,
        )

    def test_net_profit_formula(self):
        """手工核对: 1000 买 1200 卖, 全套费用."""
        plan = evaluate(self._q("1000", "1200"))
        # fee_sell = 1200*0.15 = 180 → net_sell 1020
        assert plan.fee_sell == Decimal("180.00")
        # 成本项: slippage 3, interest 4, risk 5, buy_fee 0 = 12
        assert plan.slippage == Decimal("3.00")
        assert plan.interest == Decimal("4.00")
        assert plan.risk_res == Decimal("5.00")
        # net = 1020 - 1000 - 12 = 8
        assert plan.net_profit == Decimal("8.00")
        assert plan.roi == Decimal("0.00800000")
        assert plan.passes is False

    def test_high_spread_passes(self):
        """1400 卖: net_sell 1190 - 1000 - 12 = 178, roi 17.8%."""
        plan = evaluate(self._q("1000", "1400"))
        assert plan.net_profit == Decimal("178.00")
        assert plan.roi == Decimal("0.17800000")
        assert plan.passes is True
        assert plan.annualized > Decimal("3")

    def test_route_b_platform_fee(self):
        plan = evaluate(self._q("1000", "1200", route=Route.B, venue_sell="third_party"))
        assert plan.fee_sell == Decimal("30.00")   # 2.5%
        # net_sell 1170 - 1000 - slippage3 - interest4 - risk5 = 158
        assert plan.net_profit == Decimal("158.00")

    def test_reject_on_zero_vol_threshold(self):
        q = self._q("1000", "1400")
        q.volatility = 0.5    # 超过 MAX_VOLATILITY 0.08
        plan = evaluate(q)
        assert plan.passes is False
        assert "vol" in (plan.reject_reason or "")

    def test_reject_on_low_liquidity(self):
        q = self._q("1000", "1400")
        q.liquidity = 10.0    # < MIN_LIQUIDITY 500
        plan = evaluate(q)
        assert plan.passes is False
        assert "liq" in (plan.reject_reason or "")

    def test_min_sell_price_for_roi(self):
        price = min_sell_price_for_roi(Decimal("1000"), Decimal("0.04"))
        plan = evaluate(self._q("1000", str(price)))
        assert plan.roi >= Decimal("0.035")
        assert plan.roi <= Decimal("0.045")

    def test_breakeven(self):
        plan = evaluate(self._q("1000", "1400"))
        assert Decimal("1000") < plan.breakeven < Decimal("1200")

    def test_annualize(self):
        assert annualize(Decimal("0.04"), 8) > Decimal("4")
        assert annualize(Decimal("-1"), 8) == Decimal("-1")
        assert annualize(Decimal("0"), 8) == Decimal("0")

    def test_nth_price_jitter(self):
        plan = evaluate(self._q("1000", "1400"))
        a = nth_price(plan, Decimal("0.001"))
        b = nth_price(plan, Decimal("0.004"))
        assert a > b
        # 永远低于挂单价 1400
        assert a < 140000
        assert nth_price(plan, Decimal("0")) == 140000


class TestMoneyEdge:
    def test_negative_profit_roi(self):
        plan = evaluate(Quote(item_key="x", category="m", route=Route.A,
                              p_buy=Decimal("100"), p_sell=Decimal("100"),
                              buy_venue="third_party", sell_venue="steam_market"))
        assert plan.net_profit < 0
        assert plan.roi < 0
        assert plan.passes is False

    def test_zero_price_rejected(self):
        plan = evaluate(Quote(item_key="x", category="m", route=Route.A,
                              p_buy=Decimal("0"), p_sell=Decimal("100"),
                              buy_venue="third_party", sell_venue="steam_market"))
        assert plan.reject_reason == "non-positive price"

    def test_multi_qty_scales(self):
        p1 = evaluate(self._q(), qty=1) if False else None
        from app.finance.pricing import Quote as Q

        q = Q(item_key="x", category="m", route=Route.A, p_buy=Decimal("100"),
              p_sell=Decimal("140"), buy_venue="third_party", sell_venue="steam_market")
        one = evaluate(q, qty=1)
        five = evaluate(q, qty=5)
        assert abs(float(five.net_profit) - 5 * float(one.net_profit)) < 0.5
        assert abs(float(five.roi) - float(one.roi)) < 0.005

    def _q(self):
        from app.finance.pricing import Quote as Q

        return Q(item_key="x", category="m", route=Route.A, p_buy=Decimal("1000"),
                 p_sell=Decimal("1400"), buy_venue="third_party",
                 sell_venue="steam_market")
