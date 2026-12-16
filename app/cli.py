"""命令行入口.

  python -m app.cli init                         建表
  python -m app.cli collect --mode sync --days 75 --step 30
  python -m app.cli collect --mode steam --rounds 3 --targets 15
  python -m app.cli backtest --days 75 --step-hours 6 --sweep
  python -m app.cli select --capital 5000 --daily-rate 0.0005
  python -m app.cli run --capital 5000           执行层 (默认 DRY_RUN)
  python -m app.cli state                        库存状态机
  python -m app.cli serve --port 8800            看板
"""
from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import sys
from decimal import Decimal
from pathlib import Path

from app.config import BASE_DIR, DATA_DIR, Settings, reload_settings, settings
from app.core.logging import get_logger, setup_logging
from app.core.money import D, to_dec, yuan
from app.core.timeutil import epoch, utcnow

log = get_logger("cli")


def _dump(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2, default=str)


def _out_file(name: str) -> Path:
    p = BASE_DIR / "data" / name
    return p


def _write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2, default=str), "utf-8")


# ══════════════════════════════════════════════════════════
# init
# ══════════════════════════════════════════════════════════
async def cmd_init(args) -> int:
    from app.db.base import DB
    from app.db.repo import CapitalRepo
    from app.risk.fingerprint import FingerprintRegistry, save_template

    await DB.init_schema(create_partitions_days=args.days)
    envs = FingerprintRegistry.load()
    async with DB.session() as s:
        for env in envs.all():
            await CapitalRepo.init_pool(s, "cash", env.account, settings.CAPITAL_CASH)
            await CapitalRepo.init_pool(s, "wallet", env.account, settings.CAPITAL_WALLET)
        await s.commit()
    tpl = save_template(BASE_DIR / "accounts.example.json")
    print(_dump({
        "schema": "ready",
        "db": settings.DB_URL.split("://")[0],
        "accounts": envs.names(),
        "capital_cash": float(settings.CAPITAL_CASH),
        "capital_wallet": float(settings.CAPITAL_WALLET),
        "accounts_template": str(tpl),
        "dry_run": settings.DRY_RUN,
    }))
    await DB.close()
    return 0


# ══════════════════════════════════════════════════════════
# collect
# ══════════════════════════════════════════════════════════
async def cmd_collect(args) -> int:
    from app.collect.collector import DEFAULT_TARGETS, SteamCollector, SyntheticCollector
    from app.db.base import DB
    from app.db.repo import TickRepo

    await DB.init_schema()
    targets = DEFAULT_TARGETS[: args.targets] if args.targets else DEFAULT_TARGETS
    result: dict = {}
    async with DB.session() as s:
        if args.mode == "sync":
            result = await SyntheticCollector(seed=args.seed, step_min=args.step).run(
                s, targets, days=args.days, step_min=args.step)
        else:
            coll = SteamCollector()
            try:
                result = await coll.run(s, targets, rounds=args.rounds,
                                        interval_sec=args.interval)
            finally:
                await coll.aclose()
        result["ticks_total"] = await TickRepo.count(s)
        result["coverage"] = await TickRepo.coverage(s)
    print(_dump(result))
    await DB.close()
    return 0


# ══════════════════════════════════════════════════════════
# backtest
# ══════════════════════════════════════════════════════════
async def cmd_backtest(args) -> int:
    from app.db.base import DB
    from app.strategy.backtest import (
        BtConfig, backtest_from_db, regime_filter_effect, threshold_sweep,
    )
    from app.db.repo import TickRepo
    from app.strategy.indicators import build_series

    await DB.init_schema()
    end = epoch(utcnow())
    start = end - int(args.days * 86400)
    async with DB.session() as s:
        if not await TickRepo.count(s):
            print(_dump({"error": "no tick data — 先跑 collect"}))
            await DB.close()
            return 2
        cfg = BtConfig(
            step_hours=args.step_hours, hold_days=args.hold_days,
            discount=float(args.discount) if args.discount is not None else None,
            routes=tuple(args.routes.split(",")), start_ts=start, end_ts=end,
        )
        res = await backtest_from_db(s, cfg)
        out = res.as_dict()

        if args.sweep:
            keys = await TickRepo.distinct_items(s)
            smap = {}
            for k in keys:
                rows = await TickRepo.series(s, k)
                if len(rows) >= 30:
                    smap[k] = build_series(k, "steam_market", rows)
            out["sweep"] = threshold_sweep(smap, cfg)
            out["regime_effect"] = regime_filter_effect(smap, cfg)

    print(_dump(out["summary"]))
    if args.sweep:
        print("\n=== MIN_ROI 敏感性 ===")
        for row in out.get("sweep", []):
            print(f"min_roi={row['min_roi']:<5} trades={row['trades']:<5} "
                  f"win={row['win_rate']:<7} avg_roi={row['avg_roi']:<9} "
                  f"profit={row['total_profit']:<12}")
        ref = out.get("regime_effect") or {}
        if ref:
            print(f"\nregime 过滤: roi_lift={ref.get('roi_lift')} "
                  f"win_rate_lift={ref.get('win_rate_lift')} "
                  f"{ref.get('opportunity_cost')}")
    if args.save:
        p = _out_file("backtest.json")
        _write_json(p, out)
        print(f"\nsaved → {p}")
    await DB.close()
    return 0


# ══════════════════════════════════════════════════════════
# select
# ══════════════════════════════════════════════════════════
async def cmd_select(args) -> int:
    from app.db.base import DB
    from app.db.repo import DecisionRepo
    from app.finance.knapsack import build_candidates, concentration_check, select
    from app.strategy.signals import build_signals

    await DB.init_schema()
    cfg = settings
    if args.daily_rate is not None:
        cfg = settings.model_copy(update={"DAILY_RATE": to_dec(args.daily_rate)})
    if args.min_roi is not None:
        cfg = cfg.model_copy(update={"MIN_ROI": to_dec(args.min_roi)})

    capital = to_dec(args.capital)
    async with DB.session() as s:
        real_px: dict = {}
        if getattr(args, "use_venues", False):
            from app.strategy.signals import real_third_party_prices

            real_px = await real_third_party_prices(s)
            if real_px:
                print(f"[venues] 取到 {len(real_px)} 个真实第三方价")
            else:
                print("[venues] 没有已绑定且可用的平台，回落到折扣估算")
        sigs = await build_signals(
            s, cross_discount=float(args.discount if args.discount is not None
                                   else settings.BALANCE_DISCOUNT), cfg=cfg,
            daily_rate=to_dec(args.daily_rate) if args.daily_rate is not None else None,
            third_party_prices=real_px,
        )
        plans = [p for x in sigs for p in x.plans]
        sel_notes: list[str] = []
        cands = build_candidates(plans, capital, cfg, sel_notes)
        res = select(cands, capital, cfg)
        res.notes[:0] = sel_notes
        warns = concentration_check(res, cfg)

        # 决策留痕
        rows = []
        for p in plans:
            rows.append({
                "route": p.route.value, "item_key": p.item_key,
                "p_buy": p.p_buy, "p_sell": p.p_sell, "net_profit": p.net_profit,
                "roi": p.roi, "annualized": p.annualized, "regime": p.regime,
                "pct_rank": p.pct_rank, "z_score": p.z_score, "imbalance": p.imbalance,
                "selected": False, "reject_reason": p.reject_reason,
                "detail": {"note": "pre-selection"},
            })
        picked_keys = {p.item_key for p in res.picks}
        for r in rows:
            r["selected"] = r["item_key"] in picked_keys and r["reject_reason"] is None
        if rows:
            await DecisionRepo.add(s, rows)
            await s.commit()

        payload = res.as_dict()
        payload["warnings"] = warns
        payload["signals"] = [x.as_dict() for x in sigs if x.plans or x.blocked]
        payload["params"] = {
            "capital": float(capital),
            "daily_rate": float(to_dec(args.daily_rate or cfg.DAILY_RATE)),
            "hold_days": cfg.HOLD_DAYS,
            "min_roi": float(cfg.MIN_ROI),
            "min_annualized": float(cfg.MIN_ANNUALIZED),
            "balance_discount": float(to_dec(args.discount if args.discount is not None
                                               else settings.BALANCE_DISCOUNT)),
            "steam_fee": float(cfg.steam_sell_fee_rate),
            "platform_fee": float(cfg.PLATFORM_FEE),
        }

    print(f"\n=== 最优清单 (capital={float(capital):.2f}, "
          f"daily_rate={float(to_dec(args.daily_rate or cfg.DAILY_RATE))}) ===")
    if not res.picks:
        print("无候选达门槛 —— 这是正常结果: 扣完 15% 手续费 + 8 天计息后 4% 净利很难过")
    for p in res.picks:
        print(f"{p.item_key[:44]:46s} x{p.qty:<3d} cost={float(p.cost):>9.2f} "
              f"profit={float(p.profit):>8.2f} roi={float(p.plan.roi):>7.3f} "
              f"ann={float(p.plan.annualized):>8.2f} route={p.plan.route.value}")
    print(f"\ntotal_cost={float(res.total_cost):.2f} total_profit={float(res.total_profit):.2f} "
          f"roi={float(res.roi):.4f} positions={res.n_positions} "
          f"leftover={float(res.leftover):.2f}")
    if warns:
        print(f"WARN: {warns}")
    if args.save:
        p = _out_file("selection.json")
        _write_json(p, payload)
        print(f"saved → {p}")
    await DB.close()
    return 0 if res.picks else 1


# ══════════════════════════════════════════════════════════
# run (执行)
# ══════════════════════════════════════════════════════════
async def cmd_run(args) -> int:
    from app.db.base import DB
    from app.exec.engine import ExecutionEngine
    from app.finance.knapsack import build_candidates, select
    from app.risk.fingerprint import FingerprintRegistry
    from app.strategy.signals import build_signals

    await DB.init_schema()
    cfg = settings.model_copy(update={"DRY_RUN": not args.live})
    capital = to_dec(args.capital)
    reg = FingerprintRegistry.load(cfg=None)
    envs = reg.all()
    if args.account:
        envs = [e for e in envs if e.account == args.account]
    if not envs:
        print(_dump({"error": "no accounts"}))
        await DB.close()
        return 2

    async with DB.session() as s:
        # 资金池对齐: --capital 即本次投入的现金本金 (A 线起点)
        if getattr(args, "sync_capital", True):
            from app.db.repo import CapitalRepo

            for env in envs:
                await CapitalRepo.top_up(s, "cash", env.account, capital,
                                         ref="CLI_CAPITAL")
            await s.commit()

        sigs = await build_signals(s, cross_discount=float(args.discount if args.discount is not None
                                 else settings.BALANCE_DISCOUNT), cfg=cfg)
        plans = [p for x in sigs for p in x.plans]
        sel_notes: list[str] = []
        cands = build_candidates(plans, capital, cfg, sel_notes)
        sel = select(cands, capital, cfg)
        sel.notes[:0] = sel_notes

    eng = ExecutionEngine(s, envs, dry_run=not args.live, cfg=cfg,
                          run_tag=args.run_tag)
    try:
        await eng.open(validate=True)
        if not sel.picks:
            # 不下单也必须让用户知道为什么 —— 这是最常见的困惑点
            passing = [p for p in plans if p.passes]
            single_cap = yuan(capital * cfg.MAX_SINGLE_ITEM_PCT)
            diag = {
                "msg": "无达标标的, 不下单",
                "capital": float(capital),
                "dry_run": not args.live,
                "budget_after_buffer": float(sel.budget),
                "single_item_cap": float(single_cap),
                "passing_plans": len(passing),
                "notes": sel.notes,
            }
            if passing:
                cheapest = min(passing, key=lambda p: p.p_buy)
                diag["cheapest_passing"] = {
                    "item": cheapest.item_key, "route": cheapest.route.value,
                    "p_buy": float(cheapest.p_buy),
                    "roi": float(cheapest.roi),
                }
                if cheapest.p_buy > single_cap:
                    diag["hint"] = (
                        f"达标标的最便宜也要 {float(cheapest.p_buy):.2f}, "
                        f"但单品上限只有 {float(single_cap):.2f} "
                        f"({float(cfg.MAX_SINGLE_ITEM_PCT):.0%} × {float(capital):.0f})。"
                        f"提高 --capital 到 "
                        f"{float(cheapest.p_buy / cfg.MAX_SINGLE_ITEM_PCT):.0f} 以上, "
                        f"或放宽 .env 里 MAX_SINGLE_ITEM_PCT"
                    )
            else:
                diag["hint"] = ("当前时点没有标的通过 ROI/年化/流动性门槛 — "
                                "这是正常结果, 等下一个低价期")
            print(_dump(diag))
        else:
            await eng.batch_buy(sel)
        sold = []
        if args.sell:
            for env in envs:
                sold.extend(await eng.sell_available(env.account, max_items=args.max_sells))
    finally:
        await eng.close()

    report = eng.report.as_dict()
    report["selection"] = sel.as_dict()
    report["mode"] = "LIVE" if args.live else "DRY_RUN"
    print(_dump(report))
    if args.save:
        p = _out_file("exec_report.json")
        _write_json(p, report)
        print(f"saved → {p}")
    await DB.close()
    return 0


# ══════════════════════════════════════════════════════════
# state
# ══════════════════════════════════════════════════════════
async def cmd_state(args) -> int:
    from app.db.base import DB
    from app.db.repo import AssetRepo, CapitalRepo, OrderRepo
    from app.exec.state import tick

    await DB.init_schema()
    async with DB.session() as s:
        matured = await tick(s) if args.mature else 0
        summary = await AssetRepo.summary(s)
        pools = await CapitalRepo.snapshot(s)
        orders = await OrderRepo.recent(s, limit=15)
    print(_dump({
        "matured_now": matured, "assets": summary, "capital_pools": pools,
        "recent_orders": [
            {"coid": o["client_order_id"][:12], "side": o["side"], "item": o["item_key"][:38],
             "price_cents": o["price_cents"], "status": o["status"]}
            for o in orders
        ],
    }))
    await DB.close()
    return 0


# ══════════════════════════════════════════════════════════
# serve
# ══════════════════════════════════════════════════════════
def cmd_serve(args) -> int:
    """同步入口: uvicorn.run 自己会建事件循环, 不能再包一层 asyncio.run."""
    import uvicorn

    cfg = settings
    uvicorn.run("app.api.main:app", host=args.host or cfg.API_HOST,
                port=args.port or cfg.API_PORT, log_level=cfg.LOG_LEVEL.lower(),
                reload=False)
    return 0


# ══════════════════════════════════════════════════════════
# parser
# ══════════════════════════════════════════════════════════
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser("steam-supply-bot", description="Steam 饰品跨市场供货机器人")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)

    q = sub.add_parser("init", help="建表 + 初始化资金池")
    q.add_argument("--days", type=int, default=3)
    q.set_defaults(func=cmd_init)

    q = sub.add_parser("collect", help="采集行情")
    q.add_argument("--mode", choices=["sync", "steam"], default="sync")
    q.add_argument("--days", type=int, default=75)
    q.add_argument("--step", type=int, default=30, help="合成数据步长(分钟)")
    q.add_argument("--seed", type=int, default=11)
    q.add_argument("--rounds", type=int, default=1)
    q.add_argument("--interval", type=float, default=35.0)
    q.add_argument("--targets", type=int, default=0)
    q.set_defaults(func=cmd_collect)

    q = sub.add_parser("backtest", help="回测")
    q.add_argument("--days", type=int, default=75)
    q.add_argument("--step-hours", type=int, default=6)
    q.add_argument("--hold-days", type=int, default=None)
    q.add_argument("--discount", type=float, default=None)
    q.add_argument("--routes", default="A,B")
    q.add_argument("--sweep", action="store_true")
    q.add_argument("--save", action="store_true")
    q.set_defaults(func=cmd_backtest)

    q = sub.add_parser("select", help="选品")
    q.add_argument("--capital", type=float, default=5000.0)
    q.add_argument("--daily-rate", default=None)
    q.add_argument("--min-roi", default=None)
    q.add_argument("--discount", type=float, default=None)
    q.add_argument("--use-venues", action="store_true",
                   help="用已绑定的第三方平台 API 拉真实价（替代折扣估算）")
    q.add_argument("--save", action="store_true")
    q.set_defaults(func=cmd_select)

    q = sub.add_parser("run", help="执行 (默认 DRY_RUN)")
    q.add_argument("--capital", type=float, default=5000.0)
    q.add_argument("--daily-rate", default=None)
    q.add_argument("--discount", type=float, default=None)
    q.add_argument("--account", default=None)
    q.add_argument("--live", action="store_true", help="真实下单, 默认 false")
    q.add_argument("--sell", action="store_true", help="同时挂出 AVAILABLE 资产")
    q.add_argument("--max-sells", type=int, default=20)
    q.add_argument("--sync-capital", action="store_true", default=True,
                   help="把 cash 池对齐到 --capital (默认开启)")
    q.add_argument("--no-sync-capital", dest="sync_capital", action="store_false")
    q.add_argument("--run-tag", default=None,
                   help="幂等批次标签, 默认当天; 传值可开新批次")
    q.add_argument("--save", action="store_true")
    q.set_defaults(func=cmd_run)

    q = sub.add_parser("state", help="库存/资金/订单状态")
    q.add_argument("--mature", action="store_true")
    q.set_defaults(func=cmd_state)

    q = sub.add_parser("serve", help="启动看板")
    q.add_argument("--host", default=None)
    q.add_argument("--port", type=int, default=None)
    q.set_defaults(func=cmd_serve)

    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    setup_logging("DEBUG" if args.verbose else None)
    try:
        out = args.func(args)
        if inspect.isawaitable(out):
            return asyncio.run(out)
        return int(out or 0)
    except KeyboardInterrupt:
        return 130
    except Exception as e:
        log.exception("command failed")
        print(_dump({"error": f"{type(e).__name__}: {e}"}))
        return 1


if __name__ == "__main__":
    sys.exit(main())
