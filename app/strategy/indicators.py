"""指标层: pct_rank / z_score / order_book_imbalance / liquidity / volatility.

全部基于 numpy, 输入是 TickRepo.series() 返回的 dict 列表.
时间轴按固定 freq 重采样后再算收益, 避免不同采样间隔污染波动率.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Iterable, Sequence

import numpy as np

from app.core.money import to_dec

HOUR = 3600
DAY = 86400


@dataclass
class Series:
    """单 (item_key, source) 的时间序列 (升序)."""
    item_key: str
    source: str
    ts: np.ndarray            # int64 epoch
    price: np.ndarray         # float64 元
    volume: np.ndarray        # float64
    sell_qty_5: np.ndarray
    buy_qty_5: np.ndarray
    sell_orders: np.ndarray
    buy_orders: np.ndarray

    def __len__(self) -> int:
        return int(self.price.size)

    @property
    def last(self) -> float:
        return float(self.price[-1]) if self.price.size else float("nan")

    def slice_until(self, end_idx: int, hours: int) -> slice:
        """返回 [end_idx - hours 内, end_idx] 的切片 (含 end)."""
        if end_idx < 0 or self.price.size == 0:
            return slice(0, 0)
        end_ts = self.ts[end_idx]
        start_ts = end_ts - hours * HOUR
        lo = int(np.searchsorted(self.ts, start_ts, side="left"))
        return slice(lo, end_idx + 1)


def build_series(item_key: str, source: str, rows: Sequence[dict]) -> Series:
    """rows: TickRepo.series() 输出; 价格缺失的行被丢弃."""
    ts_l: list[int] = []
    p_l: list[float] = []
    v_l: list[float] = []
    sq_l: list[float] = []
    bq_l: list[float] = []
    so_l: list[float] = []
    bo_l: list[float] = []
    for r in rows:
        p = r.get("lowest_price")
        if p is None:
            p = r.get("median_price")
        if p is None:
            continue
        try:
            pf = float(p)
        except Exception:
            continue
        if not math.isfinite(pf) or pf <= 0:
            continue
        ts_l.append(int(r["ts"]))
        p_l.append(pf)
        v_l.append(float(r.get("volume_24h") or 0))
        sq_l.append(float(r.get("sell_qty_5") or 0))
        bq_l.append(float(r.get("buy_qty_5") or 0))
        so_l.append(float(r.get("sell_orders") or 0))
        bo_l.append(float(r.get("buy_orders") or 0))

    if not ts_l:
        empty = np.array([], dtype=float)
        return Series(item_key, source, np.array([], dtype=np.int64), empty, empty, empty,
                      empty, empty, empty)

    order = np.argsort(np.asarray(ts_l, dtype=np.int64), kind="stable")
    ts_a = np.asarray(ts_l, dtype=np.int64)[order]
    # 去重同 ts (保留最后一条)
    keep = np.ones(ts_a.size, dtype=bool)
    keep[:-1] = ts_a[:-1] != ts_a[1:]
    def _arr(x):
        return np.asarray(x, dtype=float)[order][keep]

    return Series(
        item_key=item_key, source=source,
        ts=ts_a[keep],
        price=_arr(p_l), volume=_arr(v_l),
        sell_qty_5=_arr(sq_l), buy_qty_5=_arr(bq_l),
        sell_orders=_arr(so_l), buy_orders=_arr(bo_l),
    )


# ══════════════════════════════════════════════════════════
# 基础指标
# ══════════════════════════════════════════════════════════
def pct_rank(s: Series, idx: int, hours: int) -> float | None:
    """当前价在过去 hours 内的分位 (0~1). 样本太少返回 None."""
    sl = s.slice_until(idx, hours)
    w = s.price[sl]
    if w.size < 8:
        return None
    cur = s.price[idx]
    less = float(np.count_nonzero(w < cur))
    eq = float(np.count_nonzero(w == cur))
    return (less + 0.5 * eq) / w.size


def z_score(s: Series, idx: int, hours: int) -> float | None:
    sl = s.slice_until(idx, hours)
    w = s.price[sl]
    if w.size < 8:
        return None
    mu = float(w.mean())
    sd = float(w.std(ddof=1)) if w.size > 2 else 0.0
    if sd <= 1e-9:
        return 0.0
    return (float(s.price[idx]) - mu) / sd


def moving_average(s: Series, idx: int, hours: int) -> float | None:
    sl = s.slice_until(idx, hours)
    w = s.price[sl]
    if w.size < 2:
        return None
    return float(w.mean())


def order_book_imbalance(s: Series, idx: int) -> float | None:
    """买 5 档量 / (买 5 档 + 卖 5 档)."""
    b = float(s.buy_qty_5[idx])
    a = float(s.sell_qty_5[idx])
    if a + b <= 0:
        # 回落到订单数
        b, a = float(s.buy_orders[idx]), float(s.sell_orders[idx])
        if a + b <= 0:
            return None
    return b / (a + b)


def liquidity_24h(s: Series, idx: int) -> float:
    """24h 成交额 (元). Steam 的 volume 是 24h 滚动成交量, 直接 × 价."""
    if idx < 0 or s.price.size == 0:
        return 0.0
    v = float(s.volume[idx])
    p = float(s.price[idx])
    qty = v if v > 0 else _turnover_from_ticks(s, idx, 24)
    return qty * p


def _turnover_from_ticks(s: Series, idx: int, hours: int) -> float:
    """没有滚动成交量时, 用窗口内平均 volume 估算."""
    sl = s.slice_until(idx, hours)
    v = s.volume[sl]
    return float(v.mean()) if v.size else 0.0


def resample(s: Series, freq_min: int = 60) -> tuple[np.ndarray, np.ndarray]:
    """按固定频率取每桶末价, 返回 (bucket_ts, price)."""
    if s.ts.size == 0:
        return np.array([], dtype=np.int64), np.array([], dtype=float)
    step = freq_min * 60
    bucket = s.ts // step
    uniq, last_idx = np.unique(bucket, return_index=False), None
    # 每个桶的最后一个索引
    _, idx_last = np.unique(bucket[::-1], return_index=True)
    sel = s.ts.size - 1 - idx_last
    return s.ts[sel], s.price[sel]


def log_returns(prices: np.ndarray) -> np.ndarray:
    if prices.size < 2:
        return np.array([], dtype=float)
    p = prices[prices > 0]
    if p.size < 2:
        return np.array([], dtype=float)
    return np.diff(np.log(p))


def volatility(s: Series, idx: int, hours: int = 24 * 30, freq_min: int = 60) -> float:
    """日化对数收益标准差."""
    sl = s.slice_until(idx, hours)
    sub = Series(s.item_key, s.source, s.ts[sl], s.price[sl], s.volume[sl],
                 s.sell_qty_5[sl], s.buy_qty_5[sl], s.sell_orders[sl], s.buy_orders[sl])
    _, px = resample(sub, freq_min)
    r = log_returns(px)
    if r.size < 5:
        return float("nan")
    per_day = 24 * 60 / freq_min
    return float(np.std(r, ddof=1) * math.sqrt(per_day))


def max_drawdown(prices: np.ndarray) -> float:
    if prices.size < 2:
        return 0.0
    peak = np.maximum.accumulate(prices)
    dd = (prices - peak) / peak
    return float(abs(dd.min()))


@dataclass
class Metrics:
    """单个时点的完整指标快照."""
    item_key: str
    source: str
    ts: int
    price: float
    pct_rank: dict[str, float | None] = field(default_factory=dict)
    z_score: dict[str, float | None] = field(default_factory=dict)
    ma: dict[str, float | None] = field(default_factory=dict)
    imbalance: float | None = None
    liquidity: float = 0.0
    volatility: float = float("nan")
    volume: float = 0.0
    sell_qty_5: float = 0.0
    buy_qty_5: float = 0.0

    def as_dict(self) -> dict:
        return {
            "item_key": self.item_key, "source": self.source, "ts": self.ts,
            "price": self.price, "pct_rank": self.pct_rank, "z_score": self.z_score,
            "ma": self.ma, "imbalance": self.imbalance, "liquidity": self.liquidity,
            "volatility": self.volatility, "volume": self.volume,
            "sell_qty_5": self.sell_qty_5, "buy_qty_5": self.buy_qty_5,
        }


def compute_metrics(s: Series, idx: int, windows: Iterable[str],
                    window_hours: dict[str, int]) -> Metrics:
    out = Metrics(item_key=s.item_key, source=s.source, ts=int(s.ts[idx]),
                  price=float(s.price[idx]))
    for w in windows:
        h = window_hours.get(w, 24)
        out.pct_rank[w] = pct_rank(s, idx, h)
        out.z_score[w] = z_score(s, idx, h)
        out.ma[w] = moving_average(s, idx, h)
    out.imbalance = order_book_imbalance(s, idx)
    out.liquidity = liquidity_24h(s, idx)
    out.volatility = volatility(s, idx)
    out.volume = float(s.volume[idx])
    out.sell_qty_5 = float(s.sell_qty_5[idx])
    out.buy_qty_5 = float(s.buy_qty_5[idx])
    return out


def summarize(s: Series) -> dict:
    """序列级摘要, 看板用."""
    if len(s) == 0:
        return {"item_key": s.item_key, "n": 0}
    px = s.price
    r = log_returns(px)
    return {
        "item_key": s.item_key, "source": s.source, "n": int(px.size),
        "first_ts": int(s.ts[0]), "last_ts": int(s.ts[-1]),
        "last": round(float(px[-1]), 4),
        "min": round(float(px.min()), 4), "max": round(float(px.max()), 4),
        "mean": round(float(px.mean()), 4),
        "vol_daily": round(volatility(s, len(s) - 1), 6) if len(s) > 10 else None,
        "mdd": round(max_drawdown(px), 6),
        "avg_turnover": round(float(np.mean(s.volume * px)), 2) if px.size else 0.0,
    }


__all__ = [
    "Series", "build_series", "pct_rank", "z_score", "moving_average",
    "order_book_imbalance", "liquidity_24h", "volatility", "resample", "log_returns",
    "max_drawdown", "Metrics", "compute_metrics", "summarize", "HOUR", "DAY",
]
