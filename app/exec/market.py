"""Steam 市场交易接口.

卖出 POST /market/sellitem/   (assetid, amount=1, price=总价分, sessionid)
买入 POST /market/buyitem/    (subtotal/fee/total/currency/quantity/sessionid)
两者都必须带 Referer + X-Requested-With, 否则 403.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from app.collect.client import COMMUNITY, FetchResult, Forbidden, SteamClient, SteamError
from app.config import settings
from app.core.logging import get_logger
from app.core.money import cents, to_dec, yuan
from app.exec.auth import Session
from app.finance.fees import FeeSchedule, steam_sell_fee

log = get_logger("exec.market")

SELL_URL = f"{COMMUNITY}/market/sellitem/"
BUY_URL = f"{COMMUNITY}/market/buyitem/"
LISTINGS_URL = f"{COMMUNITY}/market/mylistings/render/"


class TradeRejected(SteamError):
    """Steam 明确拒绝 (业务层, 非 HTTP 层)."""

    def __init__(self, msg: str, code: str | None = None, raw: Any = None):
        super().__init__(msg)
        self.code = code
        self.raw = raw


@dataclass
class TradeResult:
    ok: bool
    http_status: int = 0
    needs_mobile_confirmation: bool = False
    needs_email_confirmation: bool = False
    order_id: str | None = None
    message: str | None = None
    raw: dict = field(default_factory=dict)
    dry_run: bool = False

    def as_dict(self) -> dict:
        return {
            "ok": self.ok, "http_status": self.http_status,
            "needs_mobile_confirmation": self.needs_mobile_confirmation,
            "needs_email_confirmation": self.needs_email_confirmation,
            "order_id": self.order_id, "message": self.message,
            "dry_run": self.dry_run,
        }


def _sessionid(sess: Session) -> str:
    sid = sess.client.cookies.get("sessionid") or ""
    if not sid:
        raise TradeRejected("sessionid missing", code="NO_SESSIONID")
    return sid


# ══════════════════════════════════════════════════════════
# 卖出
# ══════════════════════════════════════════════════════════
async def sell_item(
    sess: Session,
    assetid: str,
    price_cents: int,
    item_name: str | None = None,
    dry_run: bool = True,
) -> TradeResult:
    """挂单卖出. price_cents 为**买方看到的总价(分)**, 含 Steam 手续费."""
    if price_cents < 3:
        raise TradeRejected(f"price {price_cents} cents too low (min 3)", code="BAD_PRICE")
    if dry_run:
        gross = yuan(Decimal(price_cents) / 100)
        fee = steam_sell_fee(gross)
        log.info("DRY_RUN sell", assetid=assetid, price_cents=price_cents,
                 gross=float(gross), fee=float(fee), net=float(gross - fee))
        return TradeResult(ok=True, dry_run=True, message="dry_run", raw={
            "assetid": assetid, "price_cents": price_cents,
            "gross": float(gross), "fee": float(fee),
        })

    sid = _sessionid(sess)
    referer = (f"{COMMUNITY}/market/listings/{settings.STEAM_APPID}/"
               f"{_quote(item_name or '')}") if item_name else f"{COMMUNITY}/market/"
    form = {"sessionid": sid, "assetid": assetid, "amount": 1, "price": int(price_cents)}
    res: FetchResult = await sess.client.post(
        SELL_URL, data=form, referer=referer, expect_json=True, pace=True,
    )
    return _parse_sell(res)


def _parse_sell(res: FetchResult) -> TradeResult:
    if res.status == 403:
        raise Forbidden("sellitem 403")
    data = res.json_data if isinstance(res.json_data, dict) else {}
    if not data:
        raise TradeRejected(f"sellitem non-json response (http {res.status})",
                            raw=res.text[:400])
    if not data.get("success"):
        msg = data.get("message") or str(data)[:300]
        low = msg.lower()
        code = "REJECTED"
        if "two factor" in low or "mobile" in low:
            code = "NEEDS_MOBILE"
        elif "not tradable" in low or "cooldown" in low or "暂不可交易" in msg:
            code = "TRADE_HOLD"
        elif "too many" in low or "rate" in low:
            code = "RATE_LIMIT"
        raise TradeRejected(f"sellitem rejected: {msg}", code=code, raw=data)
    return TradeResult(
        ok=True, http_status=res.status,
        needs_mobile_confirmation=bool(data.get("needs_mobile_confirmation")),
        needs_email_confirmation=bool(data.get("needs_email_confirmation")),
        message="listed",
        raw={k: v for k, v in data.items() if k != "wallet_info"},
    )


# ══════════════════════════════════════════════════════════
# 买入
# ══════════════════════════════════════════════════════════
async def buy_item(
    sess: Session,
    subtotal_cents: int,
    fee_cents: int,
    qty: int = 1,
    item_name: str | None = None,
    listingid: str | None = None,
    dry_run: bool = True,
) -> TradeResult:
    """按挂单买入. total = subtotal + fee."""
    total = int(subtotal_cents) + int(fee_cents)
    if total <= 0:
        raise TradeRejected("buy total price must be positive", code="BAD_PRICE")
    if dry_run:
        log.info("DRY_RUN buy", total_cents=total, qty=qty, listingid=listingid,
                 item=_safe(item_name))
        return TradeResult(ok=True, dry_run=True, message="dry_run", raw={
            "total_cents": total, "subtotal_cents": subtotal_cents,
            "fee_cents": fee_cents, "qty": qty,
        })

    sid = _sessionid(sess)
    referer = (f"{COMMUNITY}/market/listings/{settings.STEAM_APPID}/"
               f"{_quote(item_name or '')}") if item_name else f"{COMMUNITY}/market/"
    form: dict[str, Any] = {
        "sessionid": sid,
        "currency": sess.currency,
        "subtotal": int(subtotal_cents),
        "fee": int(fee_cents),
        "total": total,
        "quantity": int(qty),
    }
    if listingid:
        form["listingid"] = str(listingid)
    res = await sess.client.post(BUY_URL, data=form, referer=referer,
                                 expect_json=True, pace=True)
    return _parse_buy(res)


def _parse_buy(res: FetchResult) -> TradeResult:
    if res.status == 403:
        raise Forbidden("buyitem 403")
    data = res.json_data if isinstance(res.json_data, dict) else {}
    if not data:
        raise TradeRejected(f"buyitem non-json (http {res.status})", raw=res.text[:400])
    ok = bool(data.get("success")) or bool(data.get("wallet_info"))
    if not ok:
        msg = data.get("message") or str(data)[:300]
        raise TradeRejected(f"buyitem rejected: {msg}", code="REJECTED", raw=data)
    order_id = None
    for k in ("transid", "tradeofferid", "orderid"):
        if data.get(k):
            order_id = str(data[k])
            break
    return TradeResult(
        ok=True, http_status=res.status, order_id=order_id,
        needs_mobile_confirmation=bool(data.get("needs_mobile_confirmation")),
        needs_email_confirmation=bool(data.get("needs_email_confirmation")),
        message="bought", raw={k: v for k, v in data.items() if k != "wallet_info"},
    )


# ══════════════════════════════════════════════════════════
# 我的挂单 / 库存
# ══════════════════════════════════════════════════════════
async def my_listings(sess: Session, start: int = 0) -> list[dict]:
    url = f"{LISTINGS_URL}?start={start}&count=100&norender=1"
    try:
        res = await sess.client.get(url, referer=f"{COMMUNITY}/market/", expect_json=True)
    except SteamError as e:
        log.info("mylistings failed", err=str(e)[:140])
        return []
    data = res.json_data or {}
    out = []
    for mid, node in (data.get("listings") or {}).items() if isinstance(data, dict) else []:
        out.append({
            "listingid": mid,
            "assetid": ((node.get("asset") or {}).get("id")
                        or (node.get("asset") or {}).get("assetid")),
            "price": node.get("price"),
            "fee": node.get("fee"),
            "publisher_fee": node.get("publisher_fee"),
            "converted_price": node.get("converted_price"),
            "converted_fee": node.get("converted_fee"),
            "name": (node.get("asset") or {}).get("name"),
        })
    return out


def listing_price_split(gross_cents: int, sched: FeeSchedule | None = None
                        ) -> tuple[int, int]:
    """总价分 → (卖家到手分, 手续费分). Steam 的 subtotal/fee 拆分."""
    s = sched or FeeSchedule()
    gross = Decimal(int(gross_cents)) / 100
    fee = steam_sell_fee(gross, s)
    fee_c = cents(fee)
    return max(0, int(gross_cents) - fee_c), fee_c


def _quote(name: str) -> str:
    from urllib.parse import quote

    return quote(name, safe="")


def _safe(name: str | None) -> str | None:
    if not name:
        return None
    return name[:60]


__all__ = [
    "sell_item", "buy_item", "my_listings", "listing_price_split", "TradeRejected",
    "TradeResult", "SELL_URL", "BUY_URL",
]
