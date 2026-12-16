"""从 HAR 文件里提取 Steam cookie.

为什么需要
----------
手工从 DevTools 复制容易漏（steamLoginSecure 一千多字符）。而 DevTools 的
"Save all as HAR with content" 会把**每个请求的完整请求头**打包成一个 JSON，
其中就包含 Cookie。用户导出一个文件，程序自动解析 —— 比复制粘贴可靠。

用法
----
    python scripts/import_from_har.py <path-to.har> --account acc1
"""
from __future__ import annotations

import json
from pathlib import Path

from app.core.cookie_parse import parse_cookie_any
from app.core.cookies import COOKIE_KEYS, clean_cookie

STEAM_DOMAINS = ("steamcommunity.com", "steampowered.com", "steam.tv")


def _host(url: str) -> str:
    if "://" not in url:
        return ""
    try:
        return url.split("/")[2].split(":")[0].lower()
    except Exception:
        return ""


def _is_steam(host: str) -> bool:
    return any(host == d or host.endswith("." + d) for d in STEAM_DOMAINS)


def _headers(hs) -> dict[str, str]:
    out: dict[str, str] = {}
    for h in hs or []:
        name = str(h.get("name", "")).strip().lower()
        if name:
            out[name] = str(h.get("value", ""))
    return out


def harvest(har_path: str | Path) -> dict:
    """返回 {cookies, sources, stats}.

    cookies: 找到的 Steam cookie（3 个）
    sources: 每个 cookie 是从哪条请求的哪个位置拿到的（便于排查）
    """
    p = Path(har_path)
    if not p.exists():
        raise FileNotFoundError(str(p))
    raw = p.read_text(encoding="utf-8", errors="replace")
    blob = json.loads(raw)
    entries = ((blob.get("log") or {}).get("entries")) or []

    cookies: dict[str, str] = {}
    sources: dict[str, str] = {}
    stats = {
        "entries": len(entries),
        "steam_entries": 0,
        "with_cookie_header": 0,
        "with_cookie_array": 0,
        "with_set_cookie": 0,
    }

    for i, e in enumerate(entries):
        req = e.get("request") or {}
        url = str(req.get("url", ""))
        host = _host(url)
        if not _is_steam(host):
            continue
        stats["steam_entries"] += 1

        # 1) request.headers 里的 Cookie
        hdrs = _headers(req.get("headers"))
        ck = hdrs.get("cookie")
        if ck:
            stats["with_cookie_header"] += 1
            parsed = parse_cookie_any(ck)
            for k in COOKIE_KEYS:
                if k not in cookies and parsed.get(k):
                    cookies[k] = clean_cookie(parsed[k], k)
                    sources[k] = f"entry#{i} Cookie头 ({host})"

        # 2) request.cookies 数组（Chrome 有时把 Cookie 拆成数组）
        arr = req.get("cookies") or []
        if arr:
            stats["with_cookie_array"] += 1
            for c in arr:
                name = c.get("name")
                if name in COOKIE_KEYS and name not in cookies and c.get("value"):
                    cookies[name] = clean_cookie(str(c["value"]), name)
                    sources[name] = f"entry#{i} cookies数组 ({host})"

        # 3) response 的 Set-Cookie（兜底：登录时新种的 cookie）
        resp = e.get("response") or {}
        for h in resp.get("headers") or []:
            if str(h.get("name", "")).lower() != "set-cookie":
                continue
            stats["with_set_cookie"] += 1
            val = str(h.get("value", ""))
            pairs = val.split(";")[0]
            if "=" not in pairs:
                continue
            k, v = pairs.split("=", 1)
            k, v = k.strip(), v.strip()
            if k in COOKIE_KEYS and k not in cookies and v:
                cookies[k] = clean_cookie(v, k)
                sources[k] = f"entry#{i} Set-Cookie ({host})"

    missing = [k for k in COOKIE_KEYS if not cookies.get(k)]
    return {"cookies": cookies, "sources": sources, "missing": missing,
            "stats": stats}


def har_hint(result: dict) -> str:
    """给前端的一句话结论."""
    if not result["missing"]:
        return "解析成功，3 个 cookie 都拿到了"
    st = result["stats"]
    if st["steam_entries"] == 0:
        return ("HAR 里没有 steam 域名的请求 —— 导出时页签必须是 "
                "steamcommunity.com 或 store.steampowered.com")
    if st["with_cookie_header"] == 0 and st["with_cookie_array"] == 0:
        return ("HAR 里有 steam 请求，但都没有 Cookie 头 —— 说明那些请求"
                "根本没发出去（网络不通），或者导出时没勾选完整头")
    return f"只解析到 {list(result['cookies']) or '无'}，缺 {result['missing']}"


__all__ = ["harvest", "har_hint", "STEAM_DOMAINS"]
