"""模拟交易（纸面仓）：买入只记账，7 天后用真实市价结算，判定盈亏.

为什么要有这个
--------------
真下单要花钱、要 8 天冷静期、要承担真实风险。策略没验证过就上真钱，
等于拿本金做实验。纸面仓的作用是：用**真实市场价**走一遍完整流程，
告诉你「如果当时真买了，现在赚还是亏」。

关键设计
--------
* 独立虚拟资金池（PAPER_CAPITAL，默认 5000），不动现金/钱包
* 买入价 = 当前 Steam 最低价 × (1 + 平台费率)，和真买一样算成本
* 冷静期用 HOLD_DAYS（默认 7/8 天），到期自动结算
* 结算用**当时的真实市价**，扣 15% Steam 手续费后算净收入
* 全程留痕，能画出收益曲线
"""
from __future__ import annotations

import time
import uuid
from decimal import Decimal

from sqlalchemy import func, insert, select, update

from app.config import settings
from app.core.logging import get_logger
from app.core.money import D, from_cents, to_dec
from app.db.base import DB
from app.db.models import paper_trade
from app.db.repo import TickRepo
from app.risk.notify2 import notify
from app.web.runners import register

log = get_logger("web.paper")

PAPER_CAPITAL = Decimal("5000")


# ══════════════════════════════════════════════════════════
# Repo
# ══════════════════════════════════════════════════════════
class PaperRepo:
    @staticmethod
    async def open(session, *, item_key: str, name_cn: str, qty: int,
                   buy_price_cents: int, hold_days: int) -> dict:
        now = int(time.time())
        hold_until = now + hold_days * 86400
        fee = int(round(buy_price_cents * float(settings.steam_sell_fee_rate)))
        total = (buy_price_cents) * qty
        pid = uuid.uuid4().hex[:24]
        await session.execute(insert(paper_trade).values(
            id=pid, item_key=item_key, name_cn=name_cn, qty=qty,
            buy_price_cents=buy_price_cents, buy_fee_cents=fee,
            buy_total_cents=total, ts_open=now, hold_until=hold_until,
            status="OPEN",
        ))
        return {"id": pid, "hold_until": hold_until, "total_cents": total,
                "fee_cents": fee}

    @staticmethod
    async def settled(session) -> list[dict]:
        r = await session.execute(
            select(paper_trade)
            .where(paper_trade.c.status == "SETTLED")
            .order_by(paper_trade.c.ts_settle.asc()))
        return [dict(m) for m in r.mappings()]

    @staticmethod
    async def open_positions(session) -> list[dict]:
        r = await session.execute(
            select(paper_trade)
            .where(paper_trade.c.status == "OPEN")
            .order_by(paper_trade.c.ts_open.desc()))
        return [dict(m) for m in r.mappings()]

    @staticmethod
    async def due(session, now: int | None = None) -> list[dict]:
        now = now or int(time.time())
        r = await session.execute(
            select(paper_trade)
            .where(paper_trade.c.status == "OPEN")
            .where(paper_trade.c.hold_until <= now)
            .order_by(paper_trade.c.hold_until.asc()))
        return [dict(m) for m in r.mappings()]

    @staticmethod
    async def settle(session, pid: str, *, settle_price_cents: int,
                     note: str = "") -> dict:
        r = await session.execute(
            select(paper_trade).where(paper_trade.c.id == pid))
        m = r.mappings().first()
        if not m:
            return {}
        row = dict(m)
        qty = int(row["qty"])
        from app.finance.fees import steam_sell_fee

        gross_per = D(settle_price_cents) / 100
        fee_per = steam_sell_fee(gross_per)
        net_per = int(round(float(gross_per - fee_per) * 100))
        net = net_per * qty
        cost = int(row["buy_total_cents"])
        pnl = net - cost
        pct = (Decimal(pnl) / Decimal(cost)) if cost else Decimal(0)
        verdict = "WIN" if pnl > 0 else ("LOSS" if pnl < 0 else "FLAT")
        await session.execute(update(paper_trade)
                              .where(paper_trade.c.id == pid)
                              .values(status="SETTLED", ts_settle=int(time.time()),
                                      settle_price_cents=settle_price_cents,
                                      sell_net_cents=net, pnl_cents=pnl,
                                      pnl_pct=pct, verdict=verdict,
                                      note=note or None))
        return {"id": pid, "pnl": pnl, "pct": float(pct), "verdict": verdict,
                "net": net, "cost": cost}

    @staticmethod
    async def stats(session) -> dict:
        r = await session.execute(
            select(paper_trade).where(paper_trade.c.status == "SETTLED"))
        rows = [dict(m) for m in r.mappings()]
        n = len(rows)
        if not n:
            return {"count": 0, "wins": 0, "losses": 0, "win_rate": None,
                    "total_pnl": 0.0, "total_cost": 0.0, "total_roi": 0.0,
                    "avg_pnl_pct": 0.0, "best": None, "worst": None,
                    "equity": [], "max_drawdown": 0.0}
        wins = sum(1 for x in rows if (x.get("pnl_cents") or 0) > 0)
        losses = sum(1 for x in rows if (x.get("pnl_cents") or 0) < 0)
        total_pnl = sum(int(x.get("pnl_cents") or 0) for x in rows)
        total_cost = sum(int(x.get("buy_total_cents") or 0) for x in rows)
        pcts = [float(x.get("pnl_pct") or 0) for x in rows]
        best = max(rows, key=lambda x: x.get("pnl_pct") or -9)
        worst = min(rows, key=lambda x: x.get("pnl_pct") or 9)

        # 权益曲线（累计盈亏） + 最大回撤
        equity = []
        cum = 0
        peak = 0
        mdd = 0.0
        for x in rows:
            cum += int(x.get("pnl_cents") or 0)
            equity.append({"ts": x.get("ts_settle"), "cum": cum,
                           "pnl": int(x.get("pnl_cents") or 0)})
            peak = max(peak, cum)
            if peak > 0:
                mdd = min(mdd, (cum - peak) / peak)

        return {
            "count": n, "wins": wins, "losses": losses,
            "win_rate": wins / n if n else None,
            "total_pnl": total_pnl / 100, "total_cost": total_cost / 100,
            "total_roi": (total_pnl / total_cost) if total_cost else 0.0,
            "avg_pnl_pct": sum(pcts) / len(pcts),
            "best": {"name": best.get("name_cn") or best.get("item_key"),
                     "pct": float(best.get("pnl_pct") or 0)},
            "worst": {"name": worst.get("name_cn") or worst.get("item_key"),
                      "pct": float(worst.get("pnl_pct") or 0)},
            "equity": equity,
            "max_drawdown": float(mdd),
        }

    @staticmethod
    async def frozen_capital(session) -> Decimal:
        """还在冷静期里、占用的虚拟资金."""
        r = await session.execute(
            select(func.coalesce(func.sum(paper_trade.c.buy_total_cents), 0))
            .where(paper_trade.c.status == "OPEN"))
        return Decimal(int(r.scalar() or 0)) / 100


# ══════════════════════════════════════════════════════════
# 任务：模拟买入
# ══════════════════════════════════════════════════════════
@register("paper_buy", "模拟买入（不动真钱）", exclusive=True)
async def run_paper_buy(ctx) -> dict:
    """按选品结果或指定标的开纸面仓。

    参数：
        picks    [{item_key, qty, price}]，不给就用最新选品
        qty      默认 1 件
        hold_days  冷静期天数，默认取 settings.HOLD_DAYS
        capital  虚拟本金，默认 PAPER_CAPITAL
    """
    await DB.init_schema()
    hold_days = int(ctx.params.get("hold_days", settings.HOLD_DAYS))
    default_qty = int(ctx.params.get("qty", 1))
    capital = to_dec(ctx.params.get("capital") or PAPER_CAPITAL)
    picks = ctx.params.get("picks") or []

    if not picks:
        ctx.progress(0.05, "读取最新选品…")
        import json as _json

        from app.config import BASE_DIR

        for fn in ("selection.json", "data/selection.json"):
            f = BASE_DIR / fn
            if f.exists():
                try:
                    blob = _json.loads(f.read_text(encoding="utf-8"))
                    picks = blob.get("picks") or []
                    if picks:
                        break
                except Exception:
                    pass
    if not picks:
        raise RuntimeError("没有选品结果，先跑一次选品，或手动指定 picks")

    async with DB.session() as s:
        frozen = await PaperRepo.frozen_capital(s)
    avail = capital - frozen
    ctx.note(f"虚拟本金 {capital:.2f} · 已占用 {frozen:.2f} · 可用 {avail:.2f}")

    opened = []
    skipped = []
    used = Decimal(0)

    for i, pk in enumerate(picks):
        ctx.check_cancel()
        ctx.progress(0.1 + 0.8 * i / max(len(picks), 1), f"处理 {pk.get('item_key')}")

        key = str(pk.get("item_key") or "")
        qty = int(pk.get("qty") or default_qty)
        price_yuan = float(pk.get("price") or 0)
        if not key or qty <= 0 or price_yuan <= 0:
            skipped.append({"item_key": key, "reason": "参数不全"})
            continue

        price_cents = int(round(price_yuan * 100))
        cost = Decimal(price_cents) * qty / 100
        if used + cost > avail:
            skipped.append({"item_key": key, "reason": f"虚拟资金不足（需 {cost:.2f}）"})
            continue

        # 中文名：从最新库存快照里找
        name_cn = await _name_cn(key)
        async with DB.session() as s:
            r = await PaperRepo.open(s, item_key=key, name_cn=name_cn or key,
                                     qty=qty, buy_price_cents=price_cents,
                                     hold_days=hold_days)
            await s.commit()
        used += cost
        opened.append({"id": r["id"], "item_key": key, "name": name_cn or key,
                       "qty": qty, "price": price_yuan, "total": str(cost),
                       "hold_until": r["hold_until"], "hold_days": hold_days})
        ctx.note(f"✓ 模拟买入 {name_cn or key} × {qty} @ {price_yuan:.2f}")

    ctx.progress(1.0, f"开仓 {len(opened)} 笔，跳过 {len(skipped)}")
    return {"opened": opened, "skipped": skipped, "used": str(used),
            "capital": str(capital), "hold_days": hold_days}


async def _name_cn(key: str) -> str | None:
    """从最新库存快照里找这件东西的中文名."""
    try:
        from sqlalchemy import text

        async with DB.session() as s:
            r = await s.execute(text(
                "SELECT detail FROM account_snapshot ORDER BY ts DESC LIMIT 1"))
            row = r.first()
        if not row or not row[0]:
            return None
        import json

        d = json.loads(row[0])
        mhn = key.split(":", 1)[-1] if ":" in key else key
        for it in d.get("items") or []:
            if it.get("market_hash_name") == mhn:
                return it.get("name")
    except Exception:
        pass
    return None


# ══════════════════════════════════════════════════════════
# 任务：结算
# ══════════════════════════════════════════════════════════
@register("paper_settle", "结算到期模拟仓", exclusive=True)
async def run_paper_settle(ctx) -> dict:
    """扫到期的纸面仓，用真实市价结算.

    参数：
        notify  true=结算后推送通知（默认 true）
        force   true=连没到期的也结算（调试用）
    """
    await DB.init_schema()
    do_notify = bool(ctx.params.get("notify", True))
    force = bool(ctx.params.get("force", False))

    async with DB.session() as s:
        rows = (await PaperRepo.open_positions(s)) if force else (await PaperRepo.due(s))

    if not rows:
        ctx.progress(1.0, "没有到期的模拟仓")
        return {"settled": 0, "items": []}

    ctx.note(f"待结算 {len(rows)} 笔")
    results = []
    for i, r in enumerate(rows):
        ctx.check_cancel()
        ctx.progress(0.1 + 0.8 * i / len(rows), f"结算 {r.get('item_key')}")

        key = r.get("item_key")
        price = await _current_price(key)
        if not price:
            ctx.note(f"⚠ {key} 没有市价数据，跳过（下轮再试）")
            continue

        price_cents = int(round(price * 100))
        async with DB.session() as s:
            res = await PaperRepo.settle(s, r["id"], settle_price_cents=price_cents)
            await s.commit()

        name = r.get("name_cn") or key
        pnl_yuan = res["pnl"] / 100
        verdict = {"WIN": "盈利", "LOSS": "亏损", "FLAT": "持平"}[res["verdict"]]
        results.append({"item_key": key, "name": name,
                        "pnl": pnl_yuan, "pct": res["pct"],
                        "verdict": verdict, "settle_price": price})
        ctx.note(f"{verdict} {name}：{pnl_yuan:+.2f} 元（{res['pct']:+.1%}）")

        if do_notify:
            emoji = "📈" if res["verdict"] == "WIN" else ("📉" if res["verdict"] == "LOSS" else "➖")
            await notify(
                f"{emoji} 模拟结算 {verdict}：{str(name)[:22]}",
                f"持仓 {r.get('qty')} 件，成本 {res['cost'] / 100:.2f}\n"
                f"结算价 {price:.2f} → 净收入 {res['net'] / 100:.2f}\n"
                f"盈亏 {pnl_yuan:+.2f} 元（{res['pct']:+.1%}）",
                kind="settle", data={"item_key": key, "pnl": pnl_yuan})

    ctx.progress(1.0, f"结算 {len(results)} 笔")
    return {"settled": len(results), "items": results}


async def _current_price(key: str) -> Decimal | None:
    """优先用最新 tick，没有再实时拉一次 Steam."""
    try:
        async with DB.session() as s:
            row = await TickRepo.latest(s, key)
        if row:
            v = row.get("lowest_price") or row.get("median_price")
            if v:
                return to_dec(v)
    except Exception:
        pass
    # 实时拉
    try:
        import httpx

        from app.collect.endpoints import priceoverview_url

        name = key.split(":", 1)[-1] if ":" in key else key
        async with httpx.AsyncClient(timeout=15, follow_redirects=True,
                                     proxy=settings.EGRESS_PROXY or None) as c:
            r = await c.get(priceoverview_url(name),
                            headers={"User-Agent": "Mozilla/5.0 Chrome/158"})
        j = r.json()
        if j.get("success"):
            from app.collect.endpoints import parse_price

            p = parse_price(j.get("lowest_price") or j.get("median_price"))
            return to_dec(p) if p else None
    except Exception:
        pass
    return None


__all__ = ["PaperRepo", "run_paper_buy", "run_paper_settle"]
