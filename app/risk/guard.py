"""风控: 下单前的硬闸门 (资金流平滑 / 高危标的 / 冷却 / 集中度).

这些是"宁可不下单"的检查, 任何一条不过就直接拒绝, 不靠调用方自觉.
"""
from __future__ import annotations

import statistics
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, settings as _default
from app.core.logging import get_logger
from app.core.money import D, ZERO, to_dec, yuan
from app.core.timeutil import epoch, is_tradable
from app.db.repo import AssetRepo, BlacklistRepo, ItemRepo, OrderRepo
from app.finance.pricing import Route, TradePlan
from app.strategy.indicators import Series

log = get_logger("risk.guard")


@dataclass
class GuardDecision:
    ok: bool
    flags: list[str] = field(default_factory=list)
    reason: str | None = None
    adjust: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {"ok": self.ok, "flags": self.flags, "reason": self.reason,
                "adjust": self.adjust}


def _fail(reason: str, flags: Sequence[str] = ()) -> GuardDecision:
    return GuardDecision(ok=False, flags=list(flags), reason=reason)


# ══════════════════════════════════════════════════════════
# 资金流平滑
# ══════════════════════════════════════════════════════════
async def check_capital_flow(
    session: AsyncSession,
    account: str,
    plan: TradePlan,
    wallet_balance: Decimal,
    price_cents: int | None = None,
    cfg: Settings | None = None,
    pool: str | None = None,
) -> GuardDecision:
    """单账号日成交 ≤ 池子余额 30%; 交易后余额保留 ≥15%.

    pool: A 线走 cash (第三方现金), B 线走 wallet (Steam 余额).
    """
    c = cfg or _default
    pool_name = pool or ("cash" if plan.route == Route.A else "wallet")
    amount = yuan(to_dec(price_cents) / 100) if price_cents else yuan(plan.p_buy * max(1, plan.qty))
    wallet = yuan(wallet_balance)

    if wallet <= ZERO:
        return _fail(f"{pool_name} balance is zero — 无法下单", ["NO_POOL"])

    # 余量 (先查: 保留底仓是比日成交更硬的约束)
    reserve = yuan(wallet * to_dec(c.WALLET_RESERVE_PCT))
    if wallet - amount < reserve:
        return _fail(
            f"{pool_name} {float(wallet):.2f}-{float(amount):.2f} < reserve "
            f"{float(reserve):.2f} ({float(to_dec(c.WALLET_RESERVE_PCT)):.0%})",
            ["WALLET_RESERVE"],
        )

    # 日成交上限 (单账号日成交 ≤ 池子余额 30%, 杜绝刚进即花光)
    turnover = await OrderRepo.turnover_today(session, account)
    daily_cap = yuan(wallet * to_dec(c.DAILY_TURNOVER_PCT))
    if turnover + amount > daily_cap:
        return _fail(
            f"turnover {float(turnover):.2f}+{float(amount):.2f} > daily cap "
            f"{float(daily_cap):.2f} ({pool_name} {float(wallet):.2f} × "
            f"{float(to_dec(c.DAILY_TURNOVER_PCT)):.0%})",
            ["DAILY_TURNOVER"],
        )

    return GuardDecision(ok=True, adjust={
        "amount": float(amount), "turnover_today": float(turnover),
        "daily_cap": float(daily_cap), "pool": pool_name,
        "pool_balance": float(wallet),
    })


# ══════════════════════════════════════════════════════════
# 高危标的
# ══════════════════════════════════════════════════════════
def detect_anomaly(s: Series, idx: int, cfg: Settings | None = None
                   ) -> tuple[bool, str | None]:
    """异常低价 + 挂单量突增 / 无成交历史 → 高危."""
    c = cfg or _default
    if len(s) < 24:
        return True, "NO_HISTORY: 样本不足, 按新品处理"

    # 无成交历史
    recent_vol = s.volume[max(0, idx - 48):idx + 1]
    if recent_vol.size and float(recent_vol.sum()) <= 0:
        return True, "NO_HISTORY: 无成交记录"

    # 低于 30d 5% 分位 + 挂单量突增
    window = s.price[max(0, idx - 720):idx + 1]
    if window.size >= 20:
        p5 = float(statistics.quantiles(window.tolist(), n=20)[0]) if window.size >= 20 \
            else float(window.min())
        cur = float(s.price[idx])
        if cur <= p5:
            sell_l = s.sell_orders[max(0, idx - 24):idx + 1]
            base = float(statistics.median(sell_l.tolist())) if sell_l.size else 1.0
            now_l = float(s.sell_orders[idx])
            if base > 0 and now_l / base >= float(c.DANGER_LISTING_SPIKE):
                return True, (f"LOW_PRICE_ANOMALY: 价 {cur:.2f} ≤ 30d 5% 分位 {p5:.2f} "
                              f"且挂单量 {now_l:.0f} = {now_l / base:.1f}× 中位")
            if cur <= p5 * (1 - float(c.DANGER_DROP_PCT_RANK) * 4):
                return True, f"LOW_PRICE_ANOMALY: 价 {cur:.2f} 远低于 30d 5% 分位 {p5:.2f}"
    return False, None


async def check_item_safety(
    session: AsyncSession,
    item_key: str,
    s: Series | None = None,
    idx: int | None = None,
    cfg: Settings | None = None,
) -> GuardDecision:
    blocked, reason = await BlacklistRepo.is_blocked(session, item_key)
    if blocked:
        return _fail(f"blacklisted: {reason}", ["BLACKLIST"])

    item = await ItemRepo.get(session, item_key)
    if item and item.get("blacklisted"):
        return _fail(f"item flagged: {item.get('blacklist_reason')}", ["BLACKLIST"])

    if s is not None and idx is not None:
        bad, why = detect_anomaly(s, idx, cfg)
        if bad:
            await BlacklistRepo.add(session, item_key, why or "anomaly",
                                     code=(why or "").split(":")[0] or "ANOMALY",
                                     until=epoch() + 7 * 86400)
            await session.commit()
            return _fail(f"high-risk item: {why}", ["ITEM_ANOMALY"])
    return GuardDecision(ok=True)


# ══════════════════════════════════════════════════════════
# 冷却 (绝不绕过)
# ══════════════════════════════════════════════════════════
async def check_cooldown(session: AsyncSession, assetid: str,
                         cfg: Settings | None = None) -> GuardDecision:
    c = cfg or _default
    from sqlalchemy import select

    from app.db.models import asset as asset_tbl

    res = await session.execute(select(asset_tbl).where(asset_tbl.c.assetid == assetid))
    row = res.mappings().first()
    if not row:
        return _fail(f"asset {assetid} not tracked", ["NO_ASSET"])
    d = dict(row)
    hold = d.get("hold_until")
    if not is_tradable(hold):
        from app.core.timeutil import hours_left

        return _fail(
            f"asset in cooldown: {hours_left(hold):.1f}h left (不可绕过 168h)",
            ["COOLDOWN"],
        )
    # 冷却下限校验: hold_until 不得早于 acquired + 168h
    acq = int(d.get("acquired_at") or 0)
    if hold and int(hold) < acq + c.COOLDOWN_HOURS * 3600 - 60:
        return _fail(
            f"hold_until {hold} < acquired {acq} + {c.COOLDOWN_HOURS}h — 状态被篡改",
            ["COOLDOWN_TAMPERED"],
        )
    return GuardDecision(ok=True, adjust={"hold_until": hold, "state": d.get("state")})


# ══════════════════════════════════════════════════════════
# 集中度 / 组合
# ══════════════════════════════════════════════════════════
async def check_portfolio(
    session: AsyncSession,
    account: str,
    item_key: str,
    amount: Decimal,
    pool_balance: Decimal,
    cfg: Settings | None = None,
) -> GuardDecision:
    c = cfg or _default
    from app.db.repo import AssetRepo

    wallet = yuan(pool_balance)
    if wallet <= ZERO:
        return _fail("empty pool", ["NO_CAPITAL"])

    pct = amount / wallet
    if pct > to_dec(c.MAX_SINGLE_ITEM_PCT) + D("0.01"):
        return GuardDecision(
            ok=False, flags=["SINGLE_CONCENTRATION"],
            reason=f"single item {float(pct):.1%} > {float(to_dec(c.MAX_SINGLE_ITEM_PCT)):.0%}",
        )

    opens = await AssetRepo.by_state(session, "LISTED", limit=500, account=account)
    cooling = await AssetRepo.by_state(session, "COOLDOWN", limit=500, account=account)
    live = len(opens) + len(cooling)
    if live >= int(c.MAX_POSITIONS):
        return _fail(f"positions {live} ≥ {c.MAX_POSITIONS}", ["MAX_POSITIONS"])

    # 品类集中度
    cat = "misc"
    it = await ItemRepo.get(session, item_key)
    if it:
        cat = it.get("category") or "misc"
    cat_value = ZERO
    for a in opens + cooling:
        it2 = await ItemRepo.get(session, a["item_key"])
        if it2 and (it2.get("category") or "misc") == cat:
            cat_value += to_dec(a.get("cost_basis") or 0)
    if (cat_value + amount) / wallet > to_dec(c.MAX_CATEGORY_PCT) + D("0.01"):
        return _fail(
            f"category {cat} exposure {float((cat_value + amount) / wallet):.1%} "
            f"> {float(to_dec(c.MAX_CATEGORY_PCT)):.0%}",
            ["CATEGORY_CONCENTRATION"],
        )
    return GuardDecision(ok=True, adjust={"category": cat, "live_positions": live})


async def run_all(
    session: AsyncSession,
    account: str,
    plan: TradePlan,
    wallet_balance: Decimal,
    item_key: str,
    series: Series | None = None,
    idx: int | None = None,
    cfg: Settings | None = None,
    pool: str | None = None,
) -> GuardDecision:
    """串联全部下单前检查."""
    flags: list[str] = []
    notes: dict = {}

    d1 = await check_item_safety(session, item_key, series, idx, cfg)
    if not d1.ok:
        return d1

    d2 = await check_capital_flow(session, account, plan, wallet_balance, cfg=cfg,
                                  pool=pool)
    if not d2.ok:
        return d2
    notes.update(d2.adjust)

    amount = yuan(to_dec(notes.get("amount", plan.p_buy * max(1, plan.qty))))
    d3 = await check_portfolio(session, account, item_key, amount, wallet_balance, cfg)
    if not d3.ok:
        return d3
    notes.update(d3.adjust)

    return GuardDecision(ok=True, flags=flags, adjust=notes)


__all__ = [
    "GuardDecision", "check_capital_flow", "check_item_safety", "check_cooldown",
    "check_portfolio", "detect_anomaly", "run_all",
]
