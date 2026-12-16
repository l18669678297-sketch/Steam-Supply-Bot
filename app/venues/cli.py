"""平台 API 绑定命令行.

    python -m app.venues.cli list
    python -m app.venues.cli bind buff
    python -m app.venues.cli bind buff --app-key K --app-secret S   (不推荐, 会进 history)
    python -m app.venues.cli bind buff --from-env                   (推荐, CI/自动化)
    python -m app.venues.cli test buff
    python -m app.venues.cli test --all
    python -m app.venues.cli unbind buff
    python -m app.venues.cli price "AK-47 | Redline (Field-Tested)"
    python -m app.venues.cli sign buff --app-key K --app-secret S   (只看签名串长什么样)
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from app.core.money import to_dec  # noqa: E402
from app.venues import registry  # noqa: E402
from app.venues.base import Cred  # noqa: E402


def _dump(o) -> str:
    return json.dumps(o, ensure_ascii=False, indent=2, default=str)


def cmd_list(args) -> int:
    venues = registry.list_venues()
    print(f"{'平台':<14} {'状态':<8} {'base_url':<42} 已填字段")
    print("-" * 100)
    for v in venues:
        st = "已绑定" if v["bound"] else ("部分" if v["bound_fields"] else "未绑定")
        print(f"{v['name']:<14} {st:<8} {(v['base_url'] or '-'):<42} "
              f"{','.join(v['bound_fields']) or '-'}")
    print()
    print("提示: BUFF/悠悠/C5/IGXE 都需要开放平台资质（企业或个人开发者审核），")
    print("      没有的话可以用菜单里的 custom 平台接任何自建供货接口。")
    return 0


def cmd_bind(args) -> int:
    v = registry.get_adapter(args.venue)
    if v is None:
        print(f"未知平台: {args.venue}. 可用: {', '.join(registry.REGISTRY)}")
        return 2

    print(f"\n=== 绑定 {v.name} ===")
    if v.docs:
        print(f"文档: {v.docs}")
    print()

    values: dict[str, str] = {}
    if args.from_env:
        pref = f"VENUE_{v.ven.upper()}_"
        for f in v.fields:
            env_key = pref + f.key.upper()
            val = os.environ.get(env_key, "")
            if val:
                values[f.key] = val.strip()
            elif f.required:
                print(f"  ✗ 环境变量未设置: {env_key}")
        if v.missing_fields(Cred(v.ven, values)):
            print(f"\n需要设置: " + ", ".join(
                pref + f.key.upper() for f in v.fields if f.required))
            return 2
        for k in values:
            print(f"  ✓ {k} (来自环境变量)")
    else:
        if args.app_key:
            values["app_key"] = args.app_key
        if args.app_secret:
            values["app_secret"] = args.app_secret
        for f in v.fields:
            if f.key in values:
                print(f"  ✓ {f.key} (命令行参数)")
                continue
            if not f.required:
                ans = input(f"{f.label} [可留空] ({f.placeholder}): ").strip()
                if ans:
                    values[f.key] = ans
                continue
            print(f"\n{f.label} — {f.hint or f.placeholder}")
            while True:
                ans = input(f"{f.key}> ").strip()
                if not ans:
                    print("  必填，不能留空")
                    continue
                values[f.key] = ans
                print(f"  ✓ 已接受 ({len(ans)} 字符)")
                break

    res = registry.save_creds(v.ven, values)
    print(f"\n{res['message']}")
    if not res.get("ok"):
        return 1

    print("\n正在测试连通性…")
    result = asyncio.run(registry.test_venue(v.ven, args.timeout))
    print(f"  {'✓' if result.ok else '✗'} [{result.stage}] {result.message}")
    if result.http_status:
        print(f"    HTTP {result.http_status} · {result.latency_ms} ms")
    if result.detail:
        print(f"    {_dump(result.detail)}")
    if not result.ok and result.stage == "sign":
        print("\n  签名不匹配的处理办法：")
        print(f"   1. 打开 {v.docs}")
        print("   2. 找到 sign 的拼接规则（字段顺序、是否含 body、MD5 还是 HMAC）")
        print(f"   3. 改 app/venues/adapters.py 里 {v.name} 的 SignSpec")
        print(f"   4. 重跑 python -m app.venues.cli test {v.ven}")
    return 0 if result.ok else 1


def cmd_test(args) -> int:
    venues = ([args.venue] if args.venue else
              [v.ven for v in registry.list_venues() if v["bound"]])
    if not venues:
        print("没有已绑定的平台。先跑: python -m app.venues.cli bind buff")
        return 2
    rc = 0
    for ven in venues:
        res = asyncio.run(registry.test_venue(ven, args.timeout))
        flag = "✓" if res.ok else "✗"
        print(f"{flag} {ven:<10} [{res.stage:<10}] {res.message}"
              f"{f'  ({res.latency_ms}ms)' if res.latency_ms else ''}")
        if not res.ok:
            rc = 1
    return rc


def cmd_unbind(args) -> int:
    res = registry.delete_creds(args.venue)
    print(res["message"])
    return 0 if res.get("ok") else 1


def cmd_price(args) -> int:
    names = args.names
    print(f"查询 {len(names)} 个标的…\n")
    per = asyncio.run(registry.fetch_all_prices(names, timeout=args.timeout))
    if not per:
        print("没有已绑定且可用的平台。先跑: python -m app.venues.cli bind buff")
        return 2
    for ven, prices in per.items():
        print(f"[{ven}] {len(prices)} 个价格")
        for n, p in list(prices.items())[:20]:
            print(f"   {n[:52]:<54} {float(p):>10.2f}")
    best = asyncio.run(registry.best_third_party_prices(names, timeout=args.timeout))
    if best:
        print("\n跨平台最低价:")
        for n, p in best.items():
            print(f"   {n[:52]:<54} {float(p):>10.2f}")
    return 0


def cmd_sign(args) -> int:
    """把签名过程摊开给用户看, 方便对着文档校准."""
    v = registry.get_adapter(args.venue)
    if v is None:
        print(f"未知平台: {args.venue}")
        return 2
    cred = Cred(args.venue, {"app_key": args.app_key or "DEMO_KEY",
                             "app_secret": args.app_secret or "DEMO_SECRET"})
    query, headers, body = v._signed(cred, "GET", v.test_path, {"demo": "1"})
    print(f"平台       : {v.name}")
    print(f"test_path  : {v.test_path}")
    print(f"算法       : {v.sign.algo}  {'(大写)' if v.sign.upper else ''}")
    print(f"拼接模板   : {v.sign.template}")
    print(f"签名位置   : {v.sign.position} → {v.sign.param_name}")
    print(f"\n实际查询串 :")
    for k, val in query.items():
        print(f"   {k} = {val}")
    print(f"\n实际请求头 :")
    for k, val in headers.items():
        print(f"   {k}: {val}")
    if body:
        print(f"\n实际 body  : {body}")
    print("\n对照平台文档核对上面的字段名和拼接顺序。")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser("venues", description="第三方平台 API 绑定与测试")
    sub = p.add_subparsers(dest="cmd", required=True)

    q = sub.add_parser("list", help="列出所有平台与绑定状态")
    q.set_defaults(func=cmd_list)

    q = sub.add_parser("bind", help="绑定某个平台的凭证")
    q.add_argument("venue", choices=list(registry.REGISTRY))
    q.add_argument("--app-key", default=None)
    q.add_argument("--app-secret", default=None)
    q.add_argument("--from-env", action="store_true",
                   help="从 VENUE_<VEN>_<FIELD> 环境变量读，不进命令 history")
    q.add_argument("--timeout", type=float, default=15.0)
    q.set_defaults(func=cmd_bind)

    q = sub.add_parser("test", help="测试连通性")
    q.add_argument("venue", nargs="?", default=None)
    q.add_argument("--timeout", type=float, default=15.0)
    q.set_defaults(func=cmd_test)

    q = sub.add_parser("unbind", help="删除凭证")
    q.add_argument("venue", choices=list(registry.REGISTRY))
    q.set_defaults(func=cmd_unbind)

    q = sub.add_parser("price", help="拉跨平台价格")
    q.add_argument("names", nargs="+")
    q.add_argument("--timeout", type=float, default=15.0)
    q.set_defaults(func=cmd_price)

    q = sub.add_parser("sign", help="打印签名构造过程（校准用）")
    q.add_argument("venue", choices=list(registry.REGISTRY))
    q.add_argument("--app-key", default=None)
    q.add_argument("--app-secret", default=None)
    q.set_defaults(func=cmd_sign)

    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
