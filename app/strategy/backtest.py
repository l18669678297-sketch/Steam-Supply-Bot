"""回测: 策略真实命中率 / ROI 分布 / regime 过滤效果.

结算方式 (诚实版: 用未来真实价格, 不假设价差守恒):
  第三方价 P3 = Steam 价 P2 × (1 - BALANCE_DISCOUNT)      ← 余额折扣是 A 线的利润来源

  A 线 (现金→余额, 即时点差):
      t 时刻以 P2(t)×(1-disc) 在第三方现金买入 → 冷却 8 天 → 以 P2(t+8d)×(1-underprice) 在 Steam 挂出

  B 线 (余额→现金, 超跌回归):
      t 时刻以 P2(t) 用余额买入 → 冷却 8 天 → 在第三方按"正常价"卖出
      正常价锚 = P2(t+8d) 的 30 天均价 × (1-disc)   (第三方不会同步跟跌)
      → 所以 B 线只在 Steam 深度超跌时才成立, 这是它机会稀少的原因

两条线都过 pricing.evaluate() 真实扣费 + 8 天计息, 再按 MIN_ROI / MIN_ANNUALIZED 判定.
额外输出 by_regime 分组统计 —— 用来量化"低价期/高价期过滤"到底值多少钱.
"""
from __future__ import annotations

import math
import statistics
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Sequence

import numpy as np
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, settings as _default
from app.core.logging import get_logger
from app.core.money import D, ZERO, to_dec, yuan
from app.db.repo import EventRepo, ItemRepo, TickRepo
from app.finance.pricing import Quote, Route, TradePlan, evaluate
from app.strategy.indicators import Series, build_series, compute_metrics, moving_average
from app.strategy.regime import Regime, classify

log = get_logger("strategy.backtest")

DAY = 86400


@dataclass
class BtConfig:
    step_hours: int = 4
    hold_days: int | None = None
    discount: float | None = None        # None → settings.BALANCE_DISCOUNT
    underprice: float = 0.002            # 卖出压价
    routes: tuple[str, ...] = ("A", "B")
    min_roi: Decimal | None = None
    min_annualized: Decimal | None = None
    start_ts: int = 0
    end_ts: int = 0
    categories: dict[str, str] = field(default_factory=dict)
    event_windows: list[tuple[int, int, float]] = field(default_factory=list)
    regime_filter: bool = True           # False = 全时段采样, 用于对照
    counterparty_lag_days: int = 2       # 第三方报价滞后 Steam 的天数 (无前视假设)


@dataclass
class BtTrade:
    item_key: str
    category: str
    route: str
    signal_ts: int
    settle_ts: int
    price_at_signal: float
    settle_price: float
    regime: str
    score: float
    pct_rank: float | None
    z: float | None
    imbalance: float | None
    p_buy: float
    p_sell: float
    net_profit: float
    roi: float
    annualized: float
    passed: bool
    hold_days: int
    reject: str | None = None

    def as_dict(self) -> dict:
        return dict(self.__dict__)


@dataclass
class BtResult:
    trades: list[BtTrade] = field(default_factory=list)
    signals: int = 0
    config: dict = field(default_factory=dict)
    per_item: dict[str, dict] = field(default_factory=dict)
    equity: list[tuple[int, float]] = field(default_factory=list)

    @property
    def passed(self) -> list[BtTrade]:
        return [t for t in self.trades if t.passed]

    @property
    def win_rate(self) -> float:
        p = self.passed
        return (sum(1 for t in p if t.net_profit > 0) / len(p)) if p else 0.0

    @property
    def avg_roi(self) -> float:
        p = self.passed
        return statistics.fmean(t.roi for t in p) if p else 0.0

    @property
    def median_roi(self) -> float:
        p = self.passed
        return statistics.median(t.roi for t in p) if p else 0.0

    @property
    def total_profit(self) -> float:
        return float(sum(t.net_profit for t in self.passed))

    @property
    def total_capital(self) -> float:
        return float(sum(t.p_buy for t in self.passed))

    @property
    def avg_annualized(self) -> float:
        p = self.passed
        if not p:
            return 0.0
        vals = [t.annualized for t in p if math.isfinite(t.annualized)]
        return statistics.median(vals) if vals else 0.0

    @property
    def sharpe_per_trade(self) -> float:
        p = self.passed
        if len(p) < 2:
            return 0.0
        rs = [t.roi for t in p]
        sd = statistics.pstdev(rs)
        return (statistics.fmean(rs) / sd) if sd > 1e-9 else 0.0

    @property
    def max_consecutive_loss(self) -> int:
        best = cur = 0
        for t in sorted(self.passed, key=lambda x: x.settle_ts):
            if t.net_profit <= 0:
                cur += 1
                best = max(best, cur)
            else:
                cur = 0
        return best

    def by_regime(self) -> dict[str, dict]:
        """分 regime 统计全部交易 (不只达标的) —— 这是过滤价值的证据."""
        out: dict[str, dict] = {}
        groups: dict[str, list[BtTrade]] = {}
        for t in self.trades:
            groups.setdefault(t.regime, []).append(t)
        for k, g in groups.items():
            out[k] = {
                "n": len(g),
                "avg_roi": round(statistics.fmean(x.roi for x in g), 6),
                "median_roi": round(statistics.median(x.roi for x in g), 6),
                "win_rate": round(sum(1 for x in g if x.net_profit > 0) / len(g), 4),
                "pass_rate": round(sum(1 for x in g if x.passed) / len(g), 4),
                "total_profit": round(sum(x.net_profit for x in g), 2),
            }
        return dict(sorted(out.items()))

    def by_route(self) -> dict[str, dict]:
        out: dict[str, dict] = {}
        groups: dict[str, list[BtTrade]] = {}
        for t in self.trades:
            groups.setdefault(t.route, []).append(t)
        for k, g in groups.items():
            out[k] = {
                "n": len(g),
                "avg_roi": round(statistics.fmean(x.roi for x in g), 6),
                "win_rate": round(sum(1 for x in g if x.net_profit > 0) / len(g), 4),
                "pass_rate": round(sum(1 for x in g if x.passed) / len(g), 4),
                "total_profit": round(sum(x.net_profit for x in g), 2),
            }
        return out

    def all_stats(self) -> dict:
        """全体交易 (含未达标) 的统计 —— 用来衡量过滤本身的价值."""
        n = len(self.trades)
        if not n:
            return {"n": 0, "win_rate": 0.0, "avg_roi": 0.0, "pass_rate": 0.0}
        wins = sum(1 for t in self.trades if t.net_profit > 0)
        return {
            "n": n,
            "win_rate": round(wins / n, 4),
            "avg_roi": round(statistics.fmean(t.roi for t in self.trades), 6),
            "median_roi": round(statistics.median(t.roi for t in self.trades), 6),
            "pass_rate": round(sum(1 for t in self.trades if t.passed) / n, 4),
            "sum_profit": round(sum(t.net_profit for t in self.trades), 2),
        }

    def summary(self) -> dict:
        p = self.passed
        return {
            "all": self.all_stats(),
            "signals": self.signals,
            "trades": len(p),
            "win_rate": round(self.win_rate, 4),
            "avg_roi": round(self.avg_roi, 6),
            "median_roi": round(self.median_roi, 6),
            "avg_annualized": round(min(self.avg_annualized, 1e5), 4),
            "total_profit": round(self.total_profit, 2),
            "capital_deployed": round(self.total_capital, 2),
            "portfolio_roi": round(self.total_profit / self.total_capital, 6)
            if self.total_capital else 0.0,
            "sharpe_per_trade": round(self.sharpe_per_trade, 4),
            "max_consecutive_loss": self.max_consecutive_loss,
            "rejected_below_threshold": len(self.trades) - len(p),
            "by_regime": self.by_regime(),
            "by_route": self.by_route(),
        }

    def as_dict(self) -> dict:
        return {
            "summary": self.summary(),
            "per_item": self.per_item,
            "equity": self.equity,
            "trades": [t.as_dict() for t in self.passed][:500],
            "config": self.config,
        }


def _near_price(s: Series, target_ts: int) -> float | None:
    if s.ts.size == 0:
        return None
    i = int(np.searchsorted(s.ts, target_ts, side="left"))
    if i >= s.ts.size:
        return None
    return float(s.price[i])


def run_backtest(
    series_map: dict[str, Series],
    cfg: BtConfig,
    app_settings: Settings | None = None,
) -> BtResult:
    cs = app_settings or _default
    hold_days = int(cfg.hold_days or cs.HOLD_DAYS)
    disc = to_dec(cfg.discount if cfg.discount is not None else cs.BALANCE_DISCOUNT)
    under = to_dec(cfg.underprice)
    res = BtResult()
    res.config = {
        "step_hours": cfg.step_hours, "hold_days": hold_days,
        "balance_discount": float(disc), "underprice": float(under),
        "routes": list(cfg.routes), "start_ts": cfg.start_ts, "end_ts": cfg.end_ts,
        "min_roi": float(cfg.min_roi if cfg.min_roi is not None else cs.MIN_ROI),
        "min_annualized": float(cfg.min_annualized if cfg.min_annualized is not None
                                else cs.MIN_ANNUALIZED),
        "regime_filter": cfg.regime_filter,
        "counterparty_lag_days": cfg.counterparty_lag_days,
    }

    step = cfg.step_hours * 3600
    settle_offset = hold_days * DAY
    ma_hours = cs.window_hours.get("30d", 720)

    for item_key, s in series_map.items():
        if len(s) < 30:
            continue
        category = cfg.categories.get(item_key, "misc")
        t0 = max(cfg.start_ts, int(s.ts[0]))
        t1 = min(cfg.end_ts, int(s.ts[-1]))
        if t1 - t0 < step * 2:
            continue
        last_signal_ts = t1 - settle_offset
        if last_signal_ts <= t0:
            continue
        ts_grid = range(((t0 // step) + 1) * step, last_signal_ts, step)

        for t in ts_grid:
            idx = int(np.searchsorted(s.ts, t, side="right")) - 1
            if idx < 20:
                continue
            m = compute_metrics(s, idx, cs.windows, cs.window_hours)
            if m.price <= 0:
                continue
            active = [{"relax": r} for (a, b, r) in cfg.event_windows if a <= t <= b]
            rr = classify(m, cs, active_events=active)
            if rr.regime == Regime.REJECTED:
                continue
            # 建仓只发生在低价期: 高价期是出货窗口, 不是买入窗口
            if cfg.regime_filter and rr.regime != Regime.LOW:
                continue
            res.signals += 1

            settle_ts = t + settle_offset
            settle_px = _near_price(s, settle_ts)
            if settle_px is None or settle_px <= 0:
                continue

            vol = m.volatility if math.isfinite(m.volatility) else None

            for route in cfg.routes:
                if route == "A":
                    p_buy = yuan(to_dec(m.price) * (D(1) - disc))
                    p_sell = yuan(to_dec(settle_px) * (D(1) - under))
                    buy_venue, sell_venue = "third_party", "steam_market"
                    rt = Route.A
                else:
                    # 第三方报价滞后 Steam ~lag_days: 用结算日前 lag 天的 Steam 价
                    # 近似第三方当时挂的价, 这样 p_sell 在 t 时刻是不可知的 (无前视).
                    lag_ts = settle_ts - int(cfg.counterparty_lag_days * DAY)
                    lag_px = _near_price(s, lag_ts)
                    if lag_px is None or lag_px <= 0:
                        continue
                    p_buy = yuan(m.price)
                    p_sell = yuan(to_dec(lag_px) * (D(1) - disc))
                    buy_venue, sell_venue = "steam_market", "third_party"
                    rt = Route.B

                if p_buy <= 0 or p_sell <= 0:
                    continue

                q = Quote(
                    item_key=item_key, category=category, route=rt,
                    p_buy=p_buy, p_sell=p_sell,
                    buy_venue=buy_venue, sell_venue=sell_venue,
                    ts=t, regime=rr.regime.value, pct_rank=rr.pct_rank,
                    z_score=rr.z, imbalance=rr.imbalance, liquidity=m.liquidity,
                    volatility=vol, weight=rr.weight,
                )
                plan: TradePlan = evaluate(
                    q, daily_rate=cs.DAILY_RATE, hold_days=hold_days,
                    min_roi=cfg.min_roi, min_annualized=cfg.min_annualized,
                )
                res.trades.append(BtTrade(
                    item_key=item_key, category=category, route=route,
                    signal_ts=t, settle_ts=settle_ts,
                    price_at_signal=round(m.price, 4), settle_price=round(settle_px, 4),
                    regime=rr.regime.value, score=round(rr.score, 6),
                    pct_rank=rr.pct_rank, z=rr.z, imbalance=rr.imbalance,
                    p_buy=float(plan.p_buy), p_sell=float(plan.p_sell),
                    net_profit=float(plan.net_profit), roi=float(plan.roi),
                    annualized=float(plan.annualized), passed=plan.passes,
                    hold_days=hold_days, reject=plan.reject_reason,
                ))

    passed = sorted(res.passed, key=lambda x: x.settle_ts)
    eq = 0.0
    for tr in passed:
        eq += tr.net_profit
        res.equity.append((tr.settle_ts, round(eq, 2)))

    by_item: dict[str, list[BtTrade]] = {}
    for tr in passed:
        by_item.setdefault(tr.item_key, []).append(tr)
    for k, trs in by_item.items():
        res.per_item[k] = {
            "trades": len(trs),
            "win_rate": round(sum(1 for x in trs if x.net_profit > 0) / len(trs), 4),
            "avg_roi": round(statistics.fmean(x.roi for x in trs), 6),
            "total_profit": round(sum(x.net_profit for x in trs), 2),
            "routes": sorted({x.route for x in trs}),
        }
    res.per_item = dict(sorted(res.per_item.items(),
                               key=lambda kv: -kv[1]["total_profit"])[:30])
    return res


async def backtest_from_db(
    session: AsyncSession,
    cfg: BtConfig,
    item_keys: Sequence[str] | None = None,
    app_settings: Settings | None = None,
) -> BtResult:
    cs = app_settings or _default
    keys = list(item_keys) if item_keys else await TickRepo.distinct_items(session)
    if not keys:
        return BtResult(config={"error": "no tick data — run collect first"})

    evs = await EventRepo.between(session, cfg.start_ts, cfg.end_ts)
    cfg.event_windows = [(int(e["starts_at"]), int(e["ends_at"]),
                          float(e.get("relax") or cs.EVENT_RELAX)) for e in evs]

    series_map: dict[str, Series] = {}
    for k in keys:
        rows = await TickRepo.series(session, k)
        if len(rows) < 30:
            continue
        s = build_series(k, "steam_market", rows)
        if len(s) < 30:
            continue
        series_map[k] = s
        it = await ItemRepo.get(session, k)
        cfg.categories[k] = (it or {}).get("category") or "misc"

    if not series_map:
        return BtResult(config={"error": "insufficient bars"})
    return run_backtest(series_map, cfg, cs)


def threshold_sweep(
    series_map: dict[str, Series],
    base: BtConfig,
    roi_grid: Sequence[float] = (0.0, 0.02, 0.03, 0.04, 0.05, 0.06, 0.08),
    app_settings: Settings | None = None,
) -> list[dict]:
    """阈值敏感性: 不同 MIN_ROI 下的成交数/命中率/总收益.

    这是决定"要不要投钱"的核心表: 门槛越高, 单笔越肥, 但机会越少.
    """
    out: list[dict] = []
    for r in roi_grid:
        cfg = BtConfig(**{**base.__dict__})
        cfg.min_roi = to_dec(r)
        res = run_backtest(series_map, cfg, app_settings)
        s = res.summary()
        s["min_roi"] = r
        out.append(s)
    return out


def regime_filter_effect(
    series_map: dict[str, Series],
    base: BtConfig,
    app_settings: Settings | None = None,
) -> dict:
    """量化 regime 过滤的价值: 全时段 vs 仅 LOW/HIGH 的对比."""
    f = BtConfig(**{**base.__dict__})
    f.regime_filter = True
    on = run_backtest(series_map, f, app_settings).summary()
    f2 = BtConfig(**{**base.__dict__})
    f2.regime_filter = False
    off = run_backtest(series_map, f2, app_settings).summary()
    on_all = on.get("all", {})
    off_all = off.get("all", {})
    return {
        "with_filter": on, "without_filter": off,
        "roi_lift": round(on_all.get("avg_roi", 0) - off_all.get("avg_roi", 0), 6),
        "win_rate_lift": round(on_all.get("win_rate", 0) - off_all.get("win_rate", 0), 4),
        "pass_rate_lift": round(on_all.get("pass_rate", 0)
                                 - off_all.get("pass_rate", 0), 4),
        "opportunity_cost": (f"signals {off['signals']} → {on['signals']} "
                              f"({on['signals'] / off['signals']:.0%} 保留)"
                              if off["signals"] else "n/a"),
    }


__all__ = ["BtConfig", "BtTrade", "BtResult", "run_backtest", "backtest_from_db",
           "threshold_sweep", "regime_filter_effect"]
