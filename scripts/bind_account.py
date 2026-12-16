"""Steam 账号绑定工具 — 把 3 个 cookie 写进 Windows 凭据管理器并当场验证.

用法:
    python scripts/bind_account.py bind --account acc1
    python scripts/bind_account.py bind --account acc1 --proxy http://user:pass@host:port
    python scripts/bind_account.py check --all
    python scripts/bind_account.py list
    python scripts/bind_account.py unbind --account acc1
    python scripts/bind_account.py import --account acc1 --file cookies.json

为什么要这个脚本:
  steamLoginSecure 是一千多字符的 URL 编码 JWT, 手敲 keyring set 三条命令
  几乎必错. 这里做三件事: 清洗输入 → 写 keyring → 立刻发一次真实请求验证.

验证标准 (与主程序一致):
  GET https://steamcommunity.com/market/ 的响应必须含 g_rgWalletInfo,
  否则说明 cookie 已失效或被判为未登录.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402

from app.config import BASE_DIR, settings  # noqa: E402
from app.collect.client import UA_POOL, _extract_var  # noqa: E402

COOKIE_KEYS = ("steamLoginSecure", "sessionid", "browserid")
MARKET_URL = "https://steamcommunity.com/market/"
LOGIN_URL = "https://store.steampowered.com/login/"

# Steam 的 sessionid / browserid 是 24 位十六进制
HEX24 = re.compile(r"^[0-9a-fA-F]{24}$")
# steamLoginSecure: <steamid64>%7C%7C<JWT>  或解码后的 <steamid64>||<JWT>
LOGIN_SECURE = re.compile(r"^\d{17}(\|\||%7C%7C).{20,}$")


# ══════════════════════════════════════════════════════════
# 输入清洗
# ══════════════════════════════════════════════════════════
def clean_cookie(raw: str, name: str) -> str:
    """去掉用户粘贴时带进来的噪音.

    devtools 复制常见污染: 前后空格 / 引号 / "name=" 前缀 / 换行 / 分号 / 末尾 "Path=/"
    """
    s = (raw or "").strip().strip("\"'").strip()
    # 去掉 "steamLoginSecure=xxx" 这种带名字的前缀
    if s.lower().startswith(name.lower() + "="):
        s = s[len(name) + 1:]
    # Netscape cookie 文件的 7 列格式: domain flag path secure expiry name value
    if "\t" in s and s.count("\t") >= 6:
        s = s.split("\t")[-1]
    # 去掉尾部 "; Path=/" 之类
    if ";" in s:
        s = s.split(";")[0]
    return s.strip().strip("\"'").strip()


def diagnose(value: str) -> str | None:
    """本地预检, 在发请求前就拦掉明显错误."""
    if not value:
        return "为空"
    if len(value) < 8:
        return f"太短 ({len(value)} 字符), 看起来被截断了"
    if value.lower().startswith("eyj"):
        return "这像是 JWT 本体, 但 steamLoginSecure 必须带 <steamid64>|| 前缀"
    if " " in value:
        return "含空格, 可能只复制了值的一部分"
    return None


def validate_format(name: str, value: str) -> str | None:
    if name == "steamLoginSecure":
        if not LOGIN_SECURE.match(value):
            return ("格式不对: 应为 <17位SteamID64>%7C%7C<JWT>, "
                    f"实际开头 '{value[:24]}…'")
        return None
    if name in ("sessionid", "browserid"):
        if not HEX24.match(value):
            return f"格式不对: 应为 24 位十六进制, 实际 '{value[:24]}…' ({len(value)} 字符)"
        return None
    return None


# ══════════════════════════════════════════════════════════
# keyring
# ══════════════════════════════════════════════════════════
def kr_set(account: str, name: str, value: str) -> None:
    import keyring

    keyring.set_password(settings.KEYRING_SERVICE, f"{account}:{name}", value)


def kr_get(account: str, name: str) -> str | None:
    import keyring

    try:
        return keyring.get_password(settings.KEYRING_SERVICE, f"{account}:{name}")
    except Exception:
        return None


def kr_del(account: str, name: str) -> bool:
    import keyring

    try:
        keyring.delete_password(settings.KEYRING_SERVICE, f"{account}:{name}")
        return True
    except Exception:
        return False


# ══════════════════════════════════════════════════════════
# 验证
# ══════════════════════════════════════════════════════════
async def verify(cookies: dict[str, str], proxy: str | None = None,
                 timeout: float = 20.0) -> dict:
    """发一次真实请求, 判断这份 cookie 是否真能进市场页."""
    out: dict = {"ok": False, "reason": None, "wallet": None, "currency": None,
                 "steamid": None, "http": None, "logged_in_as": None}
    headers = {
        "User-Agent": UA_POOL[0],
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Referer": "https://steamcommunity.com/",
    }
    jar = {k: v for k, v in cookies.items() if v}
    kwargs: dict = {"timeout": timeout, "follow_redirects": True, "headers": headers}
    if proxy:
        kwargs["proxy"] = proxy
    try:
        async with httpx.AsyncClient(**kwargs) as c:
            for k, v in jar.items():
                c.cookies.set(k, v, domain=".steamcommunity.com")
            r = await c.get(MARKET_URL)
    except httpx.ProxyError as e:
        out["reason"] = f"代理连不上: {e} — 检查 proxy 地址/账号密码"
        return out
    except httpx.TimeoutException:
        out["reason"] = f"请求超时 ({timeout}s) — 网络或代理不通"
        return out
    except Exception as e:
        out["reason"] = f"{type(e).__name__}: {e}"
        return out

    out["http"] = r.status_code
    html = r.text or ""

    if r.status_code == 429:
        out["reason"] = "429 被限流 — 等 10 分钟再试, 或换 IP"
        return out
    if r.status_code == 403:
        out["reason"] = "403 被拒 — IP 被风控, 换住宅/移动 IP 重试"
        return out

    if "g_rgWalletInfo" in html:
        wallet = _extract_var(html, "g_rgWalletInfo")
        if wallet:
            out["ok"] = True
            bal = int(wallet.get("wallet_balance", 0) or 0)
            out["wallet"] = bal / 100.0
            out["currency"] = wallet.get("wallet_currency")
        sid = re.search(r'"steamid"\s*:\s*"(\d{17})"', html) or \
            re.search(r"g_steamID\s*=\s*[\"'](\d{17})[\"']", html)
        if sid:
            out["steamid"] = sid.group(1)
        return out

    # 没拿到钱包信息 —— 继续细分原因
    if "Sign In" in html or "login" in html.lower() and "g_steamID" not in html:
        out["reason"] = ("未登录: 页面是登录页 — steamLoginSecure 过期, "
                         "重新登录 Steam 后重新导出 cookie")
        return out
    if "g_steamID" in html:
        out["reason"] = ("已登录但拿不到钱包信息 — 账户可能未开通市场 / 有交易限制, "
                         "或 currency(23=CNY) 与账号钱包币种不一致")
        return out
    out["reason"] = (f"响应里没有 g_rgWalletInfo (http {r.status_code}, "
                     f"{len(html)} 字节) — cookie 可能只对了部分字段")
    return out


CURRENCY_NAMES = {1: "USD", 2: "GBP", 3: "EUR", 5: "RUB", 23: "CNY", 24: "JPY",
                  25: "NOK", 26: "PLN", 27: "BRL", 28: "MYR", 29: "PHP", 30: "SGD",
                  31: "THB", 32: "VND", 33: "KRW", 34: "TRY", 35: "UAH", 36: "MXN",
                  37: "CAD", 38: "AUD", 39: "NZD", 40: "CNY", 41: "INR", 42: "CLP",
                  43: "PEN", 44: "COP", 45: "ZAR", 46: "HKD", 47: "TWD", 48: "SAR",
                  49: "AED", 50: "SEK", 51: "ARS", 52: "ILS", 53: "BYN", 54: "KZT",
                  55: "KWD", 56: "QAR", 57: "CRC", 58: "UYU", 59: "BGN", 60: "HRK",
                  61: "CZK", 62: "DKK", 63: "HUF", 64: "IDR", 65: "RON"}


def currency_label(code) -> str:
    try:
        c = int(code)
    except Exception:
        return str(code)
    return f"{c} ({CURRENCY_NAMES.get(c, '?')})"


# ══════════════════════════════════════════════════════════
# accounts.json 读写
# ══════════════════════════════════════════════════════════
def load_accounts_file() -> dict:
    p = Path(settings.ACCOUNTS_FILE)
    if not p.is_absolute():
        p = BASE_DIR / p
    if p.exists():
        try:
            blob = json.loads(p.read_text("utf-8"))
            if isinstance(blob, list):
                return {"accounts": blob}
            if isinstance(blob, dict):
                return blob
        except Exception:
            pass
    return {"accounts": []}


def save_accounts_file(blob: dict) -> Path:
    p = Path(settings.ACCOUNTS_FILE)
    if not p.is_absolute():
        p = BASE_DIR / p
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(blob, ensure_ascii=False, indent=2), "utf-8")
    return p


def upsert_account_entry(account: str, proxy: str | None = None,
                         note: str = "") -> dict:
    blob = load_accounts_file()
    items = blob.setdefault("accounts", [])
    for a in items:
        if a.get("account") == account:
            if proxy:
                a["proxy_url"] = proxy
                a.setdefault("proxy_id", f"proxy-{account}")
            if note:
                a["note"] = note
            a.setdefault("enabled", True)
            save_accounts_file(blob)
            return a
    entry = {
        "account": account,
        "proxy_id": f"proxy-{account}",
        "proxy_url": proxy or "",
        "user_agent": UA_POOL[len(items) % len(UA_POOL)],
        "accept_language": "zh-CN,zh;q=0.9,en;q=0.8",
        "timezone": "Asia/Shanghai",
        "enabled": True,
        "note": note or "cookie 存于 Windows 凭据管理器",
        "cookies": {},
    }
    items.append(entry)
    save_accounts_file(blob)
    return entry


def resolve_proxy(account: str, cli_proxy: str | None) -> str | None:
    if cli_proxy:
        return cli_proxy
    blob = load_accounts_file()
    for a in blob.get("accounts", []):
        if a.get("account") == account:
            return (a.get("proxy_url") or None)
    return None


# ══════════════════════════════════════════════════════════
# 命令
# ══════════════════════════════════════════════════════════
def cmd_bind(args) -> int:
    account = args.account
    values: dict[str, str] = {}

    if getattr(args, "from_env", False):
        # 非交互: 从环境变量读, 用于自动化 / CI, 不往命令行 history 留 cookie
        env_map = {
            "steamLoginSecure": os.environ.get("STEAM_LOGIN_SECURE", ""),
            "sessionid": os.environ.get("STEAM_SESSION_ID", ""),
            "browserid": os.environ.get("STEAM_BROWSERID", ""),
        }
        missing = [k for k, v in env_map.items() if not v]
        if missing:
            print(f"✗ 环境变量缺少: {missing}")
            print("  需要 STEAM_LOGIN_SECURE / STEAM_SESSION_ID / STEAM_BROWSERID")
            return 2
        print(f"\n=== 绑定账号 {account} (来自环境变量) ===")
        for name, raw in env_map.items():
            v = clean_cookie(raw, name)
            e = diagnose(v) or validate_format(name, v)
            if e:
                print(f"  ✗ {name}: {e}")
                if not args.force:
                    return 1
            values[name] = v
            print(f"  ✓ {name} ({len(v)} 字符)")
    else:
        print(f"\n=== 绑定账号 {account} ===")
        print("从 Chrome/Edge 拿 cookie:")
        print("  F12 → Application/应用 → Cookies → https://steamcommunity.com")
        print("  需要三行: steamLoginSecure / sessionid / browserid")
        print("  steamLoginSecure 是 httpOnly, 在 Application 面板能看到, "
              "document.cookie 看不到")
        print("  提示: 先在浏览器里打开一次 https://steamcommunity.com/market/ "
              "确保已登录\n")

        for name in COOKIE_KEYS:
            while True:
                raw = input(f"{name}> ").strip()
                if not raw:
                    print("  跳过(留空)会视为放弃本次绑定")
                    return 2
                v = clean_cookie(raw, name)
                err = diagnose(v) or validate_format(name, v)
                if err:
                    print(f"  ✗ {err}")
                    if not args.force:
                        print("  重新输入, 或加 --force 跳过本地格式检查")
                        continue
                values[name] = v
                print(f"  ✓ 已接受 ({len(v)} 字符)")
                break

    proxy = resolve_proxy(account, args.proxy)
    if proxy:
        print(f"\n使用代理: {proxy}")
    if args.no_verify:
        print("跳过在线验证 (--no-verify)")
        ok = True
        info = {}
    else:
        print("\n正在向 Steam 发真实请求验证…")
        info = asyncio.run(verify(values, proxy, args.timeout))
        ok = bool(info.get("ok"))
        if ok:
            print(f"  ✓ 验证通过")
            print(f"    钱包余额 : {info['wallet']:.2f}")
            print(f"    钱包币种 : {currency_label(info['currency'])}")
            if info.get("steamid"):
                print(f"    SteamID  : {info['steamid']}")
        else:
            print(f"  ✗ 验证失败: {info.get('reason')}")
            print(f"    HTTP {info.get('http')}")

    if ok:
        for name, v in values.items():
            kr_set(account, name, v)
        print(f"\n已写入 Windows 凭据管理器 (服务名 {settings.KEYRING_SERVICE})")
        entry = upsert_account_entry(account, args.proxy,
                                     note=args.note or "cookie 存于 Windows 凭据管理器")
        print(f"已更新账号配置: account={entry['account']} proxy_id={entry['proxy_id']}")
        if info.get("currency") and int(info["currency"]) != settings.STEAM_CURRENCY:
            print(f"\n⚠ 账号钱包币种 = {currency_label(info['currency'])}, "
                  f"但 .env 里 STEAM_CURRENCY={settings.STEAM_CURRENCY}. "
                  f"请在 .env 改成 {info['currency']} 否则价格会算错")
        print("\n下一步:")
        print(f"  python -m app.cli -v run --account {account} --capital 2000 --no-sync-capital")
    else:
        print("\n未写入。修好上面的问题再重跑一次 bind。")
        return 1
    return 0


def cmd_check(args) -> int:
    accounts = ([args.account] if args.account
                else [a.get("account") for a in load_accounts_file().get("accounts", [])])
    accounts = [a for a in accounts if a]
    if not accounts:
        print("accounts.json 里没有账号 — 先跑 bind")
        return 2
    rc = 0
    for acc in accounts:
        print(f"\n=== {acc} ===")
        cookies = {k: kr_get(acc, k) for k in COOKIE_KEYS}
        missing = [k for k, v in cookies.items() if not v]
        if missing:
            print(f"  ✗ keyring 缺少: {missing}")
            rc = 1
            continue
        proxy = resolve_proxy(acc, args.proxy)
        if proxy:
            print(f"  代理: {proxy}")
        info = asyncio.run(verify({k: v for k, v in cookies.items() if v},
                                 proxy, args.timeout))
        if info.get("ok"):
            print(f"  ✓ 有效  余额 {info['wallet']:.2f}  "
                  f"币种 {currency_label(info['currency'])}")
        else:
            print(f"  ✗ {info.get('reason')}  (http {info.get('http')})")
            rc = 1
    return rc


def cmd_list(args) -> int:
    blob = load_accounts_file()
    items = blob.get("accounts", [])
    if not items:
        print("还没有账号 — 跑 python scripts/bind_account.py bind --account acc1")
        return 0
    print(f"{'账号':<12} {'proxy_id':<22} {'proxy_url':<34} cookie")
    print("-" * 88)
    for a in items:
        acc = a.get("account", "?")
        have = sum(1 for k in COOKIE_KEYS if kr_get(acc, k))
        print(f"{acc:<12} {a.get('proxy_id', '-'):<22} "
              f"{(a.get('proxy_url') or '直连'):<34} {have}/3")
    return 0


def cmd_unbind(args) -> int:
    n = sum(1 for k in COOKIE_KEYS if kr_del(args.account, k))
    print(f"已从 keyring 删除 {n}/{len(COOKIE_KEYS)} 条 cookie ({args.account})")
    return 0


def cmd_import(args) -> int:
    p = Path(args.file)
    if not p.exists():
        print(f"文件不存在: {p}")
        return 2
    raw = p.read_text("utf-8")
    values: dict[str, str] = {}
    if p.suffix.lower() == ".json":
        blob = json.loads(raw)
        # 兼容 {"steamLoginSecure": "...", ...} 和浏览器插件导出数组
        if isinstance(blob, dict):
            for k in COOKIE_KEYS:
                if blob.get(k):
                    values[k] = clean_cookie(str(blob[k]), k)
        elif isinstance(blob, list):
            for item in blob:
                name = item.get("name")
                if name in COOKIE_KEYS:
                    values[name] = clean_cookie(str(item.get("value", "")), name)
    else:
        # Netscape cookies.txt
        for line in raw.splitlines():
            if line.startswith("#") or not line.strip():
                continue
            parts = line.split("\t")
            if len(parts) >= 7 and parts[5] in COOKIE_KEYS:
                values[parts[5]] = clean_cookie(parts[6], parts[5])

    missing = [k for k in COOKIE_KEYS if not values.get(k)]
    if missing:
        print(f"✗ 文件里缺少: {missing}")
        return 1
    print(f"✓ 解析到 {len(values)} 条 cookie")
    args.account = args.account
    for k, v in values.items():
        err = diagnose(v) or validate_format(k, v)
        if err:
            print(f"  ✗ {k}: {err}")
            return 1
        kr_set(args.account, k, v)
        print(f"  ✓ {k} ({len(v)} 字符)")
    upsert_account_entry(args.account, args.proxy,
                         note=args.note or "cookie 存于 Windows 凭据管理器")
    print(f"\n已绑定 {args.account}。建议再跑一次 check 确认:")
    print(f"  python scripts/bind_account.py check --account {args.account}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser("bind_account", description="Steam 账号绑定 / 校验")
    sub = p.add_subparsers(dest="cmd", required=True)

    q = sub.add_parser("bind", help="交互式录入 3 个 cookie 并验证")
    q.add_argument("--account", required=True)
    q.add_argument("--proxy", default=None)
    q.add_argument("--no-verify", action="store_true", help="跳过在线验证(不推荐)")
    q.add_argument("--from-env", action="store_true",
                   help="从 STEAM_LOGIN_SECURE/STEAM_SESSION_ID/STEAM_BROWSERID 读")
    q.add_argument("--force", action="store_true", help="跳过本地格式检查")
    q.add_argument("--timeout", type=float, default=20.0)
    q.add_argument("--note", default="")
    q.set_defaults(func=cmd_bind)

    q = sub.add_parser("check", help="校验已绑定 cookie 是否还有效")
    q.add_argument("--account", default=None)
    q.add_argument("--all", action="store_true",
                   help="校验 accounts.json 里所有账号 (默认行为)")
    q.add_argument("--proxy", default=None)
    q.add_argument("--timeout", type=float, default=20.0)
    q.set_defaults(func=cmd_check)

    q = sub.add_parser("list", help="列出账号与 cookie 完整度")
    q.set_defaults(func=cmd_list)

    q = sub.add_parser("unbind", help="删除 keyring 里的 cookie")
    q.add_argument("--account", required=True)
    q.set_defaults(func=cmd_unbind)

    q = sub.add_parser("import", help="从 cookies.json / cookies.txt 导入")
    q.add_argument("--account", required=True)
    q.add_argument("--file", required=True)
    q.add_argument("--proxy", default=None)
    q.add_argument("--note", default="")
    q.set_defaults(func=cmd_import)

    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
