"""平台注册表 + 凭证存取（keyring）.

keyring 键名:  <KEYRING_SERVICE>  /  venue:{ven}:{field}
例如:        steam-supply-bot      /  venue:buff:app_secret

app_key 这类非密值也一起进 keyring —— 统一管理，避免一半在 .env 一半在
keyring 的分裂状态。前端只回显掩码。
"""
from __future__ import annotations

import os
from decimal import Decimal

from app.config import settings
from app.core.logging import get_logger
from app.venues.adapters import ALL_VENUES
from app.venues.base import Cred, VenueAdapter, VenueResult, parse_price_any

log = get_logger("venues.registry")

REGISTRY: dict[str, VenueAdapter] = {v.ven: v for v in ALL_VENUES}


def get_adapter(venue: str) -> VenueAdapter | None:
    return REGISTRY.get((venue or "").strip().lower())


def list_venues() -> list[dict]:
    """给前端用：每个平台的元信息 + 是否已绑定."""
    out = []
    for v in ALL_VENUES:
        cred = load_creds(v.ven)
        bound = bool(cred) and not v.missing_fields(cred)
        out.append({**v.meta(), "bound": bound,
                    "bound_fields": sorted(k for k, val in cred.as_dict().items() if val)})
    return out


# ══════════════════════════════════════════════════════════
# keyring 存取
# ══════════════════════════════════════════════════════════
def _kr_key(venue: str, field: str) -> str:
    return f"venue:{venue}:{field}"


def _kr():
    try:
        import keyring

        return keyring
    except Exception:
        return None


def save_creds(venue: str, values: dict[str, str]) -> dict:
    """写凭证。空值不写（避免把已有值抹成空串）."""
    kr = _kr()
    adapter = get_adapter(venue)
    if adapter is None:
        return {"ok": False, "message": f"未知平台: {venue}"}
    if kr is None:
        return {"ok": False, "message": "keyring 不可用，无法安全存储凭证"}

    field_keys = {f.key for f in adapter.fields}
    saved = []
    for k, v in (values or {}).items():
        if k not in field_keys:
            continue
        v = (v or "").strip()
        if not v:
            continue
        try:
            kr.set_password(settings.KEYRING_SERVICE, _kr_key(venue, k), v)
            saved.append(k)
        except Exception as e:  # noqa: BLE001
            log.warning("keyring write failed", venue=venue, field=k, err=str(e)[:120])
            return {"ok": False, "message": f"写入 {k} 失败: {e}"}

    cred = load_creds(venue)
    miss = adapter.missing_fields(cred)
    if miss:
        return {"ok": False, "saved": saved,
                "message": f"已保存 {saved}，但仍缺少必填字段: {miss}"}
    log.info("venue creds saved", venue=venue, fields=saved)
    return {"ok": True, "saved": saved, "message": "已保存到 Windows 凭据管理器"}


def load_creds(venue: str) -> Cred:
    kr = _kr()
    adapter = get_adapter(venue)
    if kr is None or adapter is None:
        return Cred(venue=venue)
    vals: dict[str, str] = {}
    for f in adapter.fields:
        try:
            v = kr.get_password(settings.KEYRING_SERVICE, _kr_key(venue, f.key))
        except Exception:
            v = None
        if v:
            vals[f.key] = v
    return Cred(venue=venue, values=vals)


def delete_creds(venue: str) -> dict:
    kr = _kr()
    adapter = get_adapter(venue)
    if kr is None or adapter is None:
        return {"ok": False, "message": "keyring 不可用 / 未知平台"}
    n = 0
    for f in adapter.fields:
        try:
            kr.delete_password(settings.KEYRING_SERVICE, _kr_key(venue, f.key))
            n += 1
        except Exception:
            pass
    log.info("venue creds deleted", venue=venue, fields=n)
    return {"ok": True, "removed": n, "message": f"已删除 {n} 个字段"}


def masked_creds(venue: str) -> dict[str, str]:
    """前端展示用：secret 只给前 4 位 + 长度，绝不回传原文."""
    adapter = get_adapter(venue)
    cred = load_creds(venue)
    if adapter is None:
        return {}
    out: dict[str, str] = {}
    for f in adapter.fields:
        v = cred.get(f.key)
        if not v:
            continue
        if f.secret:
            out[f.key] = (v[:4] + "…" + f"({len(v)} 字符)") if len(v) > 8 else "已设置"
        else:
            out[f.key] = v if len(v) <= 40 else v[:38] + "…"
    return out


# ══════════════════════════════════════════════════════════
# 连通性测试
# ══════════════════════════════════════════════════════════
import asyncio  # noqa: E402


def test_venue_sync(venue: str, timeout: float = 15.0,
                    proxy: str | None = None) -> VenueResult:
    adapter = get_adapter(venue)
    if adapter is None:
        return VenueResult(False, venue, "cred", f"未知平台: {venue}")
    cred = load_creds(venue)
    proxy = proxy or os.environ.get("HTTP_PROXY") or os.environ.get("HTTPS_PROXY")
    try:
        return asyncio.run(adapter.test_connection(cred, timeout, proxy))
    except RuntimeError:
        # 已经在事件循环里（FastAPI 环境）→ 交由调用方用 async 版本
        raise


async def test_venue(venue: str, timeout: float = 15.0,
                     proxy: str | None = None) -> VenueResult:
    adapter = get_adapter(venue)
    if adapter is None:
        return VenueResult(False, venue, "cred", f"未知平台: {venue}")
    cred = load_creds(venue)
    return await adapter.test_connection(cred, timeout, proxy)


# ══════════════════════════════════════════════════════════
# 价格聚合
# ══════════════════════════════════════════════════════════
async def fetch_all_prices(names: list[str], venues: list[str] | None = None,
                           timeout: float = 15.0
                           ) -> dict[str, dict[str, Decimal]]:
    """并发拉多个平台的价格.

    返回 {venue: {market_hash_name: 最低价}}. 失败的平台直接不出现在结果里，
    上层按已成功的部分继续，不中断。
    """
    targets = venues or [v.ven for v in ALL_VENUES
                         if v.enabled and v.ven != "custom"]
    tasks = []
    for ven in targets:
        adapter = get_adapter(ven)
        if adapter is None:
            continue
        cred = load_creds(ven)
        if not cred or adapter.missing_fields(cred):
            continue
        tasks.append((ven, adapter.fetch_prices(cred, names, timeout)))

    out: dict[str, dict[str, Decimal]] = {}
    if not tasks:
        return out
    results = await asyncio.gather(*(t[1] for t in tasks), return_exceptions=True)
    for (ven, _), res in zip(tasks, results):
        if isinstance(res, Exception):
            log.warning("venue price batch failed", venue=ven, err=str(res)[:140])
            continue
        if res:
            out[ven] = res
    return out


async def best_third_party_prices(names: list[str],
                                  timeout: float = 15.0) -> dict[str, Decimal]:
    """跨平台取每件的最低价（A 线买入口径）."""
    per_venue = await fetch_all_prices(names, timeout=timeout)
    best: dict[str, Decimal] = {}
    for ven, prices in per_venue.items():
        for name, px in prices.items():
            if name not in best or px < best[name]:
                best[name] = px
    return best


__all__ = [
    "REGISTRY", "get_adapter", "list_venues", "save_creds", "load_creds",
    "delete_creds", "masked_creds", "test_venue", "test_venue_sync",
    "fetch_all_prices", "best_third_party_prices", "parse_price_any",
]
