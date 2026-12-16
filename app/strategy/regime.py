"""高价期 / 低价期判定 + 事件放宽.

低价期: pct_rank ≤ 0.15  AND  z ≤ -1.2   AND  imbalance ≥ 0.55
高价期: pct_rank ≥ 0.85  AND  z ≥ 1.2    AND  imbalance ≤ 0.45
event_calendar 命中窗口 → 阈值统一放宽 EVENT_RELAX (默认 0.05)
硬门槛: liquidity < MIN_LIQUIDITY 剔除; volatility > MAX_VOLATILITY 降权
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Sequence

from app.config import Settings, settings as _default_settings
from app.core.money import to_dec
from app.strategy.indicators import Metrics


class Regime(str, Enum):
    LOW = "LOW"          # 低价期 → 适合建仓 (A 线)
    HIGH = "HIGH"        # 高价期 → 适合出货 (B 线)
    NEUTRAL = "NEUTRAL"
    REJECTED = "REJECTED"


@dataclass
class Thresholds:
    pct_rank_low: float
    pct_rank_high: float
    z_low: float
    z_high: float
    imbalance_low: float
    imbalance_high: float
    relax: float = 0.0

    @classmethod
    def from_settings(cls, cfg: Settings | None = None, relax: float = 0.0) -> "Thresholds":
        c = cfg or _default_settings
        return cls(
            pct_rank_low=float(c.PCT_RANK_LOW) + relax,
            pct_rank_high=float(c.PCT_RANK_HIGH) - relax,
            z_low=float(c.Z_LOW) + relax * 10,      # z 量纲不同, 放宽按 10 倍
            z_high=float(c.Z_HIGH) - relax * 10,
            imbalance_low=float(c.IMBALANCE_LOW) + relax,
            imbalance_high=float(c.IMBALANCE_HIGH) - relax,
            relax=relax,
        )

    def as_dict(self) -> dict:
        return {
            "pct_rank_low": round(self.pct_rank_low, 4),
            "pct_rank_high": round(self.pct_rank_high, 4),
            "z_low": round(self.z_low, 4), "z_high": round(self.z_high, 4),
            "imbalance_low": round(self.imbalance_low, 4),
            "imbalance_high": round(self.imbalance_high, 4),
            "relax": round(self.relax, 4),
        }


@dataclass
class RegimeResult:
    regime: Regime
    reasons: list[str] = field(default_factory=list)
    # 评分: 越接近 1 越极端, 用于排序
    score: float = 0.0
    window: str = "30d"
    pct_rank: float | None = None
    z: float | None = None
    imbalance: float | None = None
    liquidity: float = 0.0
    volatility: float | None = None
    weight: float = 1.0             # 波动率降权系数
    thresholds: dict = field(default_factory=dict)

    @property
    def is_actionable(self) -> bool:
        return self.regime in (Regime.LOW, Regime.HIGH)


def pick_window(m: Metrics, prefer: str = "30d", fallback_order: Sequence[str] = ("30d", "7d", "90d", "1d")) -> str:
    """选一个当前有足够样本的窗口."""
    order = [prefer] + [w for w in fallback_order if w != prefer]
    for w in order:
        if m.pct_rank.get(w) is not None and m.z_score.get(w) is not None:
            return w
    for w in m.pct_rank:
        if m.pct_rank[w] is not None:
            return w
    return prefer


def classify(
    m: Metrics,
    cfg: Settings | None = None,
    active_events: Sequence[dict] | None = None,
    window: str | None = None,
) -> RegimeResult:
    c = cfg or _default_settings
    relax = _event_relax(active_events, c)
    th = Thresholds.from_settings(c, relax)

    reasons: list[str] = []
    # ── 硬门槛 ──
    if m.liquidity < float(c.MIN_LIQUIDITY):
        return RegimeResult(
            regime=Regime.REJECTED,
            reasons=[f"liquidity {m.liquidity:.0f} < {float(c.MIN_LIQUIDITY):.0f}"],
            liquidity=m.liquidity, volatility=_finite(m.volatility),
            thresholds=th.as_dict(),
        )

    vol = _finite(m.volatility)
    weight = 1.0
    if vol is not None and vol > float(c.MAX_VOLATILITY):
        reasons.append(f"vol {vol:.4f} > {float(c.MAX_VOLATILITY):.4f} → 降权")
        weight = float(c.MAX_VOLATILITY) / vol
        weight = max(0.25, min(1.0, weight))

    w = window or pick_window(m)
    pr = m.pct_rank.get(w)
    z = m.z_score.get(w)
    imb = m.imbalance

    res = RegimeResult(
        regime=Regime.NEUTRAL, reasons=reasons, window=w, pct_rank=pr, z=z,
        imbalance=imb, liquidity=m.liquidity, volatility=vol, weight=weight,
        thresholds=th.as_dict(),
    )
    if pr is None or z is None:
        res.reasons.append(f"insufficient history for window {w}")
        return res

    # ── 低价期 ──
    if pr <= th.pct_rank_low and z <= th.z_low and (imb is None or imb >= th.imbalance_low):
        res.regime = Regime.LOW
        res.reasons.append(
            f"LOW: pct_rank {pr:.3f}≤{th.pct_rank_low:.3f}, z {z:.2f}≤{th.z_low:.2f}, "
            f"imb {imb if imb is None else round(imb, 3)}≥{th.imbalance_low:.3f}"
        )
        res.score = _score_low(pr, z, imb, th)
        return res

    # ── 高价期 ──
    if pr >= th.pct_rank_high and z >= th.z_high and (imb is None or imb <= th.imbalance_high):
        res.regime = Regime.HIGH
        res.reasons.append(
            f"HIGH: pct_rank {pr:.3f}≥{th.pct_rank_high:.3f}, z {z:.2f}≥{th.z_high:.2f}, "
            f"imb {imb if imb is None else round(imb, 3)}≤{th.imbalance_high:.3f}"
        )
        res.score = _score_high(pr, z, imb, th)
        return res

    # ── 不满足, 记录差在哪里 ──
    miss = []
    if pr > th.pct_rank_low and pr < th.pct_rank_high:
        miss.append(f"pct_rank {pr:.3f} in dead zone")
    if z > th.z_low and z < th.z_high:
        miss.append(f"z {z:.2f} in dead zone")
    if imb is not None and th.imbalance_high < imb < th.imbalance_low:
        miss.append(f"imb {imb:.3f} neutral")
    res.reasons.extend(miss or ["no regime condition met"])
    return res


def _score_low(pr: float, z: float, imb: float | None, th: Thresholds) -> float:
    """越低分位 + 越负 z + 越厚买盘 → 越接近 1."""
    s_pr = _clamp((th.pct_rank_low - pr) / max(1e-6, th.pct_rank_low)) * 0.4 + 0.6
    s_z = _clamp((th.z_low - z) / 2.0) * 0.35 + 0.65
    s_imb = 0.8 if imb is None else _clamp((imb - th.imbalance_low) / 0.3) * 0.25 + 0.75
    return round(min(1.0, s_pr * 0.45 + s_z * 0.35 + s_imb * 0.20), 6)


def _score_high(pr: float, z: float, imb: float | None, th: Thresholds) -> float:
    s_pr = _clamp((pr - th.pct_rank_high) / max(1e-6, 1 - th.pct_rank_high)) * 0.4 + 0.6
    s_z = _clamp((z - th.z_high) / 2.0) * 0.35 + 0.65
    s_imb = 0.8 if imb is None else _clamp((th.imbalance_high - imb) / 0.3) * 0.25 + 0.75
    return round(min(1.0, s_pr * 0.45 + s_z * 0.35 + s_imb * 0.20), 6)


def _clamp(x: float) -> float:
    return max(0.0, min(1.0, x))


def _finite(x: float | None) -> float | None:
    if x is None:
        return None
    try:
        import math

        return x if math.isfinite(x) else None
    except Exception:
        return None


def _event_relax(active_events: Sequence[dict] | None, cfg: Settings) -> float:
    """事件窗口取最大 relax; 无事件返回 0."""
    if not active_events:
        return 0.0
    best = 0.0
    for e in active_events:
        try:
            r = float(e.get("relax") or 0)
        except Exception:
            r = 0.0
        if r <= 0:
            r = float(cfg.EVENT_RELAX)
        best = max(best, r)
    return best


__all__ = ["Regime", "Thresholds", "RegimeResult", "classify", "pick_window"]
