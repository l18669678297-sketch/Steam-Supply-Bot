"""Steam cookie 的清洗 / 校验 / 在线验证 —— 终端与 Web 共用一份逻辑."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

import httpx

from app.collect.client import UA_POOL, _extract_var

COOKIE_KEYS = ("steamLoginSecure", "sessionid", "browserid")
MARKET_URL = "https://steamcommunity.com/market/"

# steamLoginSecure: <steamid64>%7C%7C<JWT>  或解码后的 <steamid64>||<JWT>
LOGIN_SECURE_RE = re.compile(r"^\d{17}(\|\||%7C%7C).{20,}$")
# sessionid / browserid 是 24 位十六进制
HEX24_RE = re.compile(r"^[0-9a-fA-F]{24}$")

CURRENCY_NAMES = {
    1: "USD", 2: "GBP", 3: "EUR", 5: "RUB", 23: "CNY", 24: "JPY", 25: "NOK",
    26: "PLN", 27: "BRL", 28: "MYR", 29: "PHP", 30: "SGD", 31: "THB", 32: "VND",
    33: "KRW", 34: "TRY", 35: "UAH", 36: "MXN", 37: "CAD", 38: "AUD", 39: "NZD",
    40: "CNY", 41: "INR", 42: "CLP", 43: "PEN", 44: "COP", 45: "ZAR", 46: "HKD",
    47: "TWD", 48: "SAR", 49: "AED", 50: "SEK", 51: "ARS", 52: "ILS", 53: "BYN",
    54: "KZT", 55: "KWD", 56: "QAR", 57: "CRC", 58: "UYU", 59: "BGN", 60: "HRK",
    61: "CZK", 62: "DKK", 63: "HUF", 64: "IDR", 65: "RON",
}


def currency_label(code: Any) -> str:
    try:
        c = int(code)
    except Exception:
        return str(code)
    return f"{c} ({CURRENCY_NAMES.get(c, '?')})"


def clean_cookie(raw: str, name: str) -> str:
    """去掉从 devtools / 导出文件粘贴时带进来的噪音.

    常见污染: 前后空格、引号、"name=" 前缀、换行、"; Path=/"、
    Netscape cookies.txt 的 7 列制表符格式。
    """
    s = (raw or "").strip().strip("\"'").strip()
    if s.lower().startswith(name.lower() + "="):
        s = s[len(name) + 1:]
    if "\t" in s and s.count("\t") >= 6:
        s = s.split("\t")[-1]
    if ";" in s:
        s = s.split(";")[0]
    return s.strip().strip("\"'").strip()


def diagnose(name: str, value: str) -> str | None:
    """本地预检，在发请求前就拦掉明显错误."""
    if not value:
        return "为空"
    if len(value) < 8:
        return f"太短（{len(value)} 字符），看起来被截断了"
    if name == "steamLoginSecure":
        if value.lower().startswith("eyj"):
            return "这像是 JWT 本体，但 steamLoginSecure 必须带 <steamid64>|| 前缀"
        if " " in value:
            return "含空格，可能只复制了值的一部分"
    return None


def jwt_expiry(value: str) -> int | None:
    """从 steamLoginSecure 里解析 JWT 的 exp（Unix 秒）.

    Steam 的 steamLoginSecure 形如 ``<SteamID64>%7C%7C<JWT>``。
    JWT 过期后 Steam 不会返回 401，而是**给你一个 HTTP 200 + 空 body** ——
    这很容易被误判成"你没有库存"。所以调用方要先查这个。
    """
    import base64
    import json

    if not value:
        return None
    raw = value.replace("%7C%7C", "||")
    if "||" not in raw:
        return None
    jwt = raw.split("||", 1)[1]
    seg = jwt.split(".")
    if len(seg) < 2:
        return None
    payload = seg[1] + "=" * (-len(seg[1]) % 4)
    try:
        d = json.loads(base64.urlsafe_b64decode(payload))
    except Exception:
        return None
    exp = d.get("exp")
    return int(exp) if isinstance(exp, (int, float)) else None


def cookie_status(value: str) -> dict:
    """cookie 健康度：{exp, left_seconds, expired, human}."""
    import time

    exp = jwt_expiry(value)
    if not exp:
        return {"exp": None, "left_seconds": None, "expired": None, "human": "无法解析"}
    left = exp - int(time.time())
    if left > 0:
        h = left // 3600
        human = f"有效，剩余 {h} 小时" if h >= 1 else f"有效，剩余 {left // 60} 分钟"
    else:
        human = f"已过期 {-left // 3600} 小时"
    return {"exp": exp, "left_seconds": left, "expired": left <= 0, "human": human}


def validate_format(name: str, value: str) -> str | None:
    """只在"明显不像"时才拦，不做过度假设.

    `steamLoginSecure` 有硬格式（<17位SteamID64>%7C%7C<JWT>），严格校验。

    `sessionid` / `browserid` 就**不能**假设是 24 位 hex —— 实测 Steam
    会给出纯数字形式（如 18 位的 123456789012345678），早期版本才是
    24 位十六进制。这两个值只要非空、长度合理、字符集正常就接受；
    毕竟从浏览器读出来的本来就一定是真的。
    """
    if name == "steamLoginSecure":
        if not LOGIN_SECURE_RE.match(value):
            return (f"格式不对：应为 <17位SteamID64>%7C%7C<JWT>，"
                    f"实际开头 '{value[:24]}…'")
        return None
    if name in ("sessionid", "browserid"):
        if len(value) < 8:
            return f"太短（{len(value)} 字符），可能只复制了一部分"
        if len(value) > 128:
            return f"太长（{len(value)} 字符），可能粘错了"
        if not re.fullmatch(r"[0-9A-Za-z_\-.%]+", value):
            # 出现空白/引号/分号之类几乎必然是粘错
            bad = "".join(c for c in value if not re.match(r"[0-9A-Za-z_\-.%]", c))[:6]
            return f"含异常字符 {bad!r}，可能粘错了"
        return None
    return None


def check_cookie(name: str, raw: str, force: bool = False
                 ) -> tuple[str | None, str | None]:
    """返回 (清洗后的值, 错误信息). force=True 时只做 diagnose 不做格式校验."""
    v = clean_cookie(raw, name)
    err = diagnose(name, v)
    if err:
        return None, err
    if not force:
        err = validate_format(name, v)
        if err:
            return None, err
    return v, None


@dataclass
class VerifyResult:
    ok: bool
    reason: str | None = None
    wallet: float | None = None
    currency: Any = None
    steamid: str | None = None
    http: int | None = None
    stage: str = ""
    sessionid: str | None = None      # 从页面 g_sessionID 提取（缺失时用来补齐）
    browserid: str | None = None

    def as_dict(self) -> dict:
        return {
            "ok": self.ok, "reason": self.reason, "wallet": self.wallet,
            "currency": self.currency,
            "currency_label": currency_label(self.currency) if self.currency else None,
            "steamid": self.steamid, "http": self.http, "stage": self.stage,
            "sessionid_recovered": bool(self.sessionid),
        }


async def verify(cookies: dict[str, str], proxy: str | None = None,
                 timeout: float = 20.0) -> VerifyResult:
    """发一次真实请求判断 cookie 是否还能进市场页.

    成功判据与主程序完全一致: 响应必须含 g_rgWalletInfo。
    """
    jar = {k: v for k, v in cookies.items() if v}
    missing = [k for k in COOKIE_KEYS if not jar.get(k)]
    if missing:
        return VerifyResult(False, f"缺少 cookie: {missing}", stage="input")

    headers = {
        "User-Agent": UA_POOL[0],
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Referer": "https://steamcommunity.com/",
    }
    from app.config import settings as _s

    kwargs: dict[str, Any] = {"timeout": timeout, "follow_redirects": True,
                              "headers": headers}
    eff_proxy = proxy or _s.EGRESS_PROXY or None
    if eff_proxy:
        kwargs["proxy"] = eff_proxy
    try:
        async with httpx.AsyncClient(**kwargs) as c:
            for k, v in jar.items():
                c.cookies.set(k, v, domain=".steamcommunity.com")
            r = await c.get(MARKET_URL)
    except httpx.ProxyError as e:
        return VerifyResult(False, f"代理连不上: {e} —— 检查 proxy 地址/账号密码",
                            stage="proxy")
    except httpx.TimeoutException:
        return VerifyResult(False, f"请求超时（{timeout}s）—— 网络或代理不通",
                            stage="http")
    except Exception as e:  # noqa: BLE001
        return VerifyResult(False, f"{type(e).__name__}: {e}", stage="http")

    html = r.text or ""
    if r.status_code == 429:
        return VerifyResult(False, "429 被限流 —— 等 10 分钟再试，或换 IP",
                            http=429, stage="rate")
    if r.status_code == 403:
        return VerifyResult(False, "403 被拒 —— IP 被风控，换住宅/移动 IP 重试",
                            http=403, stage="forbidden")

    if "g_rgWalletInfo" in html:
        wallet = _extract_var(html, "g_rgWalletInfo")
        ok = VerifyResult(True, "验证通过", http=r.status_code, stage="ok")
        if wallet:
            ok.wallet = int(wallet.get("wallet_balance", 0) or 0) / 100.0
            ok.currency = wallet.get("wallet_currency")
        sid = (re.search(r'"steamid"\s*:\s*"(\d{17})"', html)
               or re.search(r"g_steamID\s*=\s*[\"'](\d{17})[\"']", html))
        if sid:
            ok.steamid = sid.group(1)
        # sessionid 是 session cookie，浏览器关掉就没了；页面里的 g_sessionID
        # 一直在，可以借此把 sessionid 补回来（交易接口需要它）
        for pat in (r'g_sessionID\s*=\s*"([0-9a-fA-F]{24})"',
                    r'"sessionid"\s*:\s*"([0-9a-fA-F]{24})"',
                    r'g_sessionID\s*=\s*\'([0-9a-fA-F]{24})\''):
            m = re.search(pat, html)
            if m:
                ok.sessionid = m.group(1)
                break
        return ok

    if "Sign In" in html or ("login" in html.lower() and "g_steamID" not in html):
        return VerifyResult(
            False, "未登录：页面是登录页 —— steamLoginSecure 已过期，"
                   "重新登录 Steam 后重新导出 cookie",
            http=r.status_code, stage="auth")
    if "g_steamID" in html:
        return VerifyResult(
            False, "已登录但拿不到钱包信息 —— 账号可能未开通市场 / 有交易限制，"
                   "或钱包币种与 STEAM_CURRENCY 不一致",
            http=r.status_code, stage="wallet")
    return VerifyResult(
        False, f"响应里没有 g_rgWalletInfo（http {r.status_code}，"
               f"{len(html)} 字节）—— cookie 可能只对了部分字段",
        http=r.status_code, stage="unknown")


__all__ = ["jwt_expiry", "cookie_status", 
    "COOKIE_KEYS", "MARKET_URL", "CURRENCY_NAMES", "currency_label", "clean_cookie",
    "diagnose", "validate_format", "check_cookie", "VerifyResult", "verify",
]
