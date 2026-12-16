"""自动购买 + 出售提醒.

两个任务
--------
`auto_buy`      按选品结果自动在 Steam 市场买单（含风控）
`sell_alerts`   扫资产表，冷却到期/达到目标价就推送「该上架了」

风控（缺一不可，写在 `_preflight` 里）
------------------------------------
1. AUTO_BUY 总开关
2. 钱包余额够
3. 单笔 ≤ 钱包 × MAX_SINGLE_ITEM_PCT
4. 今日已花 ≤ 钱包 × MAX_DAILY_TURNOVER_PCT
5. 预期 ROI ≥ MIN_ROI
6. 不在黑名单
7. 价格未异常（偏离 7 日均价 > 40% 就不买）
"""
from __future__ import annotations

import time
from decimal import Decimal

from app.config import settings
from app.core.logging import get_logger
from app.core.money import D, from_cents, to_dec
from app.db.base import DB
from app.db.repo import AssetRepo, OrderRepo, TickRepo
from app.risk.notify2 import notify
from app.web.runners import register
from app.web.tasks import get_manager

log = get_logger("web.auto")

MGR = get_manager()


# ══════════════════════════════════════════════════════════
# 自动购买
# ══════════════════════════════════════════════════════════
@register("auto_buy", "自动购买（按选品结果）", exclusive=True)
async def run_auto_buy(ctx) -> dict:
    """按最近一次选品的 picks 自动下单.

    参数：
        max_orders  本次最多下几单（默认 5）
        dry          true=只计划不下单（默认取 settings.DRY_RUN）
        picks       可选，显式指定 [{item_key, qty, price}]，不给就用最新 selection
    """
    from app.exec.market import buy_item

    await DB.init_schema()

    dry = bool(ctx.params.get("dry", settings.DRY_RUN))
    max_orders = int(ctx.params.get("max_orders", 5))
    picks = ctx.params.get("picks") or []

    if not picks:
        ctx.progress(0.05, "读取最近一次选品…")
        import json as _json

        from app.config import BASE_DIR

        for fn in ("selection.json", "data/selection.json"):
            f = BASE_DIR / fn
            if f.exists():
                try:
                    blob = _json.loads(f.read_text(encoding="utf-8"))
                    picks = blob.get("picks") or blob.get("items") or []
                    if picks:
                        ctx.note(f"从 {fn} 读到 {len(picks)} 个候选")
                        break
                except Exception:
                    pass
        if not picks:
            raise RuntimeError("没有可用的选品结果 —— 先在「选品」页跑一次")

    ctx.progress(0.1, f"共 {len(picks)} 个候选，开始风控检查…")

    wallet = await _wallet_now(ctx)
    ctx.note(f"钱包余额 {wallet}")

    single_cap = to_dec(wallet) * D(settings.MAX_SINGLE_ITEM_PCT)
    daily_cap = to_dec(wallet) * D(settings.MAX_DAILY_TURNOVER_PCT)
    spent_today = await _spent_today()
    ctx.note(f"单笔上限 {single_cap:.2f} · 今日已花 {spent_today:.2f} / 上限 {daily_cap:.2f}")

    done: list[dict] = []
    skipped: list[dict] = []
    spent = spent_today

    for i, pk in enumerate(picks[:max_orders]):
        ctx.check_cancel()
        ctx.progress(0.15 + 0.8 * i / max(max_orders, 1), f"处理 {pk.get('item_key')}")

        key = str(pk.get("item_key") or "")
        qty = int(pk.get("qty") or 0)
        price_cents = int(round(float(pk.get("price") or 0) * 100))
        roi = float(pk.get("expected_roi") or 0)

        block = await _preflight(ctx, key, qty, price_cents, roi,
                                 single_cap, daily_cap, spent)
        if block:
            skipped.append({"item_key": key, "reason": block})
            ctx.note(f"✗ {key[:36]}: {block}")
            continue

        total = Decimal(price_cents) * qty / 100
        if dry:
            ctx.note(f"[DRY] 将买入 {key[:36]} × {qty} @ {total:.2f}")
            done.append({"item_key": key, "qty": qty, "total": str(total),
                         "dry_run": True})
            spent += total
            continue

        # 真实下单：先拿 listing
        res = await _place_buy(ctx, key, qty, price_cents)
        if res.get("ok"):
            done.append({**res, "item_key": key, "qty": qty})
            spent += to_dec(res.get("total") or total)
            ctx.note(f"✓ 买入 {key[:36]} × {qty} → {res.get('order_id') or 'ok'}")
            left = to_dec(wallet) - spent
            await notify(
                f"已买入 {key.split(':', 1)[-1][:24]}",
                f"数量 {qty} · 花费 {total:.2f} 元\n钱包剩余约 {left:.2f}",
                kind="buy", data={"item_key": key, "qty": qty})
        else:
            skipped.append({"item_key": key, "reason": res.get("error", "下单失败")})
            ctx.note(f"✗ {key[:36]}: {res.get('error')}")

        time.sleep(1.2)      # 别把 Steam 惹急

    ctx.progress(1.0, f"完成：下单 {len(done)}，跳过 {len(skipped)}")
    return {"dry": dry, "wallet": str(wallet), "spent": str(spent),
            "orders": done, "skipped": skipped}


async def _wallet_now(ctx) -> Decimal:
    """取最新钱包余额（优先刚同步的，回落账户页）. """
    import keyring
    import httpx

    from app.core.cookies import COOKIE_KEYS

    cookies = {k: keyring.get_password(settings.KEYRING_SERVICE, f"acc1:{k}")
               for k in COOKIE_KEYS}
    if not cookies.get("steamLoginSecure"):
        raise RuntimeError("没有 cookie，先绑定账号")
    try:
        async with httpx.AsyncClient(timeout=20, follow_redirects=True,
                                     proxy=settings.EGRESS_PROXY or None) as c:
            for k, v in cookies.items():
                if v:
                    c.cookies.set(k, v, domain=".store.steampowered.com")
            r = await c.get("https://store.steampowered.com/account/?l=schinese",
                            headers={"User-Agent": "Mozilla/5.0 Chrome/158"})
        import re

        html = r.text
        m = (re.search(r'accountData price">.*?[\u00a5\uffe5]\s*([\d,]+(?:\.\d{1,2})?)', html, re.S)
             or re.search(r'[\u00a5\uffe5]\s*([\d,]+\.\d{2})', html))
        if m:
            return D(m.group(1).replace(",", ""))
    except Exception as e:  # noqa: BLE001
        ctx.note(f"读钱包失败，用保守值：{e}")
    # 读不到就按 0 处理 —— 宁可不下单
    return D(0)


async def _spent_today(account: str = "acc1") -> Decimal:
    async with DB.session() as s:
        try:
            return await OrderRepo.turnover_today(s, account)
        except Exception:
            return D(0)


async def _preflight(ctx, key: str, qty: int, price_cents: int, roi: float,
                     single_cap: Decimal, daily_cap: Decimal,
                     spent: Decimal) -> str | None:
    """返回阻断原因；None 表示可以买."""
    if not settings.AUTO_BUY:
        return "AUTO_BUY 未开启"
    if qty <= 0 or price_cents <= 0:
        return "数量或价格非法"
    total = Decimal(price_cents) * qty / 100
    if total > single_cap:
        return f"超单笔上限 {single_cap:.2f}（本笔 {total:.2f}）"
    if spent + total > daily_cap:
        return f"超今日额度 {daily_cap:.2f}（已花 {spent:.2f}）"
    if roi < settings.MIN_ROI:
        return f"预期 ROI {roi:.1%} < 门槛 {settings.MIN_ROI:.0%}"
    # 黑名单（用 item 表的 blacklist 标记，没有就跳过）
    try:
        from sqlalchemy import text

        async with DB.session() as s:
            r = await s.execute(text(
                "SELECT 1 FROM item WHERE item_key = :k AND blacklisted = 1 LIMIT 1"),
                {"k": key})
            if r.first():
                return "在黑名单里"
    except Exception:
        pass
    # 价格异常：偏离 7 日均价 40% 以上不买
    try:
        avg = await _avg_price(key, days=7)
        if avg and avg > 0:
            dev = abs(Decimal(price_cents) / 100 - to_dec(avg)) / to_dec(avg)
            if dev > D("0.40"):
                return f"价格偏离 7 日均价 {dev:.0%}，疑似异常"
    except Exception:
        pass
    return None


def _make_session(account: str = "acc1"):
    """按账号指纹建一个 Steam 会话（cookie 从 Windows 凭据管理器读）."""
    from app.exec.auth import build_session
    from app.risk.fingerprint import FingerprintRegistry, load_accounts_file

    reg = FingerprintRegistry()
    try:
        for env in load_accounts_file():
            reg.register(env)
    except Exception:
        pass
    env = reg.get(account)
    if env is None:
        # 没有 accounts.json 时用内置的合成环境（只填 account，其余走默认）
        from app.risk.fingerprint import _synthetic_env

        env = _synthetic_env(settings, 0)
        env.account = account
    return build_session(env)


async def _place_buy(ctx, key: str, qty: int, price_cents: int) -> dict:
    """真下单：找最便宜的 listing → buyitem."""
    from app.collect.endpoints import market_listings_url
    from app.exec.market import buy_item

    name = key.split(":", 1)[-1] if ":" in key else key
    try:
        sess = _make_session("acc1")
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"建会话失败 {type(e).__name__}: {str(e)[:60]}"}

    # 拿一个真实 listingid（Steam 的 buyitem 需要它）
    listingid = None
    try:
        url = market_listings_url(name, start=0, count=5)
        res = await sess.client.get(url, expect_json=True, pace=True)
        import re

        m = re.search(r'Market_LoadOrderSpread\(\s*(\d+)\s*\)', res.text or "")
        if m:
            listingid = None      # LoadOrderSpread 是 item_nameid，不是 listingid
        # 直接从页面的 listing 区块抠 listingid
        ml = re.findall(r'listingid["\']?\s*[:=]\s*["\']?(\d{8,})', res.text or "")
        if ml:
            listingid = ml[0]
    except Exception as e:  # noqa: BLE001
        ctx.note(f"拿 listing 失败：{type(e).__name__}")

    fee = int(round(price_cents * settings.STEAM_FEE_RATE))
    try:
        r = await buy_item(sess, subtotal_cents=price_cents, fee_cents=fee,
                           qty=qty, item_name=name, listingid=listingid,
                           dry_run=False)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:80]}"}
    finally:
        try:
            await sess.close()
        except Exception:
            pass

    total = Decimal(price_cents + fee) * qty / 100
    try:
        async with DB.session() as s:
            await OrderRepo.create(
                s,
                client_order_id=OrderRepo.new_client_order_id("AUTO"),
                account="acc1", side="BUY", venue="steam",
                item_key=key, price_cents=price_cents + fee, qty=qty,
            )
            await s.commit()
    except Exception as e:  # noqa: BLE001
        ctx.note(f"记账失败（不影响成交）：{type(e).__name__}")
    return {"ok": r.ok, "order_id": r.order_id, "total": str(total),
            "needs_mobile_confirmation": r.needs_mobile_confirmation}


# ══════════════════════════════════════════════════════════
# 出售提醒
# ══════════════════════════════════════════════════════════
@register("sell_alerts", "出售提醒（该上架了）", exclusive=True)
async def run_sell_alerts(ctx) -> dict:
    """扫资产：冷却到期 / 达到目标价 → 推通知（不自动卖）.

    参数：
        notify   true=真发通知（默认 true）
        target_roi  达到这个 ROI 就提醒（默认 settings.MIN_ROI）
    """
    await DB.init_schema()
    do_notify = bool(ctx.params.get("notify", True))
    target_roi = float(ctx.params.get("target_roi", settings.MIN_ROI))

    ctx.progress(0.1, "读取可上架的资产…")
    async with DB.session() as s:
        # 冷却已到期 = 进入 AVAILABLE
        try:
            await AssetRepo.mature(s)
            await s.commit()
        except Exception:
            pass
        rows = await AssetRepo.by_state(s, "AVAILABLE", limit=200)

    if not rows:
        ctx.progress(1.0, "没有待上架的资产")
        return {"count": 0, "notified": 0, "items": []}

    ctx.note(f"找到 {len(rows)} 件可上架")
    items: list[dict] = []
    notified = 0

    for i, a in enumerate(rows):
        ctx.check_cancel()
        ctx.progress(0.15 + 0.8 * i / len(rows), f"处理 {a.get('item_key')}")

        key = a.get("item_key") or ""
        buy = to_dec(a.get("cost_cents") or 0) / 100
        # 目标售价：覆盖成本 + 目标 ROI，再按 Steam 手续费反推
        target = _target_listing_price(buy, target_roi)
        cur = await _current_price(key)

        info = {
            "item_key": key, "name": key.split(":", 1)[-1],
            "buy_price": str(buy), "suggest_listing": str(target),
            "current_lowest": str(cur) if cur else None,
            "roi_now": (float((cur - buy) / buy) if cur and buy else None),
            "assetid": a.get("steam_assetid"),
            "market_url": _market_url(key.split(":", 1)[-1]),
        }
        items.append(info)

        if do_notify:
            body = (f"买入价 {buy:.2f}\n"
                    f"建议挂 {target:.2f}（含 15% 手续费，目标 ROI {target_roi:.0%}）\n"
                    + (f"当前最低 {cur:.2f}\n" if cur else "")
                    + f"上架：{info['market_url']}")
            await notify(f"该上架了：{info['name'][:26]}", body,
                         kind="sell", data=info)
            notified += 1

    ctx.progress(1.0, f"完成：{len(items)} 件，推送 {notified} 条")
    return {"count": len(items), "notified": notified, "items": items}


def _target_listing_price(buy: Decimal, target_roi: float) -> Decimal:
    """要卖到多少（挂单价）才能拿到 target_roi 的净收益."""
    fee = D(settings.STEAM_FEE_RATE)
    # 净收入 = 挂单价 × (1 - 费率)；要求 (净收入 - 买入) / 买入 >= ROI
    return (buy * (D(1) + D(str(target_roi))) / (D(1) - fee)).quantize(D("0.01"))


def _market_url(name: str) -> str:
    from urllib.parse import quote

    return (f"https://steamcommunity.com/market/listings/"
            f"{settings.STEAM_APPID}/{quote(name)}")


async def _current_price(key: str) -> Decimal | None:
    try:
        async with DB.session() as s:
            row = await TickRepo.latest(s, key)
        if not row:
            return None
        v = row.get("lowest_price") or row.get("median_price")
        return to_dec(v) if v else None
    except Exception:
        return None


async def _avg_price(key: str, days: int = 7) -> Decimal | None:
    """7 日均价（用 series 拉出来自己平均）。"""
    try:
        async with DB.session() as s:
            rows = await TickRepo.series(s, key, days=days)
        vals = [to_dec(r.get("lowest_price") or r.get("median_price") or 0)
                for r in (rows or [])]
        vals = [v for v in vals if v and v > 0]
        if not vals:
            return None
        return sum(vals) / len(vals)
    except Exception:
        return None
