"""Steam 市场端点封装 + 解析.

cover:
  GET /market/priceoverview/           概览价 / 成交量
  GET /market/listings/{appid}/{name}/render/   全量挂单
  GET /market/itemordershistogram      订单簿 (buy_order_graph / sell_order_graph) ← 必采
  GET /market/search/render/           榜单
  GET /market/listings/{appid}/{name}  页面 (抠 item_nameid)
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from decimal import Decimal
from html import unescape
from typing import Any
from urllib.parse import quote

from app.collect.client import COMMUNITY, FetchResult, NotFound, SteamClient, SteamError
from app.config import settings
from app.core.logging import get_logger
from app.core.money import to_dec

log = get_logger("collect.endpoints")

_NUM_RE = re.compile(r"[-+]?\d[\d\s.,']*")
_NAMEID_RE = re.compile(r"Market_LoadOrderSpread\(\s*(\d+)\s*\)")
_NAMEID_ALT_RE = re.compile(r"item_nameid['\"]?\s*[:=]\s*['\"]?(\d+)")


# ══════════════════════════════════════════════════════════
# 价格解析
# ══════════════════════════════════════════════════════════
def parse_price(raw: Any) -> Decimal | None:
    """把 Steam 的价格字符串解析成 Decimal 元.

    兼容: "¥ 123.45" / "$1,234.56" / "1.234,56€" / "CDN$ 3.45" / 12.34 / "--"
    """
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        v = to_dec(raw)
        return v if v > 0 else None
    if isinstance(raw, Decimal):
        return raw if raw > 0 else None
    s = str(raw).strip()
    if not s or s.lower() in ("--", "-", "n/a", "null", "none"):
        return None
    m = _NUM_RE.search(s)
    if not m:
        return None
    token = m.group(0).strip().replace(" ", "").replace("'", "")
    has_dot, has_comma = "." in token, "," in token
    if has_dot and has_comma:
        if token.rfind(".") > token.rfind(","):
            token = token.replace(",", "")
        else:
            token = token.replace(".", "").replace(",", ".")
    elif has_comma:
        head, _, tail = token.rpartition(",")
        token = (head.replace(",", "") + "." + tail) if len(tail) == 2 else token.replace(",", "")
    elif has_dot:
        head, _, tail = token.rpartition(".")
        if len(tail) == 3 and head:  # 千分位
            token = token.replace(".", "")
    try:
        v = to_dec(token)
    except Exception:
        return None
    return v if v > 0 else None


def parse_int(raw: Any) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, int):
        return raw
    s = str(raw)
    m = re.search(r"\d[\d,.\s]*", s)
    if not m:
        return None
    digits = re.sub(r"[^\d]", "", m.group(0))
    return int(digits) if digits else None


# ══════════════════════════════════════════════════════════
# URL 构造
# ══════════════════════════════════════════════════════════
def priceoverview_url(name: str, appid: int | None = None,
                      currency: int | None = None) -> str:
    appid = appid or settings.STEAM_APPID
    cur = currency or settings.STEAM_CURRENCY
    return (f"{COMMUNITY}/market/priceoverview/?appid={appid}&currency={cur}"
            f"&market_hash_name={quote(name, safe='')}")


def market_listings_url(name: str, start: int = 0, count: int = 100,
                        appid: int | None = None, currency: int | None = None,
                        country: str | None = None, norender: int = 1) -> str:
    appid = appid or settings.STEAM_APPID
    cur = currency or settings.STEAM_CURRENCY
    ctry = country or settings.STEAM_COUNTRY
    return (f"{COMMUNITY}/market/listings/{appid}/{quote(name, safe='')}/render/"
            f"?start={start}&count={count}&country={ctry}&currency={cur}"
            f"&norender={norender}")


def market_page_url(name: str, appid: int | None = None) -> str:
    appid = appid or settings.STEAM_APPID
    return f"{COMMUNITY}/market/listings/{appid}/{quote(name, safe='')}"


def orders_histogram_url(item_nameid: str | int, currency: int | None = None,
                         country: str | None = None) -> str:
    cur = currency or settings.STEAM_CURRENCY
    ctry = country or settings.STEAM_COUNTRY
    return (f"{COMMUNITY}/market/itemordershistogram?country={ctry}&language=schinese"
            f"&currency={cur}&item_nameid={item_nameid}&two_factor=0")


def search_render_url(start: int = 0, count: int = 100,
                      sort_column: str = "popular", appid: int | None = None,
                      norender: int = 1) -> str:
    appid = appid or settings.STEAM_APPID
    return (f"{COMMUNITY}/market/search/render/?start={start}&count={count}"
            f"&sort_column={sort_column}&appid={appid}&norender={norender}")


# ══════════════════════════════════════════════════════════
# 数据结构
# ══════════════════════════════════════════════════════════
@dataclass
class PriceOverview:
    item_key: str
    lowest_price: Decimal | None
    median_price: Decimal | None
    volume_24h: int | None
    raw: dict = field(default_factory=dict)


@dataclass
class OrderBook:
    item_key: str
    item_nameid: str | None
    buy_graph: list[tuple[Decimal, int]]      # (price, 单档数量) 价格降序
    sell_graph: list[tuple[Decimal, int]]     # (price, 单档数量) 价格升序
    lowest_sell: Decimal | None
    highest_buy: Decimal | None
    sell_orders: int | None
    buy_orders: int | None
    sell_qty_5: int
    buy_qty_5: int

    @property
    def spread(self) -> Decimal | None:
        if self.lowest_sell is None or self.highest_buy is None:
            return None
        return self.lowest_sell - self.highest_buy

    @property
    def imbalance(self) -> float | None:
        """买 5 档量 / (买 5 档 + 卖 5 档). >0.5 买盘占优."""
        denom = self.buy_qty_5 + self.sell_qty_5
        if denom <= 0:
            return None
        return self.buy_qty_5 / denom


@dataclass
class Listing:
    listingid: str | None
    price: Decimal | None
    fee: Decimal | None
    assetid: str | None


@dataclass
class SearchRow:
    hash_name: str
    sell_price: Decimal | None
    sell_listings: int | None
    sell_price_text: str | None


# ══════════════════════════════════════════════════════════
# 采集器
# ══════════════════════════════════════════════════════════
class MarketApi:
    def __init__(self, client: SteamClient):
        self.client = client

    # ───────────── 概览价 ─────────────
    async def price_overview(self, name: str, item_key: str | None = None,
                             raise_on_fail: bool = False) -> PriceOverview | None:
        url = priceoverview_url(name)
        try:
            res = await self.client.get(
                url, referer=f"{COMMUNITY}/market/", expect_json=True)
        except NotFound:
            return None
        except SteamError as e:
            if raise_on_fail:
                raise
            log.info("priceoverview failed", name=name, err=str(e)[:140])
            return None
        data = res.json_data or {}
        if not isinstance(data, dict) or not data.get("success"):
            return None
        return PriceOverview(
            item_key=item_key or name,
            lowest_price=parse_price(data.get("lowest_price")),
            median_price=parse_price(data.get("median_price")),
            volume_24h=parse_int(data.get("volume")),
            raw=data,
        )

    # ───────────── 订单簿 (核心) ─────────────
    async def order_book(self, item_nameid: str | int, item_key: str) -> OrderBook | None:
        url = orders_histogram_url(item_nameid)
        try:
            res = await self.client.get(
                url, referer=f"{COMMUNITY}/market/", expect_json=True)
        except NotFound:
            return None
        except SteamError as e:
            log.info("histogram failed", item_key=item_key, err=str(e)[:140])
            return None
        data = res.json_data or {}
        if not isinstance(data, dict) or not data.get("success"):
            return None
        return self._parse_book(item_key, str(item_nameid), data)

    @staticmethod
    def _graph(raw: Any) -> list[tuple[Decimal, int, int]]:
        """返回 (price, 单档量, 累计量); Steam graph 第二列是累计量."""
        out: list[tuple[Decimal, int, int]] = []
        prev_cum = 0
        if not isinstance(raw, list):
            return out
        for row in raw:
            if not isinstance(row, (list, tuple)) or len(row) < 2:
                continue
            p = parse_price(row[0])
            cum = parse_int(row[1])
            if p is None or cum is None:
                continue
            qty = max(0, cum - prev_cum)
            prev_cum = max(prev_cum, cum)
            out.append((p, qty, cum))
        return out

    @classmethod
    def _parse_book(cls, item_key: str, nameid: str, data: dict) -> OrderBook:
        buy_raw = cls._graph(data.get("buy_order_graph"))
        sell_raw = cls._graph(data.get("sell_order_graph"))
        # buy_graph 从高价到低价; sell_graph 从低价到高价 (Steam 原样)
        buy = [(p, q) for p, q, _ in buy_raw]
        sell = [(p, q) for p, q, _ in sell_raw]
        buy_sorted = sorted(buy, key=lambda x: -x[0])
        sell_sorted = sorted(sell, key=lambda x: x[0])
        sell_qty_5 = sum(q for _, q in sell_sorted[:5])
        buy_qty_5 = sum(q for _, q in buy_sorted[:5])
        return OrderBook(
            item_key=item_key,
            item_nameid=nameid,
            buy_graph=buy_sorted,
            sell_graph=sell_sorted,
            lowest_sell=sell_sorted[0][0] if sell_sorted else None,
            highest_buy=buy_sorted[0][0] if buy_sorted else None,
            sell_orders=parse_int(data.get("sell_order_count")) or len(sell_sorted) or None,
            buy_orders=parse_int(data.get("buy_order_count")) or len(buy_sorted) or None,
            sell_qty_5=sell_qty_5,
            buy_qty_5=buy_qty_5,
        )

    # ───────────── 全量挂单 ─────────────
    async def listings(self, name: str, start: int = 0, count: int = 100) -> list[Listing]:
        url = market_listings_url(name, start=start, count=count)
        try:
            res = await self.client.get(
                url, referer=f"{COMMUNITY}/market/", expect_json=True)
        except (NotFound, SteamError):
            return []
        data = res.json_data
        if isinstance(data, dict):
            rows = data.get("listinginfo") or data.get("results") or {}
            if isinstance(rows, dict):
                return [Listing(listingid=k, price=parse_price(v.get("converted_price")
                                                               or v.get("price")),
                                fee=parse_price(v.get("converted_fee") or v.get("fee")),
                                assetid=(v.get("asset") or {}).get("id"))
                        for k, v in rows.items()]
            if isinstance(rows, list):
                return [Listing(listingid=str(r.get("listingid")), price=parse_price(r.get("sell_price")),
                                fee=None, assetid=None) for r in rows if isinstance(r, dict)]
            return []
        # 回落: HTML 解析
        return _parse_listings_html(res.text)

    # ───────────── nameid ─────────────
    async def item_nameid(self, name: str) -> str | None:
        url = market_page_url(name)
        try:
            res = await self.client.get(url, referer=f"{COMMUNITY}/market/")
        except SteamError as e:
            log.info("nameid page failed", name=name, err=str(e)[:120])
            return None
        for rx in (_NAMEID_RE, _NAMEID_ALT_RE):
            m = rx.search(res.text or "")
            if m:
                return m.group(1)
        return None

    # ───────────── 榜单 ─────────────
    async def search(self, start: int = 0, count: int = 100,
                     sort_column: str = "popular") -> list[SearchRow]:
        url = search_render_url(start=start, count=count, sort_column=sort_column)
        try:
            res = await self.client.get(
                url, referer=f"{COMMUNITY}/market/search/?appid={settings.STEAM_APPID}",
                expect_json=True)
        except SteamError:
            return []
        data = res.json_data or {}
        rows = data.get("results") if isinstance(data, dict) else None
        out: list[SearchRow] = []
        for r in rows or []:
            if not isinstance(r, dict):
                continue
            hn = r.get("hash_name") or r.get("name")
            if not hn:
                continue
            out.append(SearchRow(
                hash_name=unescape(hn),
                sell_price=parse_price(r.get("sell_price")),
                sell_listings=parse_int(r.get("sell_listings")),
                sell_price_text=r.get("sell_price_text"),
            ))
        return out

    async def bulk_price_overview(self, names: list[str], concurrency: int | None = None
                                  ) -> list[PriceOverview]:
        """串行 + 限流; 单 IP 20/min, 这里绝不并发轰炸."""
        out: list[PriceOverview] = []
        conc = concurrency or settings.COLLECT_CONCURRENCY
        if conc <= 1:
            for n in names:
                po = await self.price_overview(n)
                if po:
                    out.append(po)
            return out
        import asyncio

        sem = asyncio.Semaphore(conc)

        async def one(n: str):
            async with sem:
                return await self.price_overview(n)

        for po in await asyncio.gather(*(one(n) for n in names), return_exceptions=True):
            if isinstance(po, PriceOverview):
                out.append(po)
        return out


def _parse_listings_html(html: str) -> list[Listing]:
    """HTML 渲染兜底解析 (norender 不可用时)."""
    out: list[Listing] = []
    if not html:
        return out
    for m in re.finditer(
        r'data-listingid="(\d+)"[\s\S]{0,4000}?market_listing_price_with_fee">\s*([^<]+)<',
        html, re.S,
    ):
        out.append(Listing(listingid=m.group(1), price=parse_price(m.group(2)),
                           fee=None, assetid=None))
    return out


def book_to_raw(book: OrderBook) -> str:
    """把订单簿压成 tick.raw 摘要, 便于后续复盘."""
    return json.dumps({
        "nameid": book.item_nameid,
        "sell_top5": [[str(p), q] for p, q in book.sell_graph[:5]],
        "buy_top5": [[str(p), q] for p, q in book.buy_graph[:5]],
        "imbalance": book.imbalance,
        "spread": str(book.spread) if book.spread is not None else None,
    }, ensure_ascii=False)


__all__ = [
    "MarketApi", "PriceOverview", "OrderBook", "Listing", "SearchRow", "parse_price",
    "parse_int", "priceoverview_url", "market_listings_url", "orders_histogram_url",
    "search_render_url", "market_page_url", "book_to_raw",
]
