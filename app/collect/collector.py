"""采集编排: 真实 Steam 采集 + 可复现合成数据源.

设计要点:
- 每轮对每个 target 拉 priceoverview + order_book(histogram), 落 price_tick
- collect_checkpoint 记录 last_ts / rows_done, 断点续采不重复不丢
- mock 源用确定性种子生成带 regime 切换 + 日内周期的价格序列,
  用于离线跑通 P1→P2→P3 全链路与回测形状验证
"""
from __future__ import annotations

import asyncio
import json
import math
import random
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Iterable, Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from app.collect.client import AuthExpired, Forbidden, RateLimited, SteamClient, SteamError
from app.collect.endpoints import MarketApi, OrderBook, book_to_raw
from app.config import settings
from app.core.logging import get_logger
from app.core.money import to_dec
from app.core.timeutil import epoch, now, utcnow
from app.db.repo import CheckpointRepo, ItemRepo, RunRepo, TickRepo

log = get_logger("collect.collector")

# 按价格分档。选品受 MAX_SINGLE_ITEM_PCT（默认 15%）约束，
# 本金 5000 时单标的顶格 750 元，所以"便宜但流通好"的箱子/中端枪皮
# 才是真正能下单的池子。
TIER_BUDGET: list[tuple[str, str]] = [
    # ── 低价高流通（几十到一两百）──
    ("Kilowatt Case", "case"),
    ("Dreams & Nightmares Case", "case"),
    ("Fracture Case", "case"),
    ("Prisma 2 Case", "case"),
    ("Revolution Case", "case"),
    ("Recoil Case", "case"),
    ("Operation Broken Fang Case", "case"),
    # ── 中端枪皮（两三百到六七百）──
    ("AK-47 | Redline (Field-Tested)", "rifle"),
    ("AWP | Asiimov (Field-Tested)", "sniper"),
    ("USP-S | Kill Confirmed (Field-Tested)", "pistol"),
    ("Desert Eagle | Printstream (Field-Tested)", "pistol"),
    ("M4A1-S | Printstream (Field-Tested)", "rifle"),
    ("AK-47 | Vulcan (Field-Tested)", "rifle"),
    ("Glock-18 | Water Elemental (Field-Tested)", "pistol"),
]

TIER_MID: list[tuple[str, str]] = [
    ("AK-47 | Asiimov (Field-Tested)", "rifle"),
    ("M4A4 | Neo-Noir (Field-Tested)", "rifle"),
    ("AWP | Neo-Noir (Field-Tested)", "sniper"),
    ("P250 | See Ya Later (Factory New)", "pistol"),
    ("Sticker | Crown (Foil)", "sticker"),
]

TIER_HIGH: list[tuple[str, str]] = [
    ("★ Karambit | Doppler (Factory New)", "knife"),
    ("★ Butterfly Knife | Fade (Factory New)", "knife"),
    ("AWP | Dragon Lore (Factory New)", "sniper"),
    ("M4A4 | Howl (Minimal Wear)", "rifle"),
]

# 默认只采前两档（买得起的），高端档要显式指定才采
DEFAULT_TARGETS: list[tuple[str, str]] = TIER_BUDGET + TIER_MID
ALL_TARGETS: list[tuple[str, str]] = TIER_BUDGET + TIER_MID + TIER_HIGH


# ══════════════════════════════════════════════════════════
# 采集结果统一结构
# ══════════════════════════════════════════════════════════
@dataclass
class TickRow:
    item_key: str
    source: str
    ts: int
    lowest_price: Decimal | None = None
    median_price: Decimal | None = None
    volume_24h: int | None = None
    sell_orders: int | None = None
    buy_orders: int | None = None
    spread: Decimal | None = None
    fee_rate: Decimal | None = None
    sell_qty_5: int | None = None
    buy_qty_5: int | None = None
    raw: dict | None = None

    def as_dict(self) -> dict:
        return {
            "item_key": self.item_key, "source": self.source, "ts": self.ts,
            "lowest_price": self.lowest_price, "median_price": self.median_price,
            "volume_24h": self.volume_24h, "sell_orders": self.sell_orders,
            "buy_orders": self.buy_orders, "spread": self.spread,
            "fee_rate": self.fee_rate, "sell_qty_5": self.sell_qty_5,
            "buy_qty_5": self.buy_qty_5, "raw": self.raw,
        }


# ══════════════════════════════════════════════════════════
# 真实采集
# ══════════════════════════════════════════════════════════
class SteamCollector:
    """真实 Steam 采集. 需要可用 cookie 才能拿到完整 order book."""

    def __init__(self, client: SteamClient | None = None):
        self.client = client or SteamClient(account="collector")
        self.api = MarketApi(self.client)
        self.nameid_cache: dict[str, str] = {}

    async def aclose(self) -> None:
        await self.client.aclose()

    async def resolve_nameid(self, session: AsyncSession, item_key: str,
                             name: str) -> str | None:
        if item_key in self.nameid_cache:
            return self.nameid_cache[item_key]
        item = await ItemRepo.get(session, item_key)
        if item and item.get("nameid"):
            self.nameid_cache[item_key] = item["nameid"]
            return item["nameid"]
        nameid = await self.api.item_nameid(name)
        if nameid:
            self.nameid_cache[item_key] = nameid
            await ItemRepo.upsert(
                session, item_key=item_key, appid=settings.STEAM_APPID,
                market_hash_name=name, nameid=nameid,
            )
        return nameid

    async def collect_one(self, session: AsyncSession, item_key: str, name: str,
                          ts: int | None = None) -> TickRow | None:
        ts = ts or epoch()
        po = await self.api.price_overview(name, item_key=item_key)
        book: OrderBook | None = None
        nameid = await self.resolve_nameid(session, item_key, name)
        if nameid:
            book = await self.api.order_book(nameid, item_key)

        row = TickRow(item_key=item_key, source="steam_market", ts=ts)
        if po:
            row.lowest_price = po.lowest_price
            row.median_price = po.median_price
            row.volume_24h = po.volume_24h
        if book:
            row.lowest_price = row.lowest_price or book.lowest_sell
            row.sell_orders = book.sell_orders
            row.buy_orders = book.buy_orders
            row.sell_qty_5 = book.sell_qty_5
            row.buy_qty_5 = book.buy_qty_5
            row.spread = book.spread
            row.raw = {"book": json.loads(book_to_raw(book))}
        row.fee_rate = settings.steam_sell_fee_rate
        if row.lowest_price is None and row.median_price is None:
            return None
        return row

    async def collect_round(self, session: AsyncSession,
                            targets: Sequence[tuple[str, str]],
                            ts: int | None = None) -> tuple[int, int]:
        written = failed = 0
        for name, category in targets:
            item_key = ItemRepo.make_key(settings.STEAM_APPID, name)
            await ItemRepo.upsert(session, item_key=item_key, appid=settings.STEAM_APPID,
                                  market_hash_name=name, category=category)
            task_key = f"tick:steam_market:{item_key}"
            try:
                row = await self.collect_one(session, item_key, name, ts)
                if row:
                    await TickRepo.write_one(session, row.as_dict())
                    await CheckpointRepo.advance(session, task_key, row.ts, 1, "running")
                    written += 1
                else:
                    failed += 1
            except (RateLimited, Forbidden, AuthExpired) as e:
                # 熔断类错误 —— 整轮中止, 交给风控层处理
                await CheckpointRepo.put(session, task_key, status="blocked",
                                         error=f"{type(e).__name__}: {e}"[:500])
                await session.commit()
                raise
            except SteamError as e:
                failed += 1
                await CheckpointRepo.put(session, task_key, status="error",
                                         error=str(e)[:500])
                log.info("collect item failed", item_key=item_key, err=str(e)[:140])
        await session.commit()
        return written, failed

    async def run(self, session: AsyncSession, targets: Sequence[tuple[str, str]],
                  rounds: int = 1, interval_sec: float = 35.0) -> dict[str, int]:
        task_key = f"collect:steam_market:{settings.STEAM_APPID}"
        run_id = await RunRepo.start(session, task_key)
        await session.commit()
        total_w = total_f = 0
        status = "done"
        detail = None
        try:
            for i in range(rounds):
                ws, fs = await self.collect_round(session, targets)
                total_w += ws
                total_f += fs
                log.info("collect round", round=f"{i + 1}/{rounds}", written=ws, failed=fs)
                if i < rounds - 1:
                    await asyncio.sleep(interval_sec)
        except Exception as e:
            status = "aborted"
            detail = f"{type(e).__name__}: {e}"
            log.warning("collect aborted", err=detail[:200])
        finally:
            await RunRepo.finish(session, run_id, total_w, total_f, status, detail)
            await CheckpointRepo.put(session, task_key,
                                     rows_done=(await _done_count(session, task_key)),
                                     status=status if status == "done" else status,
                                     error=detail)
            await session.commit()
        return {"written": total_w, "failed": total_f, "status": status}


async def _done_count(session: AsyncSession, task_key: str) -> int:
    cp = await CheckpointRepo.get(session, task_key)
    return int(cp["rows_done"]) if cp else 0


# ══════════════════════════════════════════════════════════
# 合成数据源 (离线/回测)
# ══════════════════════════════════════════════════════════
@dataclass
class SyntheticProfile:
    """单个标的的价格过程参数."""
    base_price: float
    vol: float                 # 日对数收益 std
    mean_rev: float            # 均值回归速度
    half_spread_pct: float     # 买卖价差半径
    book_depth: int            # 每档基准挂单量
    liquidity: float           # 日均成交额占比
    event_shock: float = 0.0   # 事件冲击幅度


_PROFILES: dict[str, SyntheticProfile] = {
    "AK-47 | Redline (Field-Tested)": SyntheticProfile(92.0, 0.018, 0.004, 0.006, 420, 0.35),
    "AWP | Asiimov (Field-Tested)": SyntheticProfile(510.0, 0.022, 0.0035, 0.008, 180, 0.22),
    "★ Karambit | Doppler (Factory New)": SyntheticProfile(9800.0, 0.030, 0.0025, 0.010, 45, 0.08),
    "★ Butterfly Knife | Fade (Factory New)": SyntheticProfile(12600.0, 0.032, 0.0025, 0.011, 38, 0.07),
    "M4A4 | Howl (Minimal Wear)": SyntheticProfile(38000.0, 0.036, 0.002, 0.012, 12, 0.03),
    "Desert Eagle | Blaze (Factory New)": SyntheticProfile(1580.0, 0.026, 0.003, 0.009, 65, 0.12),
    "Glock-18 | Fade (Factory New)": SyntheticProfile(2450.0, 0.028, 0.003, 0.009, 52, 0.10),
    "Sticker | Katowice 2015 (Holo)": SyntheticProfile(8800.0, 0.055, 0.002, 0.020, 18, 0.05),
    "Sticker | Crown (Foil)": SyntheticProfile(4200.0, 0.048, 0.002, 0.016, 26, 0.06),
    "Sport Gloves | Pandora's Box (Field-Tested)": SyntheticProfile(8600.0, 0.034, 0.0025, 0.011, 34, 0.07),
    "★ Sport Gloves | Vice (Field-Tested)": SyntheticProfile(7400.0, 0.035, 0.0025, 0.011, 36, 0.07),
    "AWP | Dragon Lore (Factory New)": SyntheticProfile(72000.0, 0.040, 0.0015, 0.014, 8, 0.02),
    "USP-S | Kill Confirmed (Field-Tested)": SyntheticProfile(268.0, 0.020, 0.0035, 0.007, 140, 0.25),
    "AK-47 | Fire Serpent (Field-Tested)": SyntheticProfile(5400.0, 0.033, 0.0025, 0.010, 30, 0.07),
    "P250 | See Ya Later (Factory New)": SyntheticProfile(78.0, 0.024, 0.0035, 0.008, 260, 0.28),
}


def _profile_for(name: str, seed: int = 0) -> SyntheticProfile:
    if name in _PROFILES:
        return _PROFILES[name]
    rnd = random.Random(hash((name, seed)) & 0xFFFFFFFF)
    return SyntheticProfile(base_price=round(rnd.uniform(30, 3000), 2),
        vol=rnd.uniform(0.018, 0.045),
        mean_rev=rnd.uniform(0.02, 0.06),
        half_spread_pct=rnd.uniform(0.005, 0.012),
        book_depth=rnd.randint(20, 400),
        liquidity=rnd.uniform(0.05, 0.4),
    )


class SyntheticCollector:
    """确定性合成行情: regime 切换 + 日内周期 + 跳空, 用于回测与离线验证."""

    def __init__(self, seed: int = 42, step_min: int = 15):
        self.seed = seed
        self.step_min = step_min
        self._state: dict[str, float] = {}      # 当前 log 价格
        self._level: dict[str, float] = {}      # 慢变 level (regime)

    def _init_state(self, name: str, pid: int) -> SyntheticProfile:
        prof = _profile_for(name, self.seed)
        return prof

    def series(self, name: str, start: datetime, end: datetime,
               step_min: int | None = None) -> list[TickRow]:
        """生成 [start, end) 的 tick 序列 (每次生成都从基准价重新起算)."""
        step = step_min or self.step_min
        prof = self._init_state(name, 0)
        rnd = random.Random(hash((name, self.seed, "series")) & 0xFFFFFFFF)
        item_key = ItemRepo.make_key(settings.STEAM_APPID, name)
        out: list[TickRow] = []
        t = start
        logp = math.log(prof.base_price)
        level = logp
        # 每天一个 regime 与一个事件冲击
        last_day = None
        day_drift = 0.0
        shock = 0.0
        # 趋势段: 有 18% 概率进入 3~12 天的单边趋势 (让"抄底抄在半山腰"真实发生)
        trend_left = 0
        trend_drift = 0.0
        while t < end:
            d = t.date()
            if d != last_day:
                last_day = d
                if trend_left > 0:
                    trend_left -= 1
                    day_drift = trend_drift
                else:
                    day_drift = rnd.gauss(0, prof.vol * 0.45)
                    if rnd.random() < 0.18:
                        trend_left = rnd.randint(3, 12)
                        trend_drift = rnd.choice([-1, 1]) * prof.vol * rnd.uniform(0.5, 1.4)
                        day_drift = trend_drift
                shock = 0.0
                if rnd.random() < 0.10:   # 事件冲击: 版本更新/赛事
                    shock = rnd.choice([-1, 1]) * rnd.uniform(0.02, prof.vol * 3.2)
            # OU 均值回归 + 日内周期 (晚间活跃)
            # 注意: mean_rev 按"天"定义, 每步系数必须按步长折现 —— 否则 30min
            # 步长会把回归速度凭空放大 48 倍, 回测胜率虚高到不可信.
            hour_f = t.hour + t.minute / 60.0
            seasonal = 0.0035 * math.sin((hour_f - 6.0) / 24.0 * 2 * math.pi)
            step_frac = step / (24 * 60)
            step_rev = 1.0 - (1.0 - prof.mean_rev) ** step_frac
            drift = step_rev * (level - logp) + day_drift * step_frac
            noise = rnd.gauss(0, prof.vol * math.sqrt(step_frac))
            logp = logp + drift + noise + seasonal * 0.01 + shock
            shock *= 0.85
            level += rnd.gauss(0, prof.vol * 0.05) * math.sqrt(step_frac)
            price = math.exp(logp)
            half = price * prof.half_spread_pct * (1 + rnd.uniform(-0.3, 0.3))
            lowest = round(price + half, 2)
            median = round(price, 2)
            # 量: 与偏离均值的程度反向相关 (跌时成交放大)
            dev = (logp - level) / max(1e-6, prof.vol)
            vol_mult = 1.0 + 0.8 * max(0.0, -dev) + 0.3 * abs(dev)
            volume = int(max(1, prof.liquidity * 500 * vol_mult * rnd.uniform(0.7, 1.4)))
            # 订单簿: 价格低于 level 时买盘厚 (imbalance 高)
            imb_bias = -dev * 0.22
            sell_depth = max(1, int(prof.book_depth * rnd.uniform(0.7, 1.35)))
            buy_depth = max(1, int(prof.book_depth * (1 + imb_bias) * rnd.uniform(0.7, 1.35)))
            sell_qty_5 = sell_depth * rnd.randint(2, 6)
            buy_qty_5 = buy_depth * rnd.randint(2, 6)
            out.append(TickRow(
                item_key=item_key, source="steam_market", ts=epoch(t),
                lowest_price=to_dec(lowest), median_price=to_dec(median),
                volume_24h=volume,
                sell_orders=sell_depth, buy_orders=buy_depth,
                spread=to_dec(round(2 * half, 4)),
                fee_rate=settings.steam_sell_fee_rate,
                sell_qty_5=sell_qty_5, buy_qty_5=buy_qty_5,
                raw={"synthetic": True, "level": round(math.exp(level), 2)},
            ))
            t = t + timedelta(minutes=step)
        self._state[name] = logp
        self._level[name] = level
        return out

    async def run(self, session: AsyncSession, targets: Sequence[tuple[str, str]],
                  days: int = 2, step_min: int = 15, batch: int = 400) -> dict[str, int]:
        """把合成序列落库, 走与真实采集完全相同的写入路径."""
        task_key = f"collect:sync:{settings.STEAM_APPID}"
        run_id = await RunRepo.start(session, task_key)
        await session.commit()
        end = utcnow()
        start = end - timedelta(days=days)
        total = 0
        try:
            for name, category in targets:
                item_key = ItemRepo.make_key(settings.STEAM_APPID, name)
                await ItemRepo.upsert(session, item_key=item_key,
                                      appid=settings.STEAM_APPID,
                                      market_hash_name=name, category=category)
                nameid = str(abs(hash(name)) % 10_000_000)
                await ItemRepo.upsert(session, item_key=item_key,
                                      appid=settings.STEAM_APPID,
                                      market_hash_name=name, category=category,
                                      nameid=nameid)
                rows = self.series(name, start, end, step_min=step_min)
                for i in range(0, len(rows), batch):
                    chunk = [r.as_dict() for r in rows[i:i + batch]]
                    await TickRepo.write_many(session, chunk)
                    total += len(chunk)
                    await session.commit()
                await CheckpointRepo.advance(
                    session, f"tick:steam_market:{item_key}",
                    rows[-1].ts if rows else epoch(), len(rows), "running",
                )
                await session.commit()
                log.info("synthetic series stored", item=name, rows=len(rows))
        finally:
            await RunRepo.finish(session, run_id, total, 0, "done",
                                 f"synthetic {days}d step={step_min}m")
            await session.commit()
        return {"written": total, "failed": 0, "status": "done"}


__all__ = [
    "TickRow", "SteamCollector", "SyntheticCollector", "SyntheticProfile",
    "DEFAULT_TARGETS", "_profile_for",
]
