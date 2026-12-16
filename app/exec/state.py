"""库存状态机: COOLDOWN → AVAILABLE → LISTED → SOLD.

规则 (硬约束, 不可绕过):
- 市场买入 / 第三方转入 → 创建即 COOLDOWN, hold_until = acquired + 168h
- hold_until 到期由 tick() 推进到 AVAILABLE
- 只有 AVAILABLE 才能进 LISTED
- 状态单向不回退
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from enum import Enum

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.logging import get_logger
from app.core.timeutil import cooldown_until, epoch, hours_left, is_tradable
from app.db.repo import AssetRepo, CapitalRepo

log = get_logger("exec.state")


class AssetState(str, Enum):
    COOLDOWN = "COOLDOWN"
    AVAILABLE = "AVAILABLE"
    LISTED = "LISTED"
    SOLD = "SOLD"


ORDER = {AssetState.COOLDOWN: 0, AssetState.AVAILABLE: 1,
         AssetState.LISTED: 2, AssetState.SOLD: 3}


@dataclass
class AssetView:
    assetid: str
    account: str
    item_key: str
    state: str
    acquired_at: int
    hold_until: int
    hours_left: float
    tradable: bool
    cost_basis: Decimal
    listed_price: Decimal | None
    age_hours: float


async def register_acquisition(
    session: AsyncSession,
    *,
    assetid: str,
    account: str,
    item_key: str,
    cost_basis: Decimal,
    source_venue: str = "steam_market",
    order_id: str | None = None,
    acquired_at: int | None = None,
) -> AssetView:
    """登记买入/转入的资产. 必然进 COOLDOWN (168h)."""
    ts = acquired_at or epoch()
    hold = cooldown_until(datetime_from(ts))
    state = AssetState.AVAILABLE if is_tradable(epoch(hold)) else AssetState.COOLDOWN
    await AssetRepo.upsert(
        session, assetid=assetid, account=account, item_key=item_key,
        acquired_at=ts, hold_until=epoch(hold), cost_basis=cost_basis,
        state=state.value, source_venue=source_venue, order_id=order_id,
    )
    await session.commit()
    log.info("asset registered", assetid=assetid, state=state.value,
             hold_until=epoch(hold), hours_left=round(hours_left(epoch(hold)), 1))
    return await view(session, assetid)  # type: ignore[return-value]


async def mark_listed(session: AsyncSession, assetid: str, price: Decimal,
                      order_id: str | None = None) -> bool:
    ok = await AssetRepo.transition(session, assetid, AssetState.LISTED.value,
                                    listed_price=price, order_id=order_id)
    await session.commit()
    return ok


async def mark_sold(session: AsyncSession, assetid: str, price: Decimal,
                    account: str | None = None) -> bool:
    ok = await AssetRepo.transition(session, assetid, AssetState.SOLD.value,
                                    sold_price=price, sold_at=epoch())
    await session.commit()
    return ok


async def tick(session: AsyncSession) -> int:
    """把冷却到期的资产推进到 AVAILABLE."""
    n = await AssetRepo.mature(session)
    await session.commit()
    if n:
        log.info("assets matured", count=n)
    return n


async def view(session: AsyncSession, assetid: str) -> AssetView | None:
    from sqlalchemy import select

    from app.db.models import asset as asset_tbl

    res = await session.execute(select(asset_tbl).where(asset_tbl.c.assetid == assetid))
    m = res.mappings().first()
    if not m:
        return None
    d = dict(m)
    hold = int(d.get("hold_until") or 0)
    ts = int(d.get("acquired_at") or 0)
    return AssetView(
        assetid=d["assetid"], account=d["account"], item_key=d["item_key"],
        state=d["state"], acquired_at=ts, hold_until=hold,
        hours_left=round(hours_left(hold), 2) if hold else 0.0,
        tradable=is_tradable(hold),
        cost_basis=d.get("cost_basis") or Decimal("0"),
        listed_price=d.get("listed_price"),
        age_hours=round((epoch() - ts) / 3600, 2) if ts else 0.0,
    )


async def list_sellable(session: AsyncSession, account: str,
                        limit: int = 200) -> list[AssetView]:
    rows = await AssetRepo.by_state(session, AssetState.AVAILABLE.value,
                                    limit=limit, account=account)
    out: list[AssetView] = []
    for r in rows:
        v = await view(session, r["assetid"])
        if v:
            out.append(v)
    return out


def datetime_from(ts: int):
    from datetime import datetime, timezone

    return datetime.fromtimestamp(ts, tz=timezone.utc)


async def settle_sale(
    session: AsyncSession,
    *,
    account: str,
    assetid: str,
    item_key: str,
    sold_gross: Decimal,
    cost_basis: Decimal,
) -> dict:
    """卖出结算: Steam 卖方到手进 wallet 池, 记录已实现盈亏."""
    from app.finance.fees import steam_sell_net

    net = steam_sell_net(sold_gross)
    await mark_sold(session, assetid, sold_gross)
    await CapitalRepo.apply(session, "wallet", account, net, ref_type="ORDER",
                            ref_id=assetid, note=f"sale {item_key}")
    pnl = net - Decimal(cost_basis)
    await session.commit()
    log.info("sale settled", assetid=assetid, gross=float(sold_gross),
             net=float(net), pnl=float(pnl))
    return {"gross": float(sold_gross), "net": float(net),
            "cost": float(cost_basis), "pnl": float(pnl)}


__all__ = [
    "AssetState", "AssetView", "register_acquisition", "mark_listed", "mark_sold",
    "tick", "view", "list_sellable", "settle_sale", "ORDER",
]
