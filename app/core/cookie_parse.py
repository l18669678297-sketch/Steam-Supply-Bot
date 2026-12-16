"""把「粘贴整段 Cookie」做成一等公民 —— 大幅降低手工绑定的出错率.

为什么
------
Chrome 127+ / Edge 158 的 App-Bound Encryption（v20）让程序读不了 cookie，
只能人工复制。而 `steamLoginSecure` 是一千多字符的 JWT，在 Application 面板里
双击全选经常选不全。

从 Network 面板复制**整条 Cookie 请求头**（或直接 Copy as cURL）一次就包含
全部 cookie，比逐个复制 3 个值可靠得多。这个模块负责把整段文本拆成结构化 cookie。
"""
import json
import re

from app.core.cookies import COOKIE_KEYS, clean_cookie

# Cookie 头里不该当 cookie 的属性
_ATTRS = {"path", "domain", "expires", "max-age", "secure", "httponly",
          "samesite", "priority", "comment", "version"}

# cURL 里取 cookie 的几种写法（单引号和双引号都要覆盖）
_Q1 = "'"
_Q2 = '"'
_CURL_PATTERNS = [
    r"-H\s+" + _Q1 + r"cookie:\s*([^" + _Q1 + r"]+)" + _Q1,
    r'-H\s+"cookie:\s*([^"]+)"',
    r"--header\s+" + _Q1 + r"cookie:\s*([^" + _Q1 + r"]+)" + _Q1,
    r'--header\s+"cookie:\s*([^"]+)"',
    r"(?:^|\s)-b\s+" + _Q1 + r"([^" + _Q1 + r"]+)" + _Q1,
    r'(?:^|\s)-b\s+"([^"]+)"',
]


def parse_curl(text: str) -> dict[str, str]:
    """从 DevTools 的 "Copy as cURL" 里抠出 cookie.

    形如::

        curl 'https://steamcommunity.com/market/' \\
          -H 'accept: */*' \\
          -H 'cookie: steamLoginSecure=...; sessionid=...' \\
          --compressed
    """
    for pat in _CURL_PATTERNS:
        m = re.search(pat, text, re.I | re.S)
        if not m:
            continue
        raw = m.group(1)
        raw = raw.replace("\\\n", " ").replace("\\\r\n", " ")
        out: dict[str, str] = {}
        for part in raw.split(";"):
            part = part.strip().strip("'").strip('"')
            if "=" not in part:
                continue
            k, v = part.split("=", 1)
            k = k.strip().strip("'").strip('"')
            v = v.strip().strip("'").strip('"')
            if not k or not v or k.lower() in _ATTRS:
                continue
            out[k] = v
        if out:
            return out
    return {}


def parse_cookie_any(text: str) -> dict[str, str]:
    """把各种粘贴格式解析成 {name: value}.

    支持:
      * ``curl 'https://...' -H 'cookie: a=1; b=2'``   ← Copy as cURL
      * ``a=1; b=2; c=3``                              ← Cookie 请求头的值
      * ``Cookie: a=1; b=2``                           ← 带名字的整行
      * 多行（每行一个 ``name=value``）
      * ``[{"name":"a","value":"1"}]``                 ← DevTools "Copy as JSON"
      * ``{"a":"1"}``                                  ← 插件导出的对象
    """
    out: dict[str, str] = {}
    if not text:
        return out
    t = text.strip()

    # 0) cURL
    if t[:4].lower() == "curl":
        curl_out = parse_curl(t)
        if curl_out:
            return curl_out

    # 1) JSON
    if t[:1] in "[{":
        try:
            blob = json.loads(t)
        except Exception:
            blob = None
        if isinstance(blob, list):
            for item in blob:
                if isinstance(item, dict) and item.get("name"):
                    out[str(item["name"])] = str(item.get("value", ""))
            if out:
                return out
        elif isinstance(blob, dict):
            for k, v in blob.items():
                if isinstance(v, str):
                    out[k] = v
            if out:
                return out

    # 2) 去掉 "Cookie:" 前缀（可能有多行）
    lines = []
    for ln in t.splitlines():
        s = ln.strip().rstrip(",")
        if not s:
            continue
        if s.lower().startswith("cookie:"):
            s = s[7:].strip()
        lines.append(s)

    # 3) 按分号拆，兼容值里含 '='
    for s in lines:
        for part in s.split(";"):
            # 有的导出工具把每个 name=value 整体加引号: "a=1"; "b=2"
            part = part.strip().strip('"').strip("'")
            if not part or "=" not in part:
                continue
            k, v = part.split("=", 1)
            k = k.strip().strip('"').strip("'")
            v = v.strip().strip('"').strip("'")
            if not k or not v:
                continue
            if k.lower() in _ATTRS:
                continue
            out[k] = v
    return out


def extract_steam_cookies(text: str) -> tuple[dict[str, str], list[str]]:
    """从任意粘贴内容里提取 Steam 需要的 3 个 cookie.

    返回 (找到的, 缺失的). 值会做一次清洗（去引号、去 ``name=`` 前缀）。
    """
    parsed = parse_cookie_any(text)
    got: dict[str, str] = {}
    for k in COOKIE_KEYS:
        v = parsed.get(k)
        if v:
            got[k] = clean_cookie(v, k)
    missing = [k for k in COOKIE_KEYS if not got.get(k)]
    return got, missing


def looks_like_cookie_header(text: str) -> bool:
    if not text:
        return False
    return bool(re.search(r"steamLoginSecure\s*=", text, re.I)) or (
        "sessionid" in text.lower() and "browserid" in text.lower())


__all__ = ["parse_cookie_any", "parse_curl", "extract_steam_cookies",
           "looks_like_cookie_header"]
