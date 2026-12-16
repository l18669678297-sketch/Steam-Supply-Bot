"""从本机浏览器直接导入 Steam cookie（薄包装，核心在 app/core/browser_import.py）.

用法:
    python scripts/import_from_browser.py                  # 自动找 + 解密 + 验证 + 写入
    python scripts/import_from_browser.py --list           # 只看找到什么
    python scripts/import_from_browser.py --wait 90        # 浏览器占着文件时等它关闭
    python scripts/import_from_browser.py --account acc1 --proxy http://...
    python scripts/import_from_browser.py --ssh            # 只打印，不写也行
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.core.browser_import import COOKIE_KEYS, diag_hint, scan  # noqa: E402


def mask(v: str) -> str:
    return f"{v[:4]}…({len(v)} 字符)" if v else "-"


def print_result(res) -> None:
    if not res.found:
        print("没找到可用的 Steam cookie。\n")
        for b in res.blocked:
            print(f"  [{b.label()}] {b.warning[:200]}")
        print(f"\n结论: {diag_hint(res)}")
        print("\n下一步:")
        print("  1. 在 Chrome / Edge 里打开 https://steamcommunity.com/market/")
        print("     （能看到市场页面，不是登录页）")
        print("  2. 关掉那个浏览器（运行时 Cookies 文件被独占锁）")
        print("  3. 再跑一次，或加 --wait 120 让它等着")
        print("  或直接在网页里手工粘贴: http://127.0.0.1:8800/?tab=account")
        return

    print(f"找到 {len(res.found)} 份可用 cookie:\n")
    for i, f in enumerate(res.found, 1):
        print(f"  [{i}] {f.label()}")
        for k in COOKIE_KEYS:
            print(f"      {k:18s} {mask(f.cookies.get(k, ''))}")
    for b in res.blocked:
        print(f"  (跳过) {b.label()} — {b.warning[:120]}")


def install(account: str, cookies: dict, proxy: str | None) -> int:
    import keyring

    from app.config import settings
    from app.core.cookies import currency_label, verify
    from app.risk.fingerprint import upsert_account_entry

    print("\n向 Steam 发一次真实请求验证…")
    vr = asyncio.run(verify({k: cookies.get(k, "") for k in COOKIE_KEYS}, proxy))
    if not vr.ok:
        print(f"  ✗ 验证失败: {vr.reason}")
        print("\n没有写入。可能原因：cookie 过期 / IP 被风控 / 账号未开通市场")
        print("→ 重新登录 Steam 后再跑，或走网页手工粘贴")
        return 1

    print("  ✓ 验证通过")
    if vr.wallet is not None:
        print(f"    钱包余额 : {vr.wallet:.2f}")
    if vr.currency:
        print(f"    钱包币种 : {currency_label(vr.currency)}")
    if vr.steamid:
        print(f"    SteamID  : {vr.steamid}")

    for k in COOKIE_KEYS:
        keyring.set_password(settings.KEYRING_SERVICE, f"{account}:{k}", cookies[k])
    entry = upsert_account_entry(account, proxy, note="cookie 由浏览器自动导入")
    print(f"\n已写入 Windows 凭据管理器（服务名 {settings.KEYRING_SERVICE}）")
    print(f"账号: {entry['account']}  proxy_id: {entry['proxy_id']}")
    if vr.currency and int(vr.currency) != settings.STEAM_CURRENCY:
        print(f"\n⚠ 钱包币种 {vr.currency} 与 STEAM_CURRENCY="
              f"{settings.STEAM_CURRENCY} 不一致，去「设置」改")
    print("\n下一步: http://127.0.0.1:8800/?tab=account")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser("import_from_browser")
    ap.add_argument("--account", default="acc1")
    ap.add_argument("--proxy", default=None)
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--wait", type=int, default=90)
    ap.add_argument("--no-verify", action="store_true")
    args = ap.parse_args(argv)

    print("扫描本机浏览器…")
    res = scan(wait_seconds=args.wait,
               on_wait=lambda el, names: print(
                   f"  等待 {'/'.join(names)} 关闭… {el}s"))
    print_result(res)
    if not res.found:
        return 2
    if args.list:
        print("\n--list 模式：不写入。")
        return 0

    pick = res.found[0]
    if len(res.found) > 1:
        raw = input(f"\n用哪一份？[1-{len(res.found)}，回车=1] ").strip()
        if raw.isdigit() and 1 <= int(raw) <= len(res.found):
            pick = res.found[int(raw) - 1]
    return install(args.account, pick.cookies, args.proxy)


if __name__ == "__main__":
    sys.exit(main())
