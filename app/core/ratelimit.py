"""限流 + 拟人间隔.

两条独立约束, 取 max 生效:
1. 全局令牌桶 (默认 18/min, 单 IP 20/min 留余量)
2. 截断正态间隔 N(mean, std) clamp [min, max] —— 禁止固定间隔、禁止整点对齐
"""
from __future__ import annotations

import asyncio
import math
import random
import time
from dataclasses import dataclass, field

from app.config import settings


class AsyncTokenBucket:
    """异步令牌桶, 支持突发上限 == 容量."""

    def __init__(self, rate_per_min: int, capacity: int | None = None):
        self.rate = max(1e-6, rate_per_min / 60.0)  # tokens/sec
        self.capacity = float(capacity if capacity is not None else max(1, rate_per_min))
        self._tokens = self.capacity
        self._updated = time.monotonic()
        self._lock = asyncio.Lock()

    def _refill(self) -> None:
        now = time.monotonic()
        elapsed = now - self._updated
        if elapsed > 0:
            self._tokens = min(self.capacity, self._tokens + elapsed * self.rate)
            self._updated = now

    async def acquire(self, tokens: float = 1.0) -> float:
        """返回实际等待秒数."""
        waited = 0.0
        while True:
            async with self._lock:
                self._refill()
                if self._tokens >= tokens:
                    self._tokens -= tokens
                    return waited
                deficit = tokens - self._tokens
                need = deficit / self.rate
            # 加 1~15% 抖动, 避免所有实例同时醒来
            sleep_for = need * (1.0 + random.uniform(0.01, 0.15))
            await asyncio.sleep(sleep_for)
            waited += sleep_for

    @property
    def tokens(self) -> float:
        self._refill()
        return self._tokens


def truncated_normal_ms(mean: int, std: int, lo: int, hi: int) -> float:
    """截断正态采样, 返回毫秒. 用 4 sigma 拒绝采样."""
    if hi <= lo:
        return float(lo)
    for _ in range(64):
        v = random.gauss(mean, std)
        if lo <= v <= hi:
            return v
    return float(min(max(mean, lo), hi))


@dataclass
class HumanPacer:
    """拟人间隔控制器.

    - base_delay(): 截断正态
    - align_free: 从不 sleep 到整秒/整分边界
    """

    mean_ms: int = field(default_factory=lambda: settings.RATE_JITTER_MEAN_MS)
    std_ms: int = field(default_factory=lambda: settings.RATE_JITTER_STD_MS)
    min_ms: int = field(default_factory=lambda: settings.RATE_JITTER_MIN_MS)
    max_ms: int = field(default_factory=lambda: settings.RATE_JITTER_MAX_MS)
    _last: float = 0.0

    def sample_delay_s(self) -> float:
        ms = truncated_normal_ms(self.mean_ms, self.std_ms, self.min_ms, self.max_ms)
        return ms / 1000.0

    async def wait(self) -> float:
        d = self.sample_delay_s()
        # 时间抖动: 不落在整百毫秒边界上
        d += random.uniform(0.0, 0.137)
        await asyncio.sleep(d)
        self._last = time.monotonic()
        return d

    def dwell_seconds(self, base: float, spread: float = 0.35) -> float:
        return max(0.5, base * (1.0 + random.uniform(-spread, spread)))


class PacedClient:
    """桶 + 间隔 的组合闸门, 所有 Steam 请求统一从这里过."""

    def __init__(
        self,
        rate_per_min: int | None = None,
        pacer: HumanPacer | None = None,
        burst: int | None = None,
    ):
        self.bucket = AsyncTokenBucket(
            rate_per_min or settings.GLOBAL_RATE_PER_MIN,
            capacity=burst or max(1, settings.GLOBAL_RATE_PER_MIN // 3),
        )
        self.pacer = pacer or HumanPacer()
        self.total_waits = 0
        self.total_wait_s = 0.0

    async def wait_turn(self) -> dict[str, float]:
        tb = await self.bucket.acquire(1.0)
        jit = await self.pacer.wait()
        self.total_waits += 1
        self.total_wait_s += tb + jit
        return {"bucket_wait_s": round(tb, 3), "jitter_s": round(jit, 3)}


def poisson_delay(mean_s: float, lo: float = 0.5, hi: float = None) -> float:  # type: ignore[assignment]
    """指数分布延迟, 用于行为链路拟人 (浏览/停留)."""
    if mean_s <= 0:
        return lo
    v = random.expovariate(1.0 / mean_s)
    v = max(lo, v)
    if hi is not None:
        v = min(v, hi)
    return v


def human_gap(min_s: int, max_s: int) -> float:
    """区间内非均匀采样 (偏中间), 用于成交后延迟."""
    if max_s <= min_s:
        return float(min_s)
    # 三角分布: 众数在 35% 位置, 更像人
    mode = min_s + (max_s - min_s) * 0.35
    return random.triangular(min_s, max_s, mode)


__all__ = [
    "AsyncTokenBucket", "HumanPacer", "PacedClient", "truncated_normal_ms",
    "poisson_delay", "human_gap", "math",
]
