"""Web 任务的具体实现 —— 每个 runner 对应界面上的一个操作.

原则: 这里只做编排, 业务逻辑全部复用现有模块（app.cli 里那几个命令
是同一套代码的终端包装）。所以 Web 与终端行为一致，不会分叉。
"""
from __future__ import annotations

import asyncio
import json
import os
from decimal import Decimal
from pathlib import Path
from typing import Any

from app.config import BASE_DIR, settings
from app.core.logging import get_logger
from app.core.money import to_dec
from app.core.timeutil import epoch, utcnow
from app.db.base import DB
from app.db.repo import (
    AssetRepo, CapitalRepo, DecisionRepo, ItemRepo, OrderRepo, TickRepo,
)
from app.web.tasks import TaskManager

log = get_logger("web.runners")

MGR = TaskManager()
register = MGR.register


def _data_path(name: str) -> Path:
    p = BASE_DIR / "data" / name
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def _write_json(name: str, obj: Any) -> str:
    p = _data_path(name)
    p.write_text(json.dumps(obj, ensure_ascii=False, indent=2, default=str), "utf-8")
    return str(p)


# ══════════════════════════════════════════════════════════
# 初始化
# ══════════════════════════════════════════════════════════
@register("init", "初始化数据库", exclusive=True)
async def run_init(ctx) -> dict:
    from app.risk.fingerprint import FingerprintRegistry, save_template

    ctx.progress(0.1, "建立表结构与日分区…")
    await DB.init_schema(create_partitions_days=int(ctx.params.get("days", 3)))

    ctx.progress(0.5, "初始化资金池…")
    envs = FingerprintRegistry.load()
    async with DB.session() as s:
        for env in envs.all():
            await CapitalRepo.init_pool(s, "cash", env.account, settings.CAPITAL_CASH)
            await CapitalRepo.init_pool(s, "wallet", env.account, settings.CAPITAL_WALLET)
        await s.commit()

    ctx.progress(0.8, "生成账号模板…")
    tpl = save_template(BASE_DIR / "accounts.example.json")

    ctx.progress(1.0, "完成")
    return {
        "db": settings.DB_URL.split("://")[0],
        "accounts": envs.names(),
        "capital_cash": float(settings.CAPITAL_CASH),
        "capital_wallet": float(settings.CAPITAL_WALLET),
        "accounts_template": str(tpl),
        "dry_run": settings.DRY_RUN,
    }


# ══════════════════════════════════════════════════════════
# 采集
# ══════════════════════════════════════════════════════════
@register("collect_sync", "生成合成行情", exclusive=True)
async def run_collect_sync(ctx) -> dict:
    from app.collect.collector import DEFAULT_TARGETS, SyntheticCollector

    days = int(ctx.params.get("days", 75))
    step = int(ctx.params.get("step", 30))
    targets_n = int(ctx.params.get("targets", 0))
    seed = int(ctx.params.get("seed", 11))
    targets = DEFAULT_TARGETS[:targets_n] if targets_n else DEFAULT_TARGETS

    ctx.progress(0.05, f"生成 {days} 天 × {step} 分钟步长 × {len(targets)} 个标的")
    await DB.init_schema()

    sc = SyntheticCollector(seed=seed, step_min=step)
    end = utcnow()
    from datetime import timedelta
    start = end - timedelta(days=days)

    async with DB.session() as s:
        total = 0
        for i, (name, category) in enumerate(targets):
            ctx.check_cancel()
            item_key = ItemRepo.make_key(settings.STEAM_APPID, name)
            await ItemRepo.upsert(s, item_key=item_key, appid=settings.STEAM_APPID,
                                  market_hash_name=name, category=category)
            await s.commit()
            rows = sc.series(name, start, end, step_min=step)
            for j in range(0, len(rows), 400):
                ctx.check_cancel()
                await TickRepo.write_many(s, [r.as_dict() for r in rows[j:j + 400]])
                await s.commit()
            total += len(rows)
            pct = 0.05 + 0.9 * (i + 1) / len(targets)
            ctx.progress(pct, f"{name[:36]} · {len(rows)} 条")
        ticks = await TickRepo.count(s)

    ctx.progress(1.0, f"完成，共 {ticks:,} 条 tick")
    return {"written": total, "ticks_total": ticks, "days": days,
            "step": step, "items": len(targets),
            "note": "合成数据只用于验证代码路径，胜率不代表真实市场"}


@register("collect_steam", "采集真实行情", exclusive=True)
async def run_collect_steam(ctx) -> dict:
    from app.collect.collector import DEFAULT_TARGETS, SteamCollector

    rounds = int(ctx.params.get("rounds", 5))
    interval = float(ctx.params.get("interval", 35.0))
    targets_n = int(ctx.params.get("targets", 15))
    targets = DEFAULT_TARGETS[:targets_n] if targets_n else DEFAULT_TARGETS

    ctx.progress(0.02, f"启动采集：{rounds} 轮 × {len(targets)} 个标的")
    await DB.init_schema()

    coll = SteamCollector()
    written = failed = 0
    try:
        async with DB.session() as s:
            for i in range(rounds):
                ctx.check_cancel()
                ctx.progress(0.02 + 0.95 * i / rounds, f"第 {i + 1}/{rounds} 轮")
                ws, fs = await coll.collect_round(s, targets)
                written += ws
                failed += fs
                if i < rounds - 1:
                    # 分片 sleep，保证取消能在 1 秒内生效
                    for _ in range(int(interval)):
                        ctx.check_cancel()
                        await asyncio.sleep(1)
            ticks = await TickRepo.count(s)
    finally:
        await coll.aclose()

    ctx.progress(1.0, f"完成：写入 {written} 条，失败 {failed} 条")
    return {"written": written, "failed": failed, "ticks_total": ticks,
            "rounds": rounds}


# ══════════════════════════════════════════════════════════
# 回测
# ══════════════════════════════════════════════════════════
@register("backtest", "回测", exclusive=True)
async def run_backtest(ctx) -> dict:
    from app.strategy.backtest import (
        BtConfig, backtest_from_db, regime_filter_effect, threshold_sweep,
    )
    from app.strategy.indicators import build_series

    days = int(ctx.params.get("days", 75))
    step_hours = int(ctx.params.get("step_hours", 6))
    sweep = bool(ctx.params.get("sweep", True))
    discount = ctx.params.get("discount")

    ctx.progress(0.05, "加载行情…")
    await DB.init_schema()
    end = epoch(utcnow())
    start = end - days * 86400

    async with DB.session() as s:
        if not await TickRepo.count(s):
            raise RuntimeError("没有 tick 数据 —— 先跑采集")

        cfg = BtConfig(step_hours=step_hours, start_ts=start, end_ts=end,
                       discount=float(discount) if discount is not None else None)
        ctx.progress(0.2, f"回测 {days} 天，步长 {step_hours}h…")
        res = await backtest_from_db(s, cfg)
        out = res.as_dict()

        if sweep:
            ctx.progress(0.7, "阈值敏感性扫描…")
            keys = await TickRepo.distinct_items(s)
            smap = {}
            for k in keys:
                ctx.check_cancel()
                rows = await TickRepo.series(s, k)
                if len(rows) >= 30:
                    smap[k] = build_series(k, "steam_market", rows)
            out["sweep"] = threshold_sweep(smap, cfg)
            ctx.progress(0.9, "量化 regime 过滤效果…")
            out["regime_effect"] = regime_filter_effect(smap, cfg)

    path = _write_json("backtest.json", out)
    ctx.progress(1.0, "完成")
    return {"summary": out["summary"], "sweep": out.get("sweep", []),
            "regime_effect": out.get("regime_effect", {}),
            "per_item": out.get("per_item", {}),
            "equity": out.get("equity", [])[-200:],
            "saved_to": path}


# ══════════════════════════════════════════════════════════
# 选品
# ══════════════════════════════════════════════════════════
@register("select", "选品", exclusive=True)
async def run_select(ctx) -> dict:
    from app.finance.knapsack import build_candidates, concentration_check, select
    from app.strategy.signals import build_signals, real_third_party_prices

    capital = to_dec(ctx.params.get("capital", float(settings.CAPITAL_CASH)))
    daily_rate = ctx.params.get("daily_rate")
    discount = ctx.params.get("discount")
    use_venues = bool(ctx.params.get("use_venues", False))

    ctx.progress(0.1, "加载行情并计算 regime…")
    await DB.init_schema()

    cfg = settings
    if daily_rate is not None:
        cfg = cfg.model_copy(update={"DAILY_RATE": to_dec(daily_rate)})

    async with DB.session() as s:
        real_px: dict = {}
        if use_venues:
            ctx.progress(0.2, "拉取第三方平台真实价…")
            real_px = await real_third_party_prices(s)
            ctx.note(f"真实第三方价: {len(real_px)} 个标的" if real_px
                     else "没有已绑定平台，回落到折扣估算")

        ctx.progress(0.4, "生成信号…")
        sigs = await build_signals(
            s,
            cross_discount=float(discount) if discount is not None
            else float(settings.BALANCE_DISCOUNT),
            cfg=cfg,
            daily_rate=to_dec(daily_rate) if daily_rate is not None else None,
            third_party_prices=real_px,
        )
        plans = [p for x in sigs for p in x.plans]
        ctx.progress(0.75, f"{len(plans)} 个候选，跑背包…")
        notes: list[str] = []
        cands = build_candidates(plans, capital, cfg, notes)
        res = select(cands, capital, cfg)
        res.notes[:0] = notes
        warns = concentration_check(res, cfg)
        payload = res.as_dict()
        payload["warnings"] = warns

    _write_json("selection.json", payload)
    ctx.progress(1.0, f"选中 {len(res.picks)} 项")
    return {
        **payload,
        "signals_actionable": sum(1 for x in sigs if x.plans),
        "real_price_count": len(real_px),
        "params": {
            "capital": float(capital),
            "daily_rate": float(to_dec(daily_rate if daily_rate is not None
                                       else settings.DAILY_RATE)),
            "balance_discount": float(discount if discount is not None
                                      else settings.BALANCE_DISCOUNT),
            "steam_fee": float(settings.steam_sell_fee_rate),
        },
        "top_signals": [
            {"item_key": x.item_key, "regime": x.regime.regime.value,
             "pct_rank": x.regime.pct_rank, "z": x.regime.z,
             "imbalance": x.regime.imbalance,
             "best_roi": float(x.best_plan.roi) if x.best_plan else None,
             "best_profit": float(x.best_plan.net_profit) if x.best_plan else None}
            for x in sigs if x.plans
        ][:20],
    }


# ══════════════════════════════════════════════════════════
# 执行
# ══════════════════════════════════════════════════════════
@register("run", "执行下单", exclusive=True)
async def run_exec(ctx) -> dict:
    from app.exec.engine import ExecutionEngine
    from app.finance.knapsack import build_candidates, select
    from app.risk.fingerprint import FingerprintRegistry
    from app.strategy.signals import build_signals

    live = bool(ctx.params.get("live", False))
    capital = to_dec(ctx.params.get("capital", float(settings.CAPITAL_CASH)))
    account = ctx.params.get("account") or None
    sell = bool(ctx.params.get("sell", False))
    sync_capital = bool(ctx.params.get("sync_capital", True))
    run_tag = ctx.params.get("run_tag") or None

    cfg = settings.model_copy(update={"DRY_RUN": not live})
    mode = "LIVE 真实下单" if live else "DRY_RUN"
    ctx.progress(0.05, f"模式: {mode}")

    await DB.init_schema()
    reg = FingerprintRegistry.load()
    envs = reg.all()
    if account:
        envs = [e for e in envs if e.account == account]
    if not envs:
        raise RuntimeError("没有可用账号 —— 先在「账号」页绑定 Steam cookie")

    async with DB.session() as s:
        if sync_capital:
            for env in envs:
                await CapitalRepo.top_up(s, "cash", env.account, capital,
                                         ref="WEB_CAPITAL")
            await s.commit()

        ctx.progress(0.15, "计算信号与选品…")
        sigs = await build_signals(
            s, cross_discount=float(ctx.params.get("discount")
                                    if ctx.params.get("discount") is not None
                                    else settings.BALANCE_DISCOUNT), cfg=cfg)
        plans = [p for x in sigs for p in x.plans]
        notes: list[str] = []
        cands = build_candidates(plans, capital, cfg, notes)
        sel = select(cands, capital, cfg)
        sel.notes[:0] = notes

    eng = ExecutionEngine(s, envs, dry_run=not live, cfg=cfg, run_tag=run_tag)
    ctx.progress(0.25, "校验会话…")
    try:
        await eng.open(validate=True)
        if not sel.picks:
            diag = {"msg": "无达标标的，不下单", "notes": sel.notes}
            passing = [p for p in plans if p.passes]
            single_cap = capital * cfg.MAX_SINGLE_ITEM_PCT
            if passing:
                cheapest = min(passing, key=lambda p: p.p_buy)
                diag["cheapest"] = {"item": cheapest.item_key,
                                    "p_buy": float(cheapest.p_buy)}
                if cheapest.p_buy > single_cap:
                    diag["hint"] = (
                        f"最便宜的达标标的要 {float(cheapest.p_buy):.2f}，"
                        f"但单品上限只有 {float(single_cap):.2f}"
                        f"（{float(cfg.MAX_SINGLE_ITEM_PCT):.0%} × "
                        f"{float(capital):.0f}）。提高本金或放宽单品上限"
                    )
            ctx.note(diag.get("hint") or diag["msg"])
        else:
            total = len(sel.picks)
            for i, pick in enumerate(sel.picks):
                ctx.check_cancel()
                ctx.progress(0.25 + 0.6 * i / total,
                             f"[{i + 1}/{total}] {pick.item_key[:40]}")
                await eng.execute_pick(pick)
        sold = []
        if sell:
            ctx.progress(0.9, "挂出可用资产…")
            for env in envs:
                sold.extend(await eng.sell_available(env.account,
                                                     max_items=int(ctx.params.get(
                                                         "max_sells", 20))))
    finally:
        await eng.close()

    report = eng.report.as_dict()
    report["selection"] = sel.as_dict()
    report["mode"] = "LIVE" if live else "DRY_RUN"
    _write_json("exec_report.json", report)
    ctx.progress(1.0, f"{mode} 完成：成交 {report['buys_ok']} 笔")
    return report


# ══════════════════════════════════════════════════════════
# 账号
# ══════════════════════════════════════════════════════════
@register("account_bind", "绑定 Steam 账号", exclusive=False)
async def run_account_bind(ctx) -> dict:
    import keyring

    from app.core.cookies import COOKIE_KEYS, check_cookie, verify

    account = (ctx.params.get("account") or "acc1").strip()
    raw_cookies: dict[str, str] = ctx.params.get("cookies") or {}
    proxy = ctx.params.get("proxy") or None
    force = bool(ctx.params.get("force", False))
    skip_verify = bool(ctx.params.get("skip_verify", False))

    ctx.progress(0.1, "清洗并校验 cookie 格式…")
    values: dict[str, str] = {}
    for name in COOKIE_KEYS:
        raw = raw_cookies.get(name, "")
        v, err = check_cookie(name, raw, force=force)
        if err:
            raise RuntimeError(f"{name}: {err}")
        values[name] = v
        ctx.note(f"{name} 已接受（{len(v)} 字符）")

    info: dict = {}
    if skip_verify:
        ctx.progress(0.6, "跳过在线验证")
    else:
        ctx.progress(0.4, "向 Steam 发真实请求验证…")
        vr = await verify(values, proxy)
        info = vr.as_dict()
        if not vr.ok:
            # 区分「网络不通」和「cookie 真的无效」：
            #   * 网络不通（ConnectError / 超时 / 代理错）→ 仍然保存。
            #     cookie 是浏览器给的，本来就是真的；用户开好加速器再校验即可。
            #   * 明确的鉴权失败（页面是登录页 / 无钱包信息）→ 不保存，否则
            #     会把一份废 cookie 写进去，之后每次都要人工清理。
            reason = vr.reason or ""
            network_like = (
                vr.stage in ("http", "proxy", "dns", "tls")
                or "Connect" in reason
                or "超时" in reason
                or "不通" in reason
                or "代理" in reason
            )
            if not network_like:
                raise RuntimeError(f"验证失败: {reason}")

            ctx.note(f"⚠ 网络到 Steam 不通，无法验证（{reason}）")
            ctx.note("cookie 先存下来 —— 等开了加速器/代理再点「校验全部」确认")

            for k in COOKIE_KEYS:
                if values.get(k):
                    keyring.set_password(settings.KEYRING_SERVICE,
                                         f"{account}:{k}", values[k])
            from app.risk.fingerprint import upsert_account_entry as _upsert

            entry = _upsert(account, proxy, note="cookie 已保存（待验证）")
            ctx.progress(1.0, "已保存（待验证）")
            return {
                "account": account, "verified": False, "saved": True,
                "reason": reason,
                "wallet": None, "currency": None, "currency_label": None,
                "steamid": None, "proxy_id": entry.get("proxy_id"),
                "currency_mismatch": False,
                "expected_currency": settings.STEAM_CURRENCY,
                "hint": "网络到 steamcommunity.com 不通，cookie 已存。"
                        "开加速器/代理后点「校验全部」即可确认。",
            }
        ctx.note(f"验证通过 · 余额 {vr.wallet:.2f} · "
                 f"币种 {info.get('currency_label')}")
        # sessionid 是 session cookie —— 浏览器一关就没了。
        # 但市场页里的 g_sessionID 一直在，用它把 sessionid 补回来，
        # 否则交易接口（sellitem / buyitem）会因为缺 CSRF token 被拒。
        if not values.get("sessionid") and vr.sessionid:
            values["sessionid"] = vr.sessionid
            ctx.note(f"sessionid 缺失 → 已从市场页 g_sessionID 补回"
                     f"（{len(vr.sessionid)} 字符）")
        elif not values.get("sessionid"):
            ctx.note("⚠ 没拿到 sessionid，交易接口会缺 CSRF token；"
                     "建议从 Network 面板复制整段 Cookie 头重绑一次")

    # sessionid 是 session cookie，浏览器关掉就没了；用页面里的 g_sessionID 补回来
    if not values.get("sessionid") and info.get("sessionid_recovered"):
        sid = None
        try:
            from app.core.cookies import verify as _v

            # verify 已经跑过，这里直接用它的结果
            sid = locals().get("vr").sessionid if "vr" in dir() else None
        except Exception:
            sid = None
        if sid:
            values["sessionid"] = sid
            ctx.note(f"sessionid 缺失 → 已从市场页 g_sessionID 补回（{len(sid)} 字符）")

    ctx.progress(0.8, "写入 Windows 凭据管理器…")
    for name, v in values.items():
        keyring.set_password(settings.KEYRING_SERVICE, f"{account}:{name}", v)

    from app.risk.fingerprint import upsert_account_entry

    entry = upsert_account_entry(account, proxy,
                                 note="cookie 存于 Windows 凭据管理器")
    ctx.progress(1.0, "绑定完成")
    return {
        "account": account, "verified": info.get("ok", False),
        "wallet": info.get("wallet"), "currency": info.get("currency"),
        "currency_label": info.get("currency_label"),
        "steamid": info.get("steamid"), "proxy_id": entry.get("proxy_id"),
        "currency_mismatch": bool(info.get("currency")
                                  and int(info["currency"]) != settings.STEAM_CURRENCY),
        "expected_currency": settings.STEAM_CURRENCY,
    }


@register("account_check", "校验账号", exclusive=False)
async def run_account_check(ctx) -> dict:
    import keyring

    from app.core.cookies import COOKIE_KEYS, verify
    from app.risk.fingerprint import FingerprintRegistry

    reg = FingerprintRegistry.load()
    accounts = [ctx.params["account"]] if ctx.params.get("account") \
        else reg.names()
    results = []
    for i, acc in enumerate(accounts):
        ctx.check_cancel()
        ctx.progress(0.1 + 0.85 * i / max(1, len(accounts)), f"校验 {acc}")
        cookies = {}
        for k in COOKIE_KEYS:
            try:
                v = keyring.get_password(settings.KEYRING_SERVICE, f"{acc}:{k}")
            except Exception:
                v = None
            if v:
                cookies[k] = v
        missing = [k for k in COOKIE_KEYS if k not in cookies]
        if missing:
            results.append({"account": acc, "ok": False, "stage": "keyring",
                            "reason": f"凭据管理器缺少: {missing}"})
            continue
        env = reg.get(acc)
        vr = await verify(cookies, getattr(env, "proxy_url", None) if env else None)
        results.append({"account": acc, **vr.as_dict()})
    ctx.progress(1.0, "完成")
    return {"accounts": results,
            "ok_count": sum(1 for r in results if r.get("ok"))}


# ══════════════════════════════════════════════════════════
# 工具任务
# ══════════════════════════════════════════════════════════
@register("mature_assets", "推进资产状态机", exclusive=False)
async def run_mature(ctx) -> dict:
    from app.exec.state import tick

    ctx.progress(0.3, "把冷却到期的资产推到 AVAILABLE…")
    async with DB.session() as s:
        n = await tick(s)
        summary = await AssetRepo.summary(s)
    ctx.progress(1.0, f"推进 {n} 个")
    return {"matured": n, "assets": summary}


__all__ = [
    "run_init", "run_collect_sync", "run_collect_steam", "run_backtest",
    "run_select", "run_exec", "run_account_bind", "run_account_check",
    "run_mature",
]


@register("account_import_browser", "从浏览器导入账号", exclusive=False)
async def run_account_import_browser(ctx) -> dict:
    """从本机 Chrome / Edge 直接读 cookie —— 省掉手工复制.

    浏览器运行时 Cookies 文件被独占锁，所以先扫一遍；扫不到就按
    wait_seconds 等用户关浏览器（前端会显示倒计时）。
    """
    from app.core.browser_import import COOKIE_KEYS, diag_hint, scan
    from app.core.cookies import verify

    account = (ctx.params.get("account") or "acc1").strip()
    proxy = ctx.params.get("proxy") or None
    wait_s = int(ctx.params.get("wait_seconds", 0))
    write = bool(ctx.params.get("write", True))
    which = ctx.params.get("pick")          # "Chrome / Default" 或索引

    ctx.progress(0.1, "扫描本机浏览器…")

    def on_wait(elapsed: int, names: list[str]) -> None:
        ctx.progress(min(0.75, 0.15 + 0.01 * elapsed),
                     f"等待 {'/'.join(names)} 关闭…已等 {elapsed}s")

    import asyncio

    res = await asyncio.get_event_loop().run_in_executor(
        None, lambda: scan(wait_seconds=wait_s, on_wait=on_wait))

    if not res.found:
        raise RuntimeError(diag_hint(res))

    chosen = res.found[0]
    if which:
        for f in res.found:
            if which in (f.label(), f.browser, f.profile):
                chosen = f
                break

    ctx.note(f"用 {chosen.label()} 的 cookie")

    ctx.progress(0.8, "向 Steam 验证 cookie…")
    vr = await verify({k: chosen.cookies.get(k, "") for k in COOKIE_KEYS}, proxy)
    if not vr.ok:
        raise RuntimeError(f"cookie 无效: {vr.reason}")

    info = vr.as_dict()
    ctx.note(f"验证通过 · 余额 {vr.wallet:.2f} · {info.get('currency_label')}")

    if write:
        import keyring

        for k in COOKIE_KEYS:
            keyring.set_password(settings.KEYRING_SERVICE, f"{account}:{k}",
                                 chosen.cookies[k])
        from app.risk.fingerprint import upsert_account_entry

        entry = upsert_account_entry(account, proxy,
                                     note="cookie 由浏览器自动导入")
        ctx.note(f"已写入凭据管理器: {account}")

    ctx.progress(1.0, "完成")
    return {
        "account": account, "source": chosen.label(),
        "written": write,
        "verified": True, "wallet": info.get("wallet"),
        "currency": info.get("currency"),
        "currency_label": info.get("currency_label"),
        "steamid": info.get("steamid"),
        "currency_mismatch": bool(info.get("currency")
                                  and int(info["currency"]) != settings.STEAM_CURRENCY),
        "expected_currency": settings.STEAM_CURRENCY,
        "candidates": [f.label() for f in res.found],
        "blocked": [{"label": b.label(), "warning": b.warning[:200]}
                    for b in res.blocked],
    }


@register("browser_scan", "扫描浏览器 cookie", exclusive=False)
async def run_browser_scan(ctx) -> dict:
    """只看能扫到什么，不写任何东西."""
    import asyncio

    from app.core.browser_import import diag_hint, scan

    ctx.progress(0.2, "扫描本机浏览器…")
    res = await asyncio.get_event_loop().run_in_executor(None, scan)
    ctx.progress(1.0, diag_hint(res))
    return {**res.as_dict(), "hint": diag_hint(res)}


# ══════════════════════════════════════════════════════════
# 库存 / 余额同步（后端侧，走 httpx）
# ══════════════════════════════════════════════════════════
# (appid, contextid, 显示名) —— 有物品的才会进结果
INV_TARGETS: list[tuple[int, str, str]] = [
    (730, "2", "Counter-Strike 2"),
    (753, "6", "Steam 物品"),
    (570, "2", "Dota 2"),
    (440, "2", "Team Fortress 2"),
    (322330, "1", "饥荒联机版"),      # 实测 context=1（不是常见的 2）
    (252490, "2", "Rust"),
    (304930, "2", "Unturned"),
]

# context 不是统一的：多数游戏是 2，饥荒是 1，Steam 物品是 6。
# 默认 context 读到 0 件时，依次换这些再试。
CONTEXT_FALLBACK: tuple[str, ...] = ("2", "1", "6", "3")
def _steamid_from_loginsecure(value: str) -> str | None:
    """steamLoginSecure 的开头就是 17 位 SteamID64."""
    import re

    if not value:
        return None
    m = re.match(r"^(\d{17})", value.strip())
    return m.group(1) if m else None


async def _fetch_json(client, url: str, referer: str) -> tuple[dict | None, str]:
    try:
        r = await client.get(url, headers={
            "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                           "AppleWebKit/537.36 (KHTML, like Gecko) "
                           "Chrome/158.0.0.0 Safari/537.36"),
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Referer": referer,
            "X-Requested-With": "XMLHttpRequest",
        })
    except Exception as e:  # noqa: BLE001
        return None, f"{type(e).__name__}: {e}"
    if r.status_code != 200:
        return None, f"HTTP {r.status_code}"
    try:
        return r.json(), ""
    except Exception:
        return None, "返回不是 JSON（可能被重定向到登录页）"


@register("inventory_sync", "同步余额与库存", exclusive=True)
async def run_inventory_sync(ctx) -> dict:
    """同步钱包余额与 CS2 库存.

    两条数据走**不同的域**，所以要分开处理：

    * 余额  → store.steampowered.com/account/  （商店域，通常可访问）
    * 库存  → steamcommunity.com/inventory/    （社区域，常被 SNI 阻断）

    任一成功都落库，不因为另一条失败而整体失败。
    """
    import re

    import keyring

    import httpx

    from app.core.cookies import COOKIE_KEYS
    from app.db.repo import SnapshotRepo

    account = (ctx.params.get("account") or "acc1").strip()
    appid = int(ctx.params.get("appid", 730))
    context = str(ctx.params.get("context", 2))
    UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36")

    ctx.progress(0.05, "读取本地 cookie…")
    cookies = {}
    for k in COOKIE_KEYS:
        v = keyring.get_password(settings.KEYRING_SERVICE, f"{account}:{k}")
        if v:
            cookies[k] = v
    if not cookies.get("steamLoginSecure"):
        raise RuntimeError(f"账号 {account} 没有 cookie —— 先在扩展里绑定")

    steamid = _steamid_from_loginsecure(cookies["steamLoginSecure"])
    if not steamid:
        raise RuntimeError("无法从 steamLoginSecure 提取 SteamID64")
    ctx.note(f"SteamID: {steamid}")

    # cookie 过期是"HTTP 200 + 空 body"，很容易被误判成没有库存，
    # 所以先查 JWT 的有效期，过期就直接说清楚。
    from app.core.cookies import cookie_status

    cst = cookie_status(cookies["steamLoginSecure"])
    ctx.note(f"cookie 状态: {cst['human']}")
    if cst.get("expired"):
        raise RuntimeError(
            f"cookie 已过期（{cst['human']}）。Steam 对过期 cookie 返回的是 "
            "HTTP 200 + 空响应，看起来像『没有库存』。"
            "请在浏览器打开 Steam 后，点扩展的「绑定到供货机器人」重新同步 cookie。")

    wallet = None
    currency = None
    account_name = None
    wallet_err = ""

    # ── 余额：走商店域账户页 ──
    ctx.progress(0.2, "读取钱包余额（商店账户页）…")
    try:
        async with httpx.AsyncClient(timeout=20, follow_redirects=True) as c:
            for k, v in cookies.items():
                c.cookies.set(k, v, domain=".store.steampowered.com")
            r = await c.get("https://store.steampowered.com/account/?l=schinese",
                            headers={"User-Agent": UA})
            html = r.text or ""
        # 实测 HTML：<div class="accountData price"><a href="...">¥ 0.00</a></div>
        m = (re.search(r'accountData price">.*?[\u00a5\uffe5]\s*([\d,]+(?:\.\d{1,2})?)', html, re.S)
             or re.search(r'[\u00a5\uffe5]\s*([\d,]+\.\d{2})', html))
        if m:
            wallet = float(m.group(1).replace(",", ""))
            currency = 23
            ctx.note(f"余额 {wallet:.2f}（商店账户页）")
        else:
            wallet_err = "账户页里没匹配到余额"
            ctx.note("⚠ " + wallet_err)
        m2 = re.search(r'account_name[^>]*>\s*([^<]{2,40}?)\s*<', html)
        if m2:
            account_name = m2.group(1).strip()
            ctx.note(f"账号名: {account_name}")
    except Exception as e:  # noqa: BLE001
        wallet_err = f"{type(e).__name__}: {str(e)[:80]}"
        ctx.note(f"⚠ 读余额失败：{wallet_err}")

    # ── 库存：按游戏逐个读，有物品的保留 ──
    ctx.progress(0.5, "读取库存（社区域，多游戏）…")
    import asyncio as _asyncio

    inventories: dict[str, dict] = {}
    tries: list[dict] = []
    inv_err = ""

    # 若显式指定了 appid，只读那一个；否则扫 INV_TARGETS
    targets = INV_TARGETS
    if ctx.params.get("appid"):
        only = int(ctx.params["appid"])
        ctx_only = str(ctx.params.get("context", "2"))
        targets = [(only, ctx_only, dict(
            (a, n) for a, c, n in INV_TARGETS).get(only, f"App {only}"))]

    async with httpx.AsyncClient(timeout=20, follow_redirects=True,
                                 proxy=settings.EGRESS_PROXY or None) as c:
        for k, v in cookies.items():
            c.cookies.set(k, v, domain=".steamcommunity.com")

        for appid_i, default_ctx, label in targets:
            # 候选顺序：先默认 context，再补其他常见值
            ctx_chain = [default_ctx] + [c for c in CONTEXT_FALLBACK if c != default_ctx]
            context_i = default_ctx
            url = ""
            got_j = None
            for context_i in ctx_chain:
                url = (f"https://steamcommunity.com/profiles/{steamid}/inventory/json/"
                       f"{appid_i}/{context_i}/?l=schinese")
                try:
                    r = await c.get(url, headers={
                        "User-Agent": UA,
                        "Accept": "application/json, text/plain, */*",
                        "Referer": f"https://steamcommunity.com/profiles/{steamid}/inventory",
                        "X-Requested-With": "XMLHttpRequest",
                    })
                except Exception as e:  # noqa: BLE001
                    tries.append({"appid": appid_i, "context": context_i,
                                  "error": f"{type(e).__name__}: {str(e)[:50]}"})
                    await _asyncio.sleep(0.8)
                    break

                tries.append({"appid": appid_i, "context": context_i,
                              "status": r.status_code, "len": len(r.text)})
                if r.status_code == 429:
                    ctx.note(f"⚠ {label}: 被限流（429），跳过")
                    await _asyncio.sleep(3)
                    break
                if r.status_code == 200 and len(r.text) < 10:
                    ctx.note(f"⚠ {label}(ctx{context_i}): HTTP 200 但响应为空 —— cookie 失效特征")
                    await _asyncio.sleep(0.6)
                    continue
                if r.status_code != 200:
                    await _asyncio.sleep(0.6)
                    continue
                try:
                    jj = r.json()
                except Exception:
                    tries[-1]["note"] = "非 JSON"
                    await _asyncio.sleep(0.6)
                    continue

                n_items = len(jj.get("rgInventory") or jj.get("assets") or {})
                tries[-1]["success"] = jj.get("success")
                tries[-1]["items"] = n_items
                if jj.get("success") in (1, True) and n_items > 0:
                    got_j = jj
                    break
                await _asyncio.sleep(0.6)   # 这个 context 空，换下一个

            if got_j is None:
                await _asyncio.sleep(0.6)
                continue
            j = got_j

            one = _normalize_inv(j, "json")
            inventories[str(appid_i)] = {
                "appid": appid_i,
                "context": context_i,
                "name": label,
                "count": one["count"],
                "tradable": one["tradable"],
                "marketable": one["marketable"],
                "cats": one["cats"],
                "items": one["items"],
            }
            ctx.note(f"{label}: {one['count']} 件（可交易 {one['tradable']}）")
            await _asyncio.sleep(1.2)      # 别把 Steam 惹急了

    # 汇总
    inv = None
    if inventories:
        all_items: list[dict] = []
        for v in inventories.values():
            for it in v["items"]:
                it2 = dict(it)
                it2["appid"] = v["appid"]
                it2["game"] = v["name"]
                all_items.append(it2)
        tot = sum(v["count"] for v in inventories.values())
        tr = sum(v["tradable"] for v in inventories.values())
        mk = sum(v["marketable"] for v in inventories.values())
        cats: dict[str, int] = {}
        for v in inventories.values():
            for kk, vv in v["cats"].items():
                cats[kk] = cats.get(kk, 0) + vv
        inv = {"count": tot, "tradable": tr, "marketable": mk,
               "items": all_items, "cats": cats}

    if not inv:
        inv_err = "所有游戏都没读到库存：" + "; ".join(
            f"{t.get('appid')}={('HTTP ' + str(t['status'])) if t.get('status') else t.get('error', '?')}"
            for t in tries)
        ctx.note("⚠ " + inv_err)

    if wallet is None and not inv:
        raise RuntimeError(f"余额和库存都没读到。余额：{wallet_err}；库存：{inv_err}")

    # ── 落库 ──
    ctx.progress(0.85, "入库…")
    async with DB.session() as sess:
        sid = await SnapshotRepo.add(
            sess, account=account, steamid=steamid,
            wallet=wallet, currency=currency,
            inv_count=(inv["count"] if inv else 0),
            inv_tradable=(inv["tradable"] if inv else 0),
            inv_marketable=(inv["marketable"] if inv else 0),
            inv_value=None, source="backend",
            detail={
                "cats": (inv["cats"] if inv else {}),
                "items": (inv["items"] if inv else []),
                "inventories": inventories,
                "appid": appid, "context": context,
                "account_name": account_name,
                "wallet_error": wallet_err or None,
                "inv_error": inv_err or None,
                "tries": tries,
            },
        )
        await sess.commit()
        latest = await SnapshotRepo.latest(sess, account)

    parts = []
    if wallet is not None:
        parts.append(f"余额 {wallet:.2f}")
    if inv:
        parts.append(f"库存 {inv['count']} 件")
    ctx.progress(1.0, "完成：" + " / ".join(parts))

    return {
        "account": account, "steamid": steamid,
        "wallet": wallet, "currency": currency, "account_name": account_name,
        "inv_count": (inv["count"] if inv else 0),
        "inv_tradable": (inv["tradable"] if inv else 0),
        "inv_marketable": (inv["marketable"] if inv else 0),
        "cats": (inv["cats"] if inv else {}),
        "items_sample": (inv["items"][:50] if inv else []),
        "inventories": inventories,
        "wallet_error": wallet_err or None,
        "inv_error": inv_err or None,
        "tries": tries,
        "snapshot_id": sid,
    }


def _normalize_inv(j: dict, kind: str) -> dict:
    """把两种库存接口格式归一化。"""
    from collections import Counter

    items: list[dict] = []
    tradable = marketable = 0
    cats: Counter = Counter()

    def cat_of(name: str) -> str:
        low = (name or "").lower()
        if "★" in (name or "") or "knife" in low or "karambit" in low:
            return "knife"
        if "gloves" in low or "wraps" in low:
            return "gloves"
        if "sticker" in low:
            return "sticker"
        if "awp" in low or "ak-47" in low or "m4" in low or "rifle" in low:
            return "rifle"
        if "glock" in low or "usp" in low or "deagle" in low or "pistol" in low:
            return "pistol"
        return "misc"

    def _pack(assetid, a, de, t, m):
        """统一打包一条饰品（含中文字段）."""
        mhn = de.get("market_hash_name") or ""
        return {
            "assetid": assetid,
            "classid": a.get("classid"),
            "instanceid": a.get("instanceid") or "0",
            "name": de.get("name") or mhn,               # 中文名
            "market_hash_name": mhn,                     # 市场标识（英文）
            "type": de.get("type") or "",                # 中文类型
            "icon_url": de.get("icon_url") or "",
            "icon_url_large": de.get("icon_url_large") or "",
            "name_color": de.get("name_color") or "b0c3d9",
            "background_color": de.get("background_color") or "",
            "commodity": bool(de.get("commodity")),
            "tradable": t,
            "marketable": m,
            "market_tradable_restriction": de.get("market_tradable_restriction"),
            "tags": [
                {"name": tg.get("name"), "category": tg.get("category_name")}
                for tg in (de.get("tags") or [])
            ],
        }

    if kind == "json":
        inv = j.get("rgInventory") or {}
        desc = j.get("rgDescriptions") or {}
        for assetid, a in inv.items():
            key = f"{a.get('classid')}_{a.get('instanceid') or '0'}"
            de = desc.get(key) or {}
            t = de.get("tradable") in (1, "1", True)
            m = de.get("marketable") in (1, "1", True)
            name = de.get("market_hash_name") or de.get("name") or ""
            tradable += 1 if t else 0
            marketable += 1 if m else 0
            cats[cat_of(name)] += 1
            items.append(_pack(assetid, a, de, t, m))
    else:
        by_class = {d.get("classid"): d for d in (j.get("descriptions") or [])}
        for a in (j.get("assets") or []):
            de = by_class.get(a.get("classid")) or {}
            t = de.get("tradable") in (1, "1", True)
            m = de.get("marketable") in (1, "1", True)
            name = de.get("market_hash_name") or de.get("name") or ""
            tradable += 1 if t else 0
            marketable += 1 if m else 0
            cats[cat_of(name)] += 1
            items.append(_pack(a.get("assetid"), a, de, t, m))

    return {
        "count": (j.get("total_inventory_count") or len(items)),
        "tradable": tradable, "marketable": marketable,
        "items": items, "cats": dict(cats),
    }


