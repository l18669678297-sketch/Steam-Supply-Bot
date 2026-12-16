"""Steam 侧 HTTP 客户端.

hard rules:
- httpx.AsyncClient(http2=True), timeout=15, 3 次指数退避
- 全局限流闸门 (令牌桶 18/min + 截断正态 jitter)
- 429 / 403 / 登录失效 → 抛专用异常, 由风控层熔断, 不在本层重试
- 一号一会话: 每个 SteamClient 独立 cookies + 独立 proxy + 固定 UA
"""
from __future__ import annotations

import asyncio
import json
import random
import time
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

import httpx

from app.config import settings
from app.core.logging import get_logger
from app.core.ratelimit import HumanPacer, PacedClient
from app.core.timeutil import now

log = get_logger("collect.client")

COMMUNITY = "https://steamcommunity.com"
STORE = "https://store.steampowered.com"
LOGIN = "https://login.steampowered.com"
API = "https://api.steampowered.com"

# 固定 UA 池 —— 一旦分配到账号就不再变
UA_POOL = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/130.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/129.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36",
]


class SteamError(Exception):
    """基础异常."""


class RateLimited(SteamError):
    """429 —— 触发账号熔断, 不原地重试."""

    def __init__(self, msg: str = "429 Too Many Requests", retry_after: int = 0):
        super().__init__(msg)
        self.retry_after = retry_after


class Forbidden(SteamError):
    """403 —— 高危, 触发账号冻结."""


class AuthExpired(SteamError):
    """登录态失效 / g_rgWalletInfo 缺失."""


class NotFound(SteamError):
    """404 / 标的不存在."""


class CaptchaRequired(SteamError):
    """需要验证码 —— 立即熔断."""


class BannedHint(SteamError):
    """页面出现封禁文案."""


@dataclass
class FetchResult:
    url: str
    status: int
    text: str
    json_data: Any = None
    elapsed_ms: int = 0
    attempts: int = 1

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300


BAN_PATTERNS = (
    "you have been banned",
    "account has been locked",
    "your account has been disabled",
    "该帐户已被",
    "已被禁止",
    "操作过于频繁",
    "too many requests",
)


def looks_banned(text: str) -> bool:
    low = (text or "").lower()
    return any(p in low for p in BAN_PATTERNS)


@dataclass
class SteamClient:
    """一个账号 = 一个 SteamClient 实例 = 一个 cookie jar + 一个固定代理."""

    account: str = "default"
    user_agent: str = field(default_factory=lambda: random.choice(UA_POOL))
    accept_language: str = "zh-CN,zh;q=0.9,en;q=0.8"
    timezone: str = "Asia/Shanghai"
    proxy_url: str | None = None
    cookies: dict[str, str] = field(default_factory=dict)
    pace: PacedClient | None = None
    _client: httpx.AsyncClient | None = None
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    stats: dict[str, int] = field(default_factory=lambda: {
        "requests": 0, "retries": 0, "errors": 0, "429": 0, "403": 0,
    })

    # ───────────────────── 生命周期 ─────────────────────
    def _build_headers(self, referer: str | None = None) -> dict[str, str]:
        h = {
            "User-Agent": self.user_agent,
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "Accept-Language": self.accept_language,
            "Accept-Encoding": "gzip, deflate, br",
            "X-Requested-With": "XMLHttpRequest",
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": "same-origin",
            "DNT": "1",
            "Connection": "keep-alive",
        }
        if referer:
            h["Referer"] = referer
        return h

    async def client(self) -> httpx.AsyncClient:
        async with self._lock:
            if self._client is None:
                limits = httpx.Limits(max_connections=8, max_keepalive_connections=4,
                                      keepalive_expiry=120.0)
                kwargs: dict[str, Any] = {
                    "timeout": httpx.Timeout(settings.HTTP_TIMEOUT, connect=10.0),
                    "limits": limits,
                    "follow_redirects": True,
                    "http2": settings.HTTP2,
                    "headers": self._build_headers(),
                }
                proxy = self.proxy_url or settings.EGRESS_PROXY or None
                if proxy:
                    kwargs["proxy"] = proxy
                self._client = httpx.AsyncClient(**kwargs)
                for k, v in self.cookies.items():
                    self._client.cookies.set(k, v, domain=".steamcommunity.com")
            return self._client

    async def aclose(self) -> None:
        async with self._lock:
            if self._client is not None:
                await self._client.aclose()
                self._client = None

    @property
    def pace_gate(self) -> PacedClient:
        if self.pace is None:
            self.pace = PacedClient(pacer=HumanPacer())
        return self.pace

    def set_cookies(self, cookies: Mapping[str, str]) -> None:
        self.cookies.update({k: v for k, v in cookies.items() if v})
        if self._client is not None:
            for k, v in cookies.items():
                if v:
                    self._client.cookies.set(k, v, domain=".steamcommunity.com")

    # ───────────────────── 核心请求 ─────────────────────
    async def request(
        self,
        method: str,
        url: str,
        *,
        params: Mapping[str, Any] | None = None,
        data: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        referer: str | None = None,
        expect_json: bool = False,
        retries: int | None = None,
        allow_404: bool = False,
        pace: bool = True,
    ) -> FetchResult:
        attempts_max = (retries if retries is not None else settings.HTTP_RETRIES) + 1
        last_exc: Exception | None = None
        start = time.monotonic()

        for attempt in range(1, attempts_max + 1):
            if pace:
                await self.pace_gate.wait_turn()
            cli = await self.client()
            hdrs = self._build_headers(referer)
            if headers:
                hdrs.update(headers)
            try:
                resp = await cli.request(method, url, params=params, data=data, headers=hdrs)
                self.stats["requests"] += 1
            except (httpx.TimeoutException, httpx.TransportError) as e:
                self.stats["errors"] += 1
                last_exc = e
                if attempt >= attempts_max:
                    raise SteamError(f"transport error: {type(e).__name__}: {e}") from e
                backoff = min(30.0, 1.5 ** attempt) * (1 + random.uniform(0, 0.3))
                log.warning("http retry", attempt=attempt, url=url.split("?")[0],
                            err=type(e).__name__, backoff=round(backoff, 2))
                self.stats["retries"] += 1
                await asyncio.sleep(backoff)
                continue

            code = resp.status_code
            text = resp.text

            if code == 429:
                self.stats["429"] += 1
                ra = int(resp.headers.get("Retry-After", "0") or 0)
                raise RateLimited(f"429 on {url.split('?')[0]}", retry_after=ra)
            if code == 403:
                self.stats["403"] += 1
                raise Forbidden(f"403 on {url.split('?')[0]}")
            if code == 404:
                if allow_404:
                    return FetchResult(url, code, text, None, _ms(start), attempt)
                raise NotFound(f"404 on {url.split('?')[0]}")
            if looks_banned(text):
                raise BannedHint(f"ban pattern on {url.split('?')[0]}")
            if "g_recaptcha" in text or "captcha" in text.lower() and code >= 400:
                raise CaptchaRequired(f"captcha on {url.split('?')[0]}")

            if code >= 500:
                last_exc = SteamError(f"http {code}")
                if attempt >= attempts_max:
                    raise SteamError(f"http {code} on {url.split('?')[0]}")
                backoff = min(30.0, 2.0 ** attempt) * (1 + random.uniform(0, 0.3))
                log.warning("server retry", attempt=attempt, code=code,
                            backoff=round(backoff, 2))
                self.stats["retries"] += 1
                await asyncio.sleep(backoff)
                continue

            payload = None
            if expect_json:
                try:
                    payload = json.loads(text)
                except Exception:
                    payload = _maybe_jsonp(text)

            return FetchResult(url, code, text, payload, _ms(start), attempt)

        raise SteamError(f"exhausted retries: {last_exc}")

    async def get(self, url: str, **kw) -> FetchResult:
        return await self.request("GET", url, **kw)

    async def post(self, url: str, **kw) -> FetchResult:
        return await self.request("POST", url, **kw)

    # ───────────────────── 会话校验 ─────────────────────
    async def validate_session(self) -> dict[str, Any]:
        """GET /market/ 必须含 g_rgWalletInfo, 否则登录态不可用."""
        res = await self.get(f"{COMMUNITY}/market/", referer=f"{COMMUNITY}/market/")
        text = res.text
        out: dict[str, Any] = {
            "ok": False, "account": self.account, "status": res.status,
            "has_wallet_info": "g_rgWalletInfo" in text,
            "logged_in": "g_steamID" in text or "g_rgWalletInfo" in text,
            "currency": None, "wallet_balance": None, "wallet_currency": None,
        }
        if not out["has_wallet_info"]:
            raise AuthExpired("g_rgWalletInfo missing — cookie 失效或未登录")
        wallet = _extract_var(text, "g_rgWalletInfo")
        if wallet:
            out["wallet_balance"] = float(wallet.get("wallet_balance", 0) or 0) / 100.0
            out["wallet_currency"] = wallet.get("wallet_currency")
            out["currency"] = wallet.get("wallet_currency")
        out["ok"] = True
        return out

    async def wallet_info(self) -> dict[str, Any]:
        """每次下单前重新校准余额."""
        res = await self.get(f"{COMMUNITY}/market/", referer=f"{COMMUNITY}/market/")
        wallet = _extract_var(res.text, "g_rgWalletInfo")
        if not wallet:
            raise AuthExpired("g_rgWalletInfo missing at pre-trade check")
        bal_cents = int(wallet.get("wallet_balance", 0) or 0)
        return {
            "balance": bal_cents / 100.0,
            "balance_cents": bal_cents,
            "currency": wallet.get("wallet_currency"),
            "fee_rate": settings.steam_sell_fee_rate,
        }


def _ms(start: float) -> int:
    return int((time.monotonic() - start) * 1000)


def _maybe_jsonp(text: str) -> Any:
    s = (text or "").strip()
    if not s:
        return None
    for wrapper in (")]}'", "while(1);"):
        if s.startswith(wrapper):
            s = s[len(wrapper):].strip()
    if s.startswith("(") and s.endswith(")"):
        s = s[1:-1]
    try:
        return json.loads(s)
    except Exception:
        return None


def _extract_var(html: str, varname: str) -> dict | None:
    """从页面里抠 g_rgWalletInfo = {...}; 这类变量."""
    import re

    if not html:
        return None
    # 优先找 var X = {...};
    for pat in (
        rf"{varname}\s*=\s*(\{{.*?\}})\s*;",
        rf"{varname}\s*=\s*(\{{.*?\}})",
        rf"\"{varname}\"\s*:\s*(\{{.*?\}})",
    ):
        m = re.search(pat, html, re.S)
        if not m:
            continue
        raw = m.group(1)
        try:
            return json.loads(raw)
        except Exception:
            try:
                # Steam 有时用单引号
                return json.loads(raw.replace("'", '"'))
            except Exception:
                continue
    return None


async def warmup_browse(
    client: SteamClient,
    item_names: Iterable[str],
    pages: int | None = None,
    dwell_sec: float | None = None,
) -> int:
    """下单前拟人预热: 随机浏览物品页并停留.

    返回实际浏览页数. 失败不抛异常 (预热失败不该阻断主流程, 只记录).
    """
    from app.collect.endpoints import market_listings_url

    pages = pages or settings.BROWSER_WARMUP_PAGES
    dwell = dwell_sec if dwell_sec is not None else settings.BROWSER_DWELL_SEC
    names = list(item_names)
    done = 0
    for i in range(pages):
        name = random.choice(names) if names else "AK-47 | Redline (Field-Tested)"
        try:
            start = random.choice([0, 0, 100, 200])
            url = market_listings_url(name, start=start, count=10)
            await client.get(url, referer=f"{COMMUNITY}/market/", retries=0)
            done += 1
            # 停留时间带随机波动, 偶发长停留 (在"看"某个物品)
            d = settings.BROWSER_DWELL_SEC * (1 + random.uniform(-0.55, 0.85))
            if random.random() < 0.12:
                d *= random.uniform(1.4, 2.3)
            await asyncio.sleep(max(1.0, min(d, dwell * 3)))
            if i and i % 6 == 0:
                await asyncio.sleep(random.uniform(2.0, 7.0))
        except SteamError as e:
            log.info("warmup stop", page=i, err=str(e)[:120])
            break
    return done


__all__ = [
    "SteamClient", "FetchResult", "SteamError", "RateLimited", "Forbidden", "AuthExpired",
    "NotFound", "CaptchaRequired", "BannedHint", "looks_banned", "warmup_browse",
    "COMMUNITY", "LOGIN", "API", "UA_POOL",
]
