"""费用模型: Steam 卖方费 + 第三方平台费 + 滑点/资金成本/风险准备."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from app.config import settings
from app.core.money import CENT, ZERO, D, ceil_cents, from_cents, to_dec, yuan


@dataclass(frozen=True)
class FeeSchedule:
    """一套费率快照 (可在回测里替换历史费率)."""
    steam_base: Decimal = settings.STEAM_BASE_FEE
    steam_publisher: Decimal = settings.PUBLISHER_FEE
    steam_min_fee_cents: int = settings.STEAM_MIN_FEE_CENTS
    buy_fee: Decimal = settings.BUY_FEE
    platform_fee: Decimal = settings.PLATFORM_FEE
    slippage_bps: int = settings.SLIPPAGE_BPS
    risk_reserve_bps: int = settings.RISK_RESERVE_BPS

    @property
    def steam_rate(self) -> Decimal:
        return self.steam_base + self.steam_publisher

    @classmethod
    def from_settings(cls) -> "FeeSchedule":
        return cls()

    def as_dict(self) -> dict:
        return {
            "steam_base": float(self.steam_base),
            "steam_publisher": float(self.steam_publisher),
            "steam_rate": float(self.steam_rate),
            "buy_fee": float(self.buy_fee),
            "platform_fee": float(self.platform_fee),
            "slippage_bps": self.slippage_bps,
            "risk_reserve_bps": self.risk_reserve_bps,
        }


def steam_sell_fee(gross: Decimal, sched: FeeSchedule | None = None) -> Decimal:
    """Steam 卖方手续费: gross × (5%+10%), 四舍五入到分, 最低 1 分."""
    s = sched or FeeSchedule()
    gross = yuan(gross)
    fee = yuan(gross * s.steam_rate)
    min_fee = from_cents(s.steam_min_fee_cents)
    if fee < min_fee:
        fee = min_fee
    return min(fee, gross)


def steam_sell_net(gross: Decimal, sched: FeeSchedule | None = None) -> Decimal:
    """挂 P_sell 后实际到手 (进钱包的余额)."""
    g = yuan(gross)
    return max(ZERO, yuan(g - steam_sell_fee(g, sched)))


def steam_gross_for_net(target_net: Decimal, sched: FeeSchedule | None = None) -> Decimal:
    """想拿到 target_net, 需要挂多少 (反解, 用于定价)."""
    s = sched or FeeSchedule()
    g = yuan(to_dec(target_net) / (D(1) - s.steam_rate))
    # 迭代校正 1~2 次, 处理分位取整
    for _ in range(3):
        net = steam_sell_net(g, s)
        if net >= target_net:
            break
        g = yuan(g + CENT)
    return g


def platform_sell_fee(gross: Decimal, sched: FeeSchedule | None = None) -> Decimal:
    """第三方平台卖方费 (BUFF ~2.5%)."""
    s = sched or FeeSchedule()
    return yuan(yuan(gross) * s.platform_fee)


def platform_sell_net(gross: Decimal, sched: FeeSchedule | None = None) -> Decimal:
    g = yuan(gross)
    return max(ZERO, yuan(g - platform_sell_fee(g, sched)))


def buy_fee(cost: Decimal, sched: FeeSchedule | None = None) -> Decimal:
    s = sched or FeeSchedule()
    return yuan(yuan(cost) * s.buy_fee)


def slippage_cost(notional: Decimal, sched: FeeSchedule | None = None) -> Decimal:
    s = sched or FeeSchedule()
    return yuan(yuan(notional) * D(s.slippage_bps) / D(10000))


def risk_reserve(notional: Decimal, sched: FeeSchedule | None = None) -> Decimal:
    s = sched or FeeSchedule()
    return yuan(yuan(notional) * D(s.risk_reserve_bps) / D(10000))


def interest_cost(notional: Decimal, daily_rate: Decimal | None = None,
                  hold_days: int | None = None) -> Decimal:
    rate = to_dec(daily_rate if daily_rate is not None else settings.DAILY_RATE)
    days = int(hold_days if hold_days is not None else settings.HOLD_DAYS)
    return yuan(yuan(notional) * rate * D(days))


def breakeven_sell_price(buy_price: Decimal, sched: FeeSchedule | None = None,
                         daily_rate: Decimal | None = None,
                         hold_days: int | None = None) -> Decimal:
    """保本卖价: 覆盖买入成本 + 全部费用后的 Steam 挂单价."""
    s = sched or FeeSchedule()
    p = yuan(buy_price)
    fixed = (p + buy_fee(p, s) + slippage_cost(p, s)
             + interest_cost(p, daily_rate, hold_days) + risk_reserve(p, s))
    return steam_gross_for_net(fixed, s)


def min_sell_price_for_roi(buy_price: Decimal, roi: Decimal,
                           sched: FeeSchedule | None = None,
                           daily_rate: Decimal | None = None,
                           hold_days: int | None = None) -> Decimal:
    """要达成指定 ROI, 最低挂单价.

    必须覆盖: 本金 + 买入费 + 滑点 + 计息 + 风险准备 + 目标利润,
    否则算出来的价会因为漏项而达不到 ROI.
    """
    s = sched or FeeSchedule()
    p = yuan(buy_price)
    total_cost = (p + buy_fee(p, s) + slippage_cost(p, s)
                  + interest_cost(p, daily_rate, hold_days) + risk_reserve(p, s))
    target_net = yuan(total_cost + p * to_dec(roi))
    return steam_gross_for_net(target_net, s)


__all__ = [
    "FeeSchedule", "steam_sell_fee", "steam_sell_net", "steam_gross_for_net",
    "platform_sell_fee", "platform_sell_net", "buy_fee", "slippage_cost",
    "risk_reserve", "interest_cost", "breakeven_sell_price", "min_sell_price_for_roi",
]
