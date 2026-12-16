"""第三方平台 API 绑定.

    GET    /api/venues                    列出平台 + 绑定状态（凭证掩码）
    POST   /api/venues/{venue}/bind       保存凭证（只进 keyring）
    POST   /api/venues/{venue}/test       连通性测试（分级诊断）
    DELETE /api/venues/{venue}            解绑
    GET    /api/venues/prices             跨平台价格（A 线买入价）

安全约定
--------
* 本服务只监听 127.0.0.1，且所有写操作要求 `X-Venue-Write: 1` 头 ——
  防止浏览器里别的页面用表单跨站打这些接口。
* 任何响应都不回传 app_secret 原文，只有掩码。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Header, HTTPException, Query
from pydantic import BaseModel, Field

from app.core.logging import get_logger
from app.venues import registry
from app.venues.base import VenueResult

log = get_logger("api.venues")

router = APIRouter(prefix="/api/venues", tags=["venues"])


def _require_local_write(x_venue_write: str | None) -> None:
    if (x_venue_write or "").strip() != "1":
        raise HTTPException(400, "缺少 X-Venue-Write: 1 头（写操作防护）")


class BindPayload(BaseModel):
    values: dict[str, str] = Field(default_factory=dict)


class TestPayload(BaseModel):
    timeout: float = 15.0
    proxy: str | None = None


# ══════════════════════════════════════════════════════════
@router.get("")
async def list_venues() -> dict:
    venues = registry.list_venues()
    for v in venues:
        v["masked"] = registry.masked_creds(v["venue"])
    return {"count": len(venues), "venues": venues}


@router.post("/{venue}/bind")
async def bind_venue(venue: str, payload: BindPayload,
                     x_venue_write: str | None = Header(default=None)) -> dict:
    _require_local_write(x_venue_write)
    adapter = registry.get_adapter(venue)
    if adapter is None:
        raise HTTPException(404, f"未知平台: {venue}")
    if not payload.values:
        raise HTTPException(400, "没有提交任何字段")

    saved = registry.save_creds(venue, payload.values)
    if not saved.get("ok"):
        return {"ok": False, "message": saved.get("message"),
                "saved": saved.get("saved", [])}

    # 保存成功后立刻测一次，把结果一起返回，省一次往返
    result = await registry.test_venue(venue)
    return {
        "ok": True,
        "message": saved["message"],
        "saved": saved.get("saved", []),
        "test": result.as_dict(),
        "masked": registry.masked_creds(venue),
    }


@router.post("/{venue}/test")
async def test_venue(venue: str, payload: TestPayload | None = None) -> dict:
    adapter = registry.get_adapter(venue)
    if adapter is None:
        raise HTTPException(404, f"未知平台: {venue}")
    p = payload or TestPayload()
    result: VenueResult = await registry.test_venue(venue, p.timeout, p.proxy)
    return result.as_dict()


@router.delete("/{venue}")
async def unbind_venue(venue: str,
                       x_venue_write: str | None = Header(default=None)) -> dict:
    _require_local_write(x_venue_write)
    adapter = registry.get_adapter(venue)
    if adapter is None:
        raise HTTPException(404, f"未知平台: {venue}")
    res = registry.delete_creds(venue)
    log.info("venue unbound via api", venue=venue)
    return res


@router.get("/prices")
async def venue_prices(names: str = Query(..., description="逗号分隔的 market_hash_name"),
                       timeout: float = 15.0) -> dict:
    name_list = [n.strip() for n in names.split(",") if n.strip()]
    if not name_list:
        raise HTTPException(400, "names 不能为空")
    per_venue = await registry.fetch_all_prices(name_list, timeout=timeout)
    best = await registry.best_third_party_prices(name_list, timeout=timeout)
    return {
        "requested": len(name_list),
        "per_venue": {k: {n: float(p) for n, p in v.items()}
                      for k, v in per_venue.items()},
        "best": {n: float(p) for n, p in best.items()},
        "venues_responded": sorted(per_venue),
    }


@router.get("/sign-preview/{venue}")
async def sign_preview(venue: str) -> dict:
    """把签名构造摊开 — 对着平台文档校准 SignSpec 时用."""
    adapter = registry.get_adapter(venue)
    if adapter is None:
        raise HTTPException(404, f"未知平台: {venue}")
    cred = registry.load_creds(venue)
    demo = not bool(cred)
    if demo:
        from app.venues.base import Cred

        cred = Cred(venue, {"app_key": "DEMO_KEY", "app_secret": "DEMO_SECRET"})
    query, headers, body = adapter._signed(cred, "GET", adapter.test_path, {"demo": "1"})
    return {
        "venue": venue, "name": adapter.name, "demo": demo,
        "test_path": adapter.test_path,
        "url": adapter.base_url.rstrip("/") + adapter.test_path,
        "sign_spec": adapter.meta()["sign"],
        "query": query,
        "headers": {k: v for k, v in headers.items() if k.lower() != "authorization"},
        "body": body,
        "hint": "对照平台文档核对字段名与拼接顺序；改 app/venues/adapters.py 里的 SignSpec",
    }


__all__ = ["router"]
