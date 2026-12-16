"""真实净利 + 年化 (Decimal 全程).

路线 A (现金→余额): 第三方现金买入 P_buy → 冷却 → Steam 挂 P_sell → 钱包增加
路线 B (余额→现金): Steam 低价买入 P_buy → 冷却 → 第三方挂 P_sell → 现金回收

net_profit = P_sell - P_buy - fee_sell - fee_buy - slippage - interest - risk_res
roi        = net_profit / P_buy
annualized = (1+roi) ** (365/HOLD_DAYS) - 1
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum
from typing import Any

from app.config import settings
from app.core.money import D, ZERO, to_dec, yuan
from app.finance.fees import (
    FeeSchedule, buy_fee, interest_cost, min_sell_price_for_roi, risk_reserve,
    slippage_cost, steam_sell_fee, steam_sell_net,
)


class Route(str, Enum):
    A = "A"    # 现金 → 余额
    B = "B"    # 余额 → 现金


@dataclass
class Quote:
    """一个套利机会的原始报价.

    p_buy:   买入价 (A线=第三方现金价; B线=Steam 市场最低挂单)
    p_sell:  卖出价 (A线=Steam 市场最低挂单; B线=第三方售价)
    """
    item_key: str
    category: str
    route: Route
    p_buy: Decimal
    p_sell: Decimal
    buy_venue: str
    sell_venue: str
    ts: int = 0
    qty_available: int = 1
    regime: str | None = None
    pct_rank: float | None = None
    z_score: float | None = None
    imbalance: float | None = None
    liquidity: float = 0.0
    volatility: float | None = None
    weight: float = 1.0        # 波动率降权系数
    meta: dict = field(default_factory=dict)


@dataclass
class TradePlan:
    item_key: str
    category: str
    route: Route
    p_buy: Decimal
    p_sell: Decimal
    buy_venue: str
    sell_venue: str
    qty: int = 1

    fee_sell: Decimal = ZERO
    fee_buy: Decimal = ZERO
    slippage: Decimal = ZERO
    interest: Decimal = ZERO
    risk_res: Decimal = ZERO
    net_profit: Decimal = ZERO
    net_per_unit: Decimal = ZERO
    roi: Decimal = ZERO
    annualized: Decimal = ZERO
    breakeven: Decimal = ZERO
    min_sell_for_roi: Decimal = ZERO

    hold_days: int = 8
    capital_used: Decimal = ZERO
    regime: str | None = None
    pct_rank: float | None = None
    z_score: float | None = None
    imbalance: float | None = None
    liquidity: float = 0.0
    volatility: float | None = None
    passes: bool = False
    reject_reason: str | None = None
    detail: dict = field(default_factory=dict)

    @property
    def capital_cents(self) -> int:
        return int((self.capital_used * 100).to_integral_value())

    def as_dict(self) -> dict:
        return {
            "item_key": self.item_key, "category": self.category, "route": self.route.value,
            "buy_venue": self.buy_venue, "sell_venue": self.sell_venue,
            "p_buy": float(self.p_buy), "p_sell": float(self.p_sell), "qty": self.qty,
            "fee_sell": float(self.fee_sell), "fee_buy": float(self.fee_buy),
            "slippage": float(self.slippage), "interest": float(self.interest),
            "risk_res": float(self.risk_res), "net_profit": float(self.net_profit),
            "net_per_unit": float(self.net_per_unit), "roi": float(self.roi),
            "annualized": float(self.annualized),
            "breakeven": float(self.breakeven),
            "min_sell_for_roi": float(self.min_sell_for_roi),
            "hold_days": self.hold_days, "capital_used": float(self.capital_used),
            "regime": self.regime, "pct_rank": self.pct_rank, "z_score": self.z_score,
            "imbalance": self.imbalance, "liquidity": self.liquidity,
            "volatility": self.volatility, "passes": self.passes,
            "reject_reason": self.reject_reason,
        }


def annualize(roi: Decimal, hold_days: int | None = None) -> Decimal:
    """(1+roi)^(365/hold) - 1; roi ≤ -1 时返回 -1."""
    days = int(hold_days if hold_days is not None else settings.HOLD_DAYS)
    r = to_dec(roi)
    if r <= D(-1):
        return D(-1)
    exp = D(365) / D(max(1, days))
    # Decimal 没有分数次幂 → 走 float 再回 Decimal (仅用于展示/门槛比较)
    val = (1.0 + float(r)) ** float(exp) - 1.0
    return to_dec(round(val, 8))


def evaluate(
    q: Quote,
    sched: FeeSchedule | None = None,
    daily_rate: Decimal | None = None,
    hold_days: int | None = None,
    min_roi: Decimal | None = None,
    min_annualized: Decimal | None = None,
    qty: int = 1,
) -> TradePlan:
    """核心: 把一个报价算成可下单/不可下单的计划."""
    s = sched or FeeSchedule()
    rate = to_dec(daily_rate if daily_rate is not None else settings.DAILY_RATE)
    days = int(hold_days if hold_days is not None else settings.HOLD_DAYS)
    qty = max(1, int(qty))

    p_buy = yuan(q.p_buy)
    p_sell = yuan(q.p_sell)

    plan = TradePlan(
        item_key=q.item_key, category=q.category, route=q.route,
        p_buy=p_buy, p_sell=p_sell, buy_venue=q.buy_venue, sell_venue=q.sell_venue,
        qty=qty, hold_days=days, regime=q.regime, pct_rank=q.pct_rank,
        z_score=q.z_score, imbalance=q.imbalance, liquidity=q.liquidity,
        volatility=q.volatility,
    )

    if p_buy <= ZERO or p_sell <= ZERO:
        plan.reject_reason = "non-positive price"
        return plan

    total_buy = yuan(p_buy * qty)
    total_sell = yuan(p_sell * qty)

    # 卖出侧费用
    if q.sell_venue == "steam_market":
        plan.fee_sell = yuan(steam_sell_fee(p_sell, s) * qty)
        net_sell = yuan(steam_sell_net(total_sell, s))
    else:
        from app.finance.fees import platform_sell_net
        plan.fee_sell = yuan(total_sell - platform_sell_net(total_sell, s))
        net_sell = platform_sell_net(total_sell, s)

    plan.fee_buy = yuan(buy_fee(total_buy, s))
    plan.slippage = yuan(slippage_cost(total_buy, s))
    plan.risk_res = yuan(risk_reserve(total_buy, s))
    plan.interest = yuan(interest_cost(total_buy, rate, days))

    plan.net_profit = yuan(net_sell - total_buy - plan.fee_buy - plan.slippage
                           - plan.interest - plan.risk_res)
    plan.net_per_unit = yuan(plan.net_profit / D(qty))
    plan.capital_used = total_buy
    plan.roi = (plan.net_profit / total_buy).quantize(D("0.00000001"))
    plan.annualized = annualize(plan.roi, days)
    plan.breakeven = _breakeven(q, s, rate, days)
    plan.min_sell_for_roi = _min_sell(q, s, rate, days,
                                      min_roi if min_roi is not None else settings.MIN_ROI)

    # ── 门槛 ──
    target_roi = to_dec(min_roi if min_roi is not None else settings.MIN_ROI)
    target_ann = to_dec(min_annualized if min_annualized is not None else settings.MIN_ANNUALIZED)
    reasons: list[str] = []
    if plan.roi < target_roi:
        reasons.append(f"roi {float(plan.roi):.4f} < {float(target_roi):.4f}")
    if plan.annualized < target_ann:
        reasons.append(f"ann {float(plan.annualized):.4f} < {float(target_ann):.4f}")
    if q.volatility is not None and q.volatility > float(settings.MAX_VOLATILITY):
        reasons.append(f"vol {q.volatility:.4f} too high")
    if q.liquidity and q.liquidity < float(settings.MIN_LIQUIDITY):
        reasons.append(f"liq {q.liquidity:.0f} too low")
    plan.passes = not reasons
    plan.reject_reason = "; ".join(reasons) if reasons else None
    plan.detail = {
        "net_sell": float(net_sell), "total_buy": float(total_buy),
        "total_sell": float(total_sell), "fee_rate_steam": float(s.steam_rate),
        "daily_rate": float(rate), "hold_days": days, "qty": qty,
        "gross_spread_pct": float((p_sell - p_buy) / p_buy) if p_buy else 0.0,
    }
    return plan


def _breakeven(q: Quote, s: FeeSchedule, rate: Decimal, days: int) -> Decimal:
    p = yuan(q.p_buy)
    cost = p + buy_fee(p, s) + slippage_cost(p, s) + interest_cost(p, rate, days) \
        + risk_reserve(p, s)
    if q.sell_venue == "steam_market":
        from app.finance.fees import steam_gross_for_net
        return steam_gross_for_net(cost, s)
    return yuan(cost / (D(1) - s.platform_fee))


def _min_sell(q: Quote, s: FeeSchedule, rate: Decimal, days: int, roi: Decimal) -> Decimal:
    """达成 roi 的最低挂单价 (覆盖全部成本项)."""
    p = yuan(q.p_buy)
    total_cost = (p + buy_fee(p, s) + slippage_cost(p, s)
                  + interest_cost(p, rate, days) + risk_reserve(p, s))
    target_net = yuan(total_cost + p * to_dec(roi))
    if q.sell_venue == "steam_market":
        from app.finance.fees import steam_gross_for_net
        return steam_gross_for_net(target_net, s)
    return yuan(target_net / (D(1) - s.platform_fee))


def nth_price(plan: TradePlan, jitter: Decimal | None = None) -> int:
    """卖出挂单价(分) = 最低挂单价 × (1 - jitter), jitter ∈ [0.001, 0.004].

    避免机器人式精确压价: 永不低于市场最低价太多, 但也不取整到分.
    """
    import random

    j = to_dec(jitter) if jitter is not None else to_dec(
        random.uniform(float(settings.UNDERPRICE_JITTER_MIN),
                       float(settings.UNDERPRICE_JITTER_MAX)))
    px = yuan(plan.p_sell * (D(1) - j))
    cents = int((px * 100).to_integral_value())
    return max(1, cents)


__all__ = ["Route", "Quote", "TradePlan", "evaluate", "annualize", "nth_price"]
