"""信号生成: 把 DB 里的行情 + regime 变成可下单的 Quote 列表.

两条线的定价来源:
  A 线 (现金→余额): buy 在第三方(现金), sell 在 Steam 市场
  B 线 (余额→现金): buy 在 Steam 市场最低挂单, sell 在第三方

第三方价格由 ThirdPartyFeed 提供. 默认实现 ThirdPartyProxy 用
Steam 价 × (1 - cross_discount) 近似; 接真实 BUFF/悠悠/C5 采集器时
替换 feed.fetch() 即可, 上层不变.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Protocol, Sequence

import numpy as np
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, settings as _default
from app.core.logging import get_logger
from app.core.money import D, ZERO, to_dec, yuan
from app.db.repo import BlacklistRepo, EventRepo, ItemRepo, TickRepo
from app.finance.pricing import Quote, Route, TradePlan, evaluate
from app.strategy.indicators import Metrics, Series, build_series, compute_metrics, summarize
from app.strategy.regime import Regime, RegimeResult, classify

log = get_logger("strategy.signals")


class ThirdPartyFeed(Protocol):
    """第三方平台价格源接口. 真实实现应返回该平台的现金成交/挂单价."""

    async def fetch(self, item_keys: Sequence[str]) -> dict[str, Decimal]: ...


@dataclass
class ThirdPartyProxy:
    """近似实现: 第三方价 = steam 价 × (1 - discount)."""
    discount: float = 0.08

    async def fetch(self, item_keys: Sequence[str]) -> dict[str, Decimal]:
        return {}


@dataclass
class ItemSignal:
    item_key: str
    category: str
    metrics: Metrics
    regime: RegimeResult
    plans: list[TradePlan] = field(default_factory=list)
    blocked: bool = False
    block_reason: str | None = None

    @property
    def best_plan(self) -> TradePlan | None:
        if not self.plans:
            return None
        return max(self.plans, key=lambda p: float(p.net_profit))

    def as_dict(self) -> dict:
        return {
            "item_key": self.item_key, "category": self.category,
            "price": round(self.metrics.price, 4),
            "regime": self.regime.regime.value,
            "regime_reasons": self.regime.reasons,
            "score": self.regime.score, "window": self.regime.window,
            "pct_rank": _r(self.regime.pct_rank), "z": _r(self.regime.z),
            "imbalance": _r(self.regime.imbalance),
            "liquidity": round(self.metrics.liquidity, 2),
            "volatility": _r(self.regime.volatility),
            "weight": round(self.regime.weight, 4),
            "blocked": self.blocked, "block_reason": self.block_reason,
            "plans": [p.as_dict() for p in self.plans],
        }


def _r(x: float | None, n: int = 6) -> float | None:
    return None if x is None else round(x, n)


async def build_signals(
    session: AsyncSession,
    item_keys: Sequence[str] | None = None,
    cross_discount: float = 0.08,
    routes: Sequence[str] = ("A", "B"),
    cfg: Settings | None = None,
    daily_rate: Decimal | None = None,
    third_party_prices: dict[str, Decimal] | None = None,
) -> list[ItemSignal]:
    """生成信号.

    third_party_prices: 真实第三方价 {market_hash_name: 最低售价}.
        传了就优先用真实价（A 线的买入口径），
        没传或某件缺价时回落到 steam_px × (1 - cross_discount) 的近似估算。
    """
    c = cfg or _default
    keys = list(item_keys) if item_keys else await TickRepo.distinct_items(session)
    active_events = await EventRepo.active(session, appid=c.STEAM_APPID)

    out: list[ItemSignal] = []
    for key in keys:
        rows = await TickRepo.series(session, key)
        if len(rows) < 20:
            continue
        s = build_series(key, "steam_market", rows)
        if len(s) < 20:
            continue
        idx = len(s) - 1
        m = compute_metrics(s, idx, c.windows, c.window_hours)
        rr = classify(m, c, active_events=active_events)

        it = await ItemRepo.get(session, key)
        category = (it or {}).get("category") or "misc"
        sig = ItemSignal(item_key=key, category=category, metrics=m, regime=rr)

        blocked, reason = await BlacklistRepo.is_blocked(session, key)
        if blocked:
            sig.blocked, sig.block_reason = True, reason
            out.append(sig)
            continue
        if rr.regime == Regime.REJECTED:
            sig.blocked, sig.block_reason = True, "; ".join(rr.reasons)
            out.append(sig)
            continue
        if rr.regime == Regime.NEUTRAL:
            out.append(sig)
            continue

        vol = m.volatility if math.isfinite(m.volatility) else None
        steam_px = yuan(s.price[idx])
        disc = to_dec(cross_discount)

        # 第三方价: 真实采集值优先, 缺价才退回折扣估算
        name = (it or {}).get("market_hash_name") or _name_from_key(key)
        real_px = None
        if third_party_prices:
            raw_px = third_party_prices.get(name)
            if raw_px is None:
                raw_px = third_party_prices.get(key)
            if raw_px is not None:
                real_px = yuan(raw_px)
        third_px = real_px if real_px is not None and real_px > ZERO \
            else yuan(steam_px * (D(1) - disc))
        price_source = "real" if (real_px is not None and real_px > ZERO) else "estimated"
        # 卖出要留压价余量
        sell_steam = yuan(steam_px * (D(1) - D("0.002")))

        for route in routes:
            if route == "A" and rr.regime != Regime.LOW:
                continue
            if route == "B" and rr.regime != Regime.HIGH:
                continue
            if route == "A":
                q = Quote(item_key=key, category=category, route=Route.A,
                          p_buy=third_px, p_sell=sell_steam,
                          buy_venue="third_party", sell_venue="steam_market",
                          ts=int(s.ts[idx]), regime=rr.regime.value,
                          pct_rank=rr.pct_rank, z_score=rr.z, imbalance=rr.imbalance,
                          liquidity=m.liquidity, volatility=vol, weight=rr.weight)
            else:
                q = Quote(item_key=key, category=category, route=Route.B,
                          p_buy=steam_px, p_sell=third_px,
                          buy_venue="steam_market", sell_venue="third_party",
                          ts=int(s.ts[idx]), regime=rr.regime.value,
                          pct_rank=rr.pct_rank, z_score=rr.z, imbalance=rr.imbalance,
                          liquidity=m.liquidity, volatility=vol, weight=rr.weight)
            plan = evaluate(q, daily_rate=daily_rate)
            plan.detail["third_party_source"] = price_source
            plan.detail["third_party_price"] = float(third_px)
            sig.plans.append(plan)
        out.append(sig)
    out.sort(key=lambda x: (not x.blocked, x.regime.regime != Regime.LOW,
                            -(x.best_plan.net_profit if x.best_plan else ZERO)))
    return out


def _name_from_key(item_key: str) -> str:
    """去掉 appid 前缀: 730:AK-47 | Redline (FT) -> AK-47 | Redline (FT)."""
    return item_key.split(":", 1)[1] if ":" in item_key else item_key


async def real_third_party_prices(session: AsyncSession,
                                  limit: int = 40) -> dict[str, Decimal]:
    """用已绑定的平台 API 拉真实第三方价.

    没有任何平台绑定时返回空字典 —— 上层会自动回落到折扣估算，
    不会因为没绑 API 就整个流程失败.
    """
    from app.venues.registry import best_third_party_prices

    keys = await TickRepo.distinct_items(session)
    names: list[str] = []
    for k in keys[:limit]:
        it = await ItemRepo.get(session, k)
        names.append((it or {}).get("market_hash_name") or _name_from_key(k))
    if not names:
        return {}
    try:
        return await best_third_party_prices(names)
    except Exception as e:  # noqa: BLE001
        log.warning("real third-party price fetch failed", err=str(e)[:160])
        return {}


async def item_summaries(session: AsyncSession,
                         item_keys: Sequence[str] | None = None) -> list[dict]:
    keys = list(item_keys) if item_keys else await TickRepo.distinct_items(session)
    out = []
    for k in keys:
        rows = await TickRepo.series(session, k)
        s = build_series(k, "steam_market", rows)
        out.append(summarize(s))
    return out


__all__ = ["ThirdPartyFeed", "ThirdPartyProxy", "ItemSignal", "build_signals",
           "item_summaries"]
