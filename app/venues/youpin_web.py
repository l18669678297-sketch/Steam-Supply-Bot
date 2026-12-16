"""悠悠有品（UUYP）网页登录态适配器.

为什么单独做一套
----------------
现有的 `YoupinVenue` 是给**开放平台**用的：需要 AppKey/AppSecret 做
HMAC-SHA256 签名。但普通用户在网页登录后没有这些东西 —— 他只有浏览器里
那套 cookie + Authorization token。

实测（2026-12-14）：
    POST https://api.youpin898.com/api/homepage/es/template/GetCsGoPagedList
    → {"Code": 84103, "Msg": "登录悠悠有品，解锁更多功能", "Data": null}

即：端点对，但必须带登录凭证。所以这里用 cookie / authorization 直接调，
不做签名。
"""
from __future__ import annotations

import json
from typing import Any

import httpx

from app.config import settings
from app.core.logging import get_logger
from app.venues.base import (
    Cred,
    CredField,
    SignSpec,
    VenueAdapter,
    VenueError,
    VenueResult,
    parse_price_any,
)

log = get_logger("venues.youpin_web")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36")

# 商品列表（公开端点，需登录）
LIST_PATH = "/api/homepage/es/template/GetCsGoPagedList"
# 账户/用户信息（如果能用，做连通性测试最合适）
ACCOUNT_PATHS = (
    # 从 www.youpin898.com 的 umi bundle 里挖到的真实路径
    "/api/youpin/bff/user/Account/getUserInfoForApp",
    "/api/youpin/openapi/getDeveloperInfo",
    "/api/youpin/openapi/queryApplyInfo",
    # 保底猜测
    "/api/user/GetUserInfo",
    "/api/user/info",
)


class YoupinWebVenue(VenueAdapter):
    """悠悠有品网页登录态（cookie / Authorization）."""

    ven = "youpin_web"
    name = "悠悠有品（网页登录态）"
    base_url = "https://pc-api.youpin898.com"
    docs = "浏览器 DevTools → 任一请求 → Copy as cURL，整段粘贴即可"
    note = ("用浏览器登录后的 cookie/authorization，不需要开放平台 AppKey。"
            "适合没有开发者账号的普通用户。")
    enabled = True

    fields = [
        CredField(
            "curl", "粘贴 cURL（推荐）",
            "F12 → Network → 右键任一 api.youpin898.com 请求 → Copy as cURL",
            secret=True, required=False,
            hint="会自动从中提取 cookie 和 authorization"),
        CredField(
            "authorization", "Authorization（可选）",
            "Bearer xxxxx 或原始 token", secret=True, required=False,
            hint="从请求头里复制，通常以 Bearer 开头"),
        CredField(
            "cookie", "Cookie（可选）",
            "整段 Cookie 请求头", secret=True, required=False),
        CredField(
            "api_key", "API Key（可选）",
            "悠悠「Steam账号管理」页里那个 API Key",
            secret=True, required=False,
            hint="有些接口用个人 Key 直接鉴权，不走签名"),
    ]

    # 不用签名
    sign = SignSpec(algo="none")

    test_path = "/api/youpin/bff/user/Account/getUserInfoForApp"
    price_path = LIST_PATH
    price_batch = 20
    name_field = "CommodityName"
    price_unit = "yuan"

    # ───────────── 凭证提取 ─────────────
    @staticmethod
    def _from_curl(curl: str) -> tuple[str, str]:
        """从 cURL 里抠出 (authorization, cookie)."""
        import re

        auth = ""
        cookie = ""
        for pat in (r"-H\s+'authorization:\s*([^']+)'",
                    r'-H\s+"authorization:\s*([^"]+)"',
                    r"--header\s+'authorization:\s*([^']+)'",
                    r'--header\s+"authorization:\s*([^"]+)"'):
            m = re.search(pat, curl, re.I)
            if m:
                auth = m.group(1).strip()
                break
        for pat in (r"-H\s+'cookie:\s*([^']+)'",
                    r'-H\s+"cookie:\s*([^"]+)"',
                    r"--header\s+'cookie:\s*([^']+)'",
                    r'--header\s+"cookie:\s*([^"]+)"',
                    r"-b\s+'([^']+)'",
                    r'-b\s+"([^"]+)"'):
            m = re.search(pat, curl, re.I | re.S)
            if m:
                cookie = m.group(1).replace("\\\n", " ").strip()
                break
        return auth, cookie

    def _resolve_cred(self, cred: Cred) -> tuple[str, str, str]:
        """把四种输入归一成 (authorization, cookie, api_key)."""
        auth = (cred.get("authorization") or "").strip()
        cookie = (cred.get("cookie") or "").strip()
        api_key = (cred.get("api_key") or "").strip()
        curl = (cred.get("curl") or "").strip()
        if curl:
            a2, c2 = self._from_curl(curl)
            auth = auth or a2
            cookie = cookie or c2
        return auth, cookie, api_key

    def _headers(self, cred: Cred) -> dict[str, str]:
        auth, cookie, api_key = self._resolve_cred(cred)
        h = {
            "User-Agent": UA,
            "Accept": "application/json, text/plain, */*",
            "Content-Type": "application/json",
            "Origin": "https://www.youpin898.com",
            "Referer": "https://www.youpin898.com/",
        }
        if auth:
            h["Authorization"] = auth if auth.lower().startswith(("bearer", "basic")) else f"Bearer {auth}"
        if cookie:
            h["Cookie"] = cookie
        if api_key and not auth:
            # 悠悠个人 Key 的常见几种带法，都塞上，能中一个就行
            h["Authorization"] = api_key if api_key.lower().startswith(
                ("bearer", "basic")) else f"Bearer {api_key}"
            h["uk"] = api_key
            h["X-Api-Key"] = api_key
        return h

    def missing_fields(self, cred: Cred) -> list[str]:
        auth, cookie, api_key = self._resolve_cred(cred)
        if not auth and not cookie and not api_key:
            return ["cURL / Cookie / Authorization / API Key 至少填一个"]
        return []

    # ───────────── 连通性测试 ─────────────
    async def test_connection(self, cred: Cred, timeout: float = 15.0,
                              proxy: str | None = None) -> VenueResult:
        import time as _t

        headers = self._headers(cred)
        eff = proxy or settings.EGRESS_PROXY or None
        t0 = _t.monotonic()

        def ms() -> int:
            return int((_t.monotonic() - t0) * 1000)

        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True,
                                     proxy=eff) as c:
            # 1) 先试账户端点
            for path in ACCOUNT_PATHS:
                try:
                    r = await c.get(self.base_url + path, headers=headers)
                except Exception:  # noqa: BLE001
                    continue
                if r.status_code == 404:
                    continue
                try:
                    j = r.json()
                except Exception:
                    continue
                code = j.get("Code", j.get("code"))
                if code == 84103:
                    return VenueResult(
                        ok=False, venue=self.ven, stage="auth",
                        message="未登录：凭证无效或已过期（Code 84103）",
                        http_status=r.status_code, latency_ms=ms(),
                        detail={"path": path, "raw": str(j)[:200]})
                if code in (0, 200) and j.get("Data") is not None:
                    d = j.get("Data") or {}
                    nick = (d.get("NickName") or d.get("nickName")
                            or d.get("UserName") or d.get("userName")
                            or d.get("nickname") or d.get("Nickname") or "")
                    if isinstance(d, dict) and not nick:
                        for kk in ("UserInfo", "userInfo", "Account"):
                            sub = d.get(kk)
                            if isinstance(sub, dict):
                                nick = (sub.get("NickName") or sub.get("nickName")
                                        or sub.get("UserName") or "")
                                if nick:
                                    break
                    return VenueResult(
                        ok=True, venue=self.ven, stage="auth",
                        message=f"登录有效{f' · {nick}' if nick else ''}",
                        http_status=r.status_code, latency_ms=ms(),
                        detail={"path": path,
                                "keys": list(d.keys())[:12] if isinstance(d, dict) else []})

            # 2) 账户端点都不通 → 退一步测商品列表
            try:
                r = await c.post(self.base_url + LIST_PATH, headers=headers,
                                 json={"pageIndex": 1, "pageSize": 2,
                                       "gameId": "730"})
                j = r.json()
            except Exception as e:  # noqa: BLE001
                return VenueResult(
                    ok=False, venue=self.ven, stage="http",
                    message=f"请求失败：{type(e).__name__} {str(e)[:70]}",
                    latency_ms=ms())

            code = j.get("Code", j.get("code"))
            if code in (0, 200):
                return VenueResult(
                    ok=True, venue=self.ven, stage="auth",
                    message=f"商品接口可用（TotalCount {j.get('TotalCount')}）",
                    http_status=r.status_code, latency_ms=ms(),
                    detail={"total": j.get("TotalCount")})
            if code == 84103:
                return VenueResult(
                    ok=False, venue=self.ven, stage="auth",
                    message="未登录：Code 84103，请重新复制 cURL 或 API Key",
                    http_status=r.status_code, latency_ms=ms())
            return VenueResult(
                ok=False, venue=self.ven, stage="http",
                message=f"商品接口返回 Code {code}: {j.get('Msg')}",
                http_status=r.status_code, latency_ms=ms(),
                detail={"raw": str(j)[:200]})

    # ───────────── 拉价格 ─────────────
    async def fetch_prices(
        self, cred: Cred, names: list[str], timeout: float = 20.0,
        proxy: str | None = None,
    ) -> dict[str, dict]:
        """悠悠没有"批量按名字查"的公开端点，用搜索接口逐条查."""
        headers = self._headers(cred)
        eff = proxy or settings.EGRESS_PROXY or None
        out: dict[str, dict] = {}
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True,
                                     proxy=eff) as c:
            for nm in names[: self.price_batch]:
                body = {
                    "pageIndex": 1, "pageSize": 5, "gameId": "730",
                    "keyWords": nm, "sortType": 1,
                }
                try:
                    r = await c.post(self.base_url + LIST_PATH,
                                     headers=headers, json=body)
                    j = r.json()
                except Exception as e:  # noqa: BLE001
                    out[nm] = {"ok": False, "error": f"{type(e).__name__}"}
                    continue
                code = j.get("Code", j.get("code"))
                if code not in (0, 200):
                    out[nm] = {"ok": False, "error": f"Code {code} {j.get('Msg')}"}
                    continue
                items = self._extract_items(j)
                if not items:
                    out[nm] = {"ok": False, "error": "无结果"}
                    continue
                # 取最便宜的那个
                best = None
                for it in items:
                    p = parse_price_any(
                        it.get("Price") or it.get("price")
                        or it.get("SellPrice") or it.get("MinPrice"), "yuan")
                    if p is None:
                        continue
                    if best is None or p < best[0]:
                        best = (p, it)
                if best is None:
                    out[nm] = {"ok": False, "error": "无有效价格"}
                    continue
                price, it = best
                out[nm] = {
                    "ok": True, "price": str(price), "unit": "yuan",
                    "name": it.get("CommodityName") or it.get("name") or nm,
                    "raw": {k: it.get(k) for k in
                            ("CommodityName", "Price", "ExteriorName",
                             "RarityName", "TemplateId") if k in it},
                }
        return out

    @staticmethod
    def _extract_items(j: dict) -> list[dict]:
        d = j.get("Data")
        if isinstance(d, list):
            return d
        if isinstance(d, dict):
            for k in ("Data", "List", "list", "Items", "items", "CommodityList"):
                v = d.get(k)
                if isinstance(v, list):
                    return v
        return []


__all__ = ["YoupinWebVenue", "LIST_PATH"]
