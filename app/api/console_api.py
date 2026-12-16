"""Web 控制台 API —— 把终端里能做的事全部搬到浏览器.

    GET    /api/console/state        总览（环境/数据/账号/任务）
    POST   /api/console/init         初始化
    GET    /api/console/tasks        任务列表
    POST   /api/console/tasks/{kind} 启动任务
    GET    /api/console/tasks/{id}   任务详情（含日志）
    POST   /api/console/tasks/{id}/cancel  取消
    GET    /api/console/accounts     账号列表与状态
    POST   /api/console/accounts/bind      绑定 cookie（替代终端 bind）
    POST   /api/console/accounts/check     在线校验
    DELETE /api/console/accounts/{name}    解绑
    GET    /api/console/config       当前生效参数
    POST   /api/console/config       修改部分运行参数（写 .env）
    POST   /api/console/shutdown     关闭服务
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import sqlite3
from pathlib import Path
from typing import Any

from fastapi import APIRouter, File, Form, Header, HTTPException, UploadFile
from pydantic import BaseModel, Field

from app.config import BASE_DIR, reload_settings, settings
from app.core.cookies import cookie_status
from app.core.cookies import COOKIE_KEYS, currency_label
from app.core.logging import get_logger
from app.db.base import DB
from app.web import runners  # noqa: F401  导入即注册任务
from app.web.tasks import get_manager

log = get_logger("web.api")

router = APIRouter(prefix="/api/console", tags=["console"])

MGR = get_manager()


def _require_local_write(x_venue_write: str | None) -> None:
    """写操作防护：扩展发请求时必须带 X-Venue-Write: 1.

    这样网页里的脚本没法用 form / fetch 跨站打本地接口
    （即使猜到端口，也过不了这道头检查）。
    """
    if (x_venue_write or '').strip() != '1':
        raise HTTPException(400, '缺少 X-Venue-Write: 1 头（写操作防护）')


# ══════════════════════════════════════════════════════════
# 只读：本地 SQLite 快速统计（不走 async 引擎）
# ══════════════════════════════════════════════════════════
def _db_stats() -> dict:
    p = BASE_DIR / "data" / "steam.db"
    out: dict[str, Any] = {"exists": p.exists(), "ticks": 0, "items": 0,
                           "orders": 0, "assets": {}, "partitions": 0}
    if not p.exists():
        return out
    try:
        con = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=3)
        cur = con.cursor()
        cur.execute("SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name LIKE 'price_tick_%'")
        parts = [r[0] for r in cur.fetchall()]
        out["partitions"] = len(parts)
        total = 0
        for t in parts:
            try:
                cur.execute(f"SELECT COUNT(*) FROM {t}")
                total += int(cur.fetchone()[0] or 0)
            except Exception:
                pass
        out["ticks"] = total
        for tbl, key in (("item", "items"), ("order_log", "orders")):
            try:
                cur.execute(f"SELECT COUNT(*) FROM {tbl}")
                out[key] = int(cur.fetchone()[0] or 0)
            except Exception:
                pass
        try:
            cur.execute("SELECT state, COUNT(*) FROM asset GROUP BY state")
            out["assets"] = {k: int(v) for k, v in cur.fetchall()}
        except Exception:
            pass
        con.close()
    except Exception:
        pass
    return out


def _accounts() -> list[dict]:
    import keyring

    from app.risk.fingerprint import FingerprintRegistry

    reg = FingerprintRegistry.load()
    out = []
    for env in reg.all(enabled_only=False):
        have = {}
        for k in COOKIE_KEYS:
            try:
                have[k] = bool(keyring.get_password(settings.KEYRING_SERVICE,
                                                    f"{env.account}:{k}"))
            except Exception:
                have[k] = False
        out.append({
            "account": env.account,
            "proxy_id": env.proxy_id,
            "proxy_url": env.proxy_url,
            "user_agent": (env.user_agent or "")[:60],
            "timezone": env.timezone,
            "enabled": env.enabled,
            "cookies_present": sum(1 for v in have.values() if v),
            "cookies_total": len(COOKIE_KEYS),
            "ready": all(have.values()),
        })
    return out


# ══════════════════════════════════════════════════════════
# 总览
# ══════════════════════════════════════════════════════════
@router.get("/state")
async def console_state() -> dict:
    from app.venues.registry import list_venues

    stats = _db_stats()
    accounts = _accounts()
    venues = list_venues()
    running = [t.as_dict(with_logs=False) for t in MGR.running()]
    return {
        "env": {
            "dry_run": settings.DRY_RUN,
            "db": settings.DB_URL.split("://")[0],
            "appid": settings.STEAM_APPID,
            "currency": settings.STEAM_CURRENCY,
            "keyring_service": settings.KEYRING_SERVICE,
            "data_dir": str(BASE_DIR / "data"),
        },
        "db": stats,
        "accounts": accounts,
        "accounts_ready": sum(1 for a in accounts if a["ready"]),
        "venues": {
            "total": len(venues),
            "bound": sum(1 for v in venues if v["bound"]),
            "names": [v["name"] for v in venues if v["bound"]],
        },
        "fees": {
            "steam": float(settings.steam_sell_fee_rate),
            "platform": float(settings.PLATFORM_FEE),
            "balance_discount": float(settings.BALANCE_DISCOUNT),
            "daily_rate": float(settings.DAILY_RATE),
            "hold_days": settings.HOLD_DAYS,
            "min_roi": float(settings.MIN_ROI),
            "min_annualized": float(settings.MIN_ANNUALIZED),
        },
        "capital": {
            "cash": float(settings.CAPITAL_CASH),
            "wallet": float(settings.CAPITAL_WALLET),
        },
        "running_tasks": running,
        "task_kinds": {k: v[1] for k, v in MGR.RUNNERS.items()},
    }


# ══════════════════════════════════════════════════════════
# 任务
# ══════════════════════════════════════════════════════════
class StartTaskPayload(BaseModel):
    params: dict[str, Any] = Field(default_factory=dict)


@router.get("/tasks")
async def list_tasks(limit: int = 20, kind: str | None = None) -> dict:
    items = MGR.list(limit=limit, kind=kind)
    return {"count": len(items), "tasks": [t.as_dict(with_logs=False) for t in items],
            "running": [t.id for t in MGR.running()]}


@router.post("/tasks/{kind}")
async def start_task(kind: str, payload: StartTaskPayload | None = None) -> dict:
    if kind not in MGR.RUNNERS:
        raise HTTPException(404, f"未知任务类型: {kind}")
    try:
        task = await MGR.start(kind, (payload.params if payload else {}) or {})
    except RuntimeError as e:
        raise HTTPException(409, str(e))
    log.info("task started", kind=kind, task=task.id)
    return task.as_dict(with_logs=False)


@router.get("/tasks/{task_id}")
async def get_task(task_id: str, log_tail: int = 200) -> dict:
    t = MGR.get(task_id)
    if t is None:
        raise HTTPException(404, "任务不存在")
    return t.as_dict(with_logs=True, log_tail=log_tail)


@router.post("/tasks/{task_id}/cancel")
async def cancel_task(task_id: str) -> dict:
    ok = await MGR.cancel(task_id)
    return {"ok": ok, "message": "已请求取消" if ok else "任务不存在或已结束"}


# ══════════════════════════════════════════════════════════
# 账号
# ══════════════════════════════════════════════════════════
class BindPayload(BaseModel):
    account: str = "acc1"
    steam_login_secure: str = ""
    sessionid: str = ""
    browserid: str = ""
    proxy: str | None = None
    force: bool = False
    skip_verify: bool = False
    cookie_header: str = ""      # 整段粘贴（Cookie 请求头 / JSON），优先于上面三个字段


@router.get("/accounts")
async def list_accounts() -> dict:
    accs = _accounts()
    return {"count": len(accs), "accounts": accs,
            "ready": sum(1 for a in accs if a["ready"])}


class CookieParsePayload(BaseModel):
    text: str = ""


@router.post("/accounts/cookie-parse")
async def cookie_parse(payload: CookieParsePayload) -> dict:
    """把整段粘贴解析成 3 个 cookie，只回长度不回值（预览用）."""
    from app.core.cookie_parse import extract_steam_cookies, parse_cookie_any

    got, missing = extract_steam_cookies(payload.text)
    return {
        "ok": not missing,
        "found": {k: len(v) for k, v in got.items()},
        "missing": missing,
        "total_parsed": len(parse_cookie_any(payload.text)),
        "hint": ("解析成功，可以点「绑定」" if not missing else
                 f"缺少 {missing} —— 确认复制的是 steamcommunity.com 的 Cookie 头"),
    }


class SnapshotPayload(BaseModel):
    """扩展从浏览器里读到的余额与库存."""
    account: str = "acc1"
    steamid: str | None = None
    wallet: float | None = None
    currency: int | None = None
    inv_count: int | None = None      # None = 本次没读到，不覆盖旧值
    inv_tradable: int | None = None
    inv_marketable: int | None = None
    inv_value: float | None = None
    items: list[dict] = Field(default_factory=list)
    source: str = "extension"


@router.post("/accounts/raw-snapshot")
async def push_snapshot(payload: SnapshotPayload,
                        x_venue_write: str | None = Header(default=None)) -> dict:
    """接收扩展推来的余额/库存快照，落库并回显."""
    _require_local_write(x_venue_write)
    from collections import Counter

    from app.db.repo import SnapshotRepo

    # 按品类粗分（用 market_hash_name 里的关键词猜，够看个大概）
    cats: Counter = Counter()
    for it in (payload.items or [])[:5000]:
        name = str(it.get("market_hash_name") or it.get("name") or "")
        low = name.lower()
        if "★" in name or "knife" in low or "karambit" in low or "bayonet" in low:
            cat = "knife"
        elif "gloves" in low or "wraps" in low:
            cat = "gloves"
        elif "sticker" in low or "贴纸" in name:
            cat = "sticker"
        elif "awp" in low or "rifle" in low or "ak-47" in low or "m4" in low:
            cat = "rifle"
        elif "pistol" in low or "glock" in low or "usp" in low or "deagle" in low:
            cat = "pistol"
        else:
            cat = "misc"
        cats[cat] += 1

    async with DB.session() as sess:
        sid = await SnapshotRepo.add(
            sess, account=payload.account, steamid=payload.steamid,
            wallet=payload.wallet, currency=payload.currency,
            inv_count=payload.inv_count or 0,
            inv_tradable=payload.inv_tradable or 0,
            inv_marketable=payload.inv_marketable or 0,
            inv_value=payload.inv_value,
            source=payload.source,
            detail={"cats": dict(cats), "items_sample": len(payload.items or [])},
        )
        await sess.commit()
        latest = await SnapshotRepo.latest(sess, payload.account)

    log.info("snapshot stored", account=payload.account,
             wallet=payload.wallet, inv=payload.inv_count)
    return {"ok": True, "snapshot_id": sid, "latest": latest}


# Steam 物品图标：内存缓存（key → (bytes, content_type)）
_IMG_CACHE: dict[str, tuple[bytes, str]] = {}
_IMG_CACHE_MAX = 600


@router.get("/img")
async def proxy_image(k: str, s: str = "256fx256f") -> Any:
    """物品图标反代.

    为什么不直接让浏览器请求 CDN：浏览器侧的图片请求不一定走代理
    （Clash 分流规则可能把 steamstatic.com 判成直连），结果就是大片空白卡片。
    这里由后端用 EGRESS_PROXY 拉好再返回，浏览器只跟 127.0.0.1 打交道。
    """
    import httpx
    from fastapi.responses import Response

    if not k or len(k) > 400:
        raise HTTPException(400, "bad image key")
    if s not in ("128fx128f", "256fx256f", "512fx512f", "360fx360f"):
        s = "256fx256f"

    cache_key = f"{k}:{s}"
    hit = _IMG_CACHE.get(cache_key)
    if hit:
        return Response(hit[0], media_type=hit[1], headers={
            "Cache-Control": "public, max-age=604800", "X-Img-Cache": "hit"})

    url = f"https://community.steamstatic.com/economy/image/{k}/{s}"
    try:
        async with httpx.AsyncClient(
                proxy=settings.EGRESS_PROXY or None, timeout=15,
                follow_redirects=True) as c:
            r = await c.get(url, headers={
                "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                               "AppleWebKit/537.36 (KHTML, like Gecko) "
                               "Chrome/158.0.0.0 Safari/537.36"),
                "Accept": "image/avif,image/webp,image/*,*/*",
            })
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"图片拉取失败: {type(e).__name__}")

    if r.status_code != 200 or not r.content:
        raise HTTPException(404, f"图片不存在（HTTP {r.status_code}）")

    ct = r.headers.get("content-type", "image/png")
    if len(_IMG_CACHE) >= _IMG_CACHE_MAX:
        # 简单淘汰：清掉最早的四分之一
        for kk in list(_IMG_CACHE)[: _IMG_CACHE_MAX // 4]:
            _IMG_CACHE.pop(kk, None)
    _IMG_CACHE[cache_key] = (r.content, ct)
    return Response(r.content, media_type=ct, headers={
        "Cache-Control": "public, max-age=604800", "X-Img-Cache": "miss"})


# ══════════════════════════════════════════════════════════
# 通知：站内列表 + 通道状态 + 手动测试
# ══════════════════════════════════════════════════════════
# ══════════════════════════════════════════════════════════
# 模拟交易（纸面仓）
# ══════════════════════════════════════════════════════════
@router.get("/paper/overview")
async def paper_overview() -> dict:
    """模拟仓总览：持仓 + 已结算 + 统计 + 权益曲线."""
    import time

    from app.db.repo import TickRepo
    from app.web.paper import PAPER_CAPITAL, PaperRepo

    async with DB.session() as s:
        opened = await PaperRepo.open_positions(s)
        settled = await PaperRepo.settled(s)
        stats = await PaperRepo.stats(s)
        frozen = await PaperRepo.frozen_capital(s)

    now = int(time.time())
    # 给每个持仓补当前价、浮动盈亏、剩余天数
    async with DB.session() as s:
        for r in opened:
            try:
                row = await TickRepo.latest(s, r["item_key"])
            except Exception:
                row = None
            cur = None
            if row:
                v = row.get("lowest_price") or row.get("median_price")
                if v:
                    cur = float(v)
            r["current_price"] = cur
            cost = int(r.get("buy_total_cents") or 0)
            if cur and cost:
                from app.finance.fees import steam_sell_fee
                from app.core.money import D

                gross = D(str(cur))
                fee = steam_sell_fee(gross)
                net = float(gross - fee) * int(r["qty"])
                r["float_pnl"] = net - cost / 100
                r["float_pct"] = (net * 100 - cost) / cost if cost else 0.0
            else:
                r["float_pnl"] = None
                r["float_pct"] = None
            left = int(r.get("hold_until") or 0) - now
            r["days_left"] = max(0, left // 86400)
            r["hours_left"] = max(0, (left % 86400) // 3600)
            r["progress"] = (1 - left / (int(r.get("hold_until") or 0)
                                         - int(r.get("ts_open") or 1))) if left > 0 else 1.0
            r["mature"] = left <= 0

    return {
        "capital": float(PAPER_CAPITAL), "frozen": float(frozen),
        "available": float(PAPER_CAPITAL - frozen),
        "open": opened, "settled": settled, "stats": stats,
    }


@router.get("/paper/settled")
async def paper_settled(limit: int = 100) -> dict:
    from app.web.paper import PaperRepo

    async with DB.session() as s:
        rows = await PaperRepo.settled(s)
    return {"items": list(reversed(rows))[:limit]}


@router.get("/notify/list")
async def notify_list(after: int = 0, limit: int = 50) -> dict:
    from app.web.notify_bus import list_since, unread_count

    return {"items": list_since(after, limit), "unread": unread_count()}


@router.post("/notify/read")
async def notify_read(payload: dict | None = None) -> dict:
    from app.web.notify_bus import mark_read

    ids = (payload or {}).get("ids")
    return {"marked": mark_read(ids)}


@router.get("/notify/channels")
async def notify_channels() -> dict:
    from app.risk.notify2 import get_dispatcher

    d = get_dispatcher().reload()
    return {"channels": d.status()}


@router.post("/notify/test")
async def notify_test(payload: dict | None = None) -> dict:
    from app.risk.notify2 import notify

    title = (payload or {}).get("title") or "测试通知"
    body = (payload or {}).get("body") or "这是一条来自 Steam Supply Bot 的测试消息"
    res = await notify(title, body, kind="info", data={"test": True})
    return {"results": res}


@router.get("/autosync")
async def autosync_status() -> dict:
    """后台自动同步的当前状态（网络是否可达 / 上次成功时间）."""
    from app.web import autosync

    st = dict(autosync.status())
    st["hint"] = ("Steam 可达，已自动同步" if st.get("reachable")
                   else "Steam 不可达 —— 检查 Clash/代理后会自动重试并同步")
    return st


@router.get("/accounts/raw-snapshot")
async def get_snapshot(account: str | None = None, history: int = 0) -> dict:
    """读回最近一次快照（或历史）."""
    from app.db.repo import SnapshotRepo

    async with DB.session() as sess:
        latest = await SnapshotRepo.latest(sess, account)
        hist = await SnapshotRepo.history(sess, account, history) if history else []
    return {"latest": latest, "history": hist}


@router.post("/accounts/bind")
async def bind_account(payload: BindPayload) -> dict:
    """绑定 Steam cookie —— 与终端 `bind_account.py bind` 完全等价.

    接口立刻返回 task_id，前端轮询任务状态等结果（验证要发真实请求，
    不能阻塞 HTTP 响应）。
    """
    if (payload.cookie_header or "").strip():
        from app.core.cookie_parse import extract_steam_cookies

        cookies, missing = extract_steam_cookies(payload.cookie_header)
        if missing:
            raise HTTPException(
                400, f"粘贴的内容里缺少: {missing}。"
                     f"确认复制的是 steamcommunity.com 的 Cookie 请求头")
    else:
        cookies = {
            "steamLoginSecure": payload.steam_login_secure,
            "sessionid": payload.sessionid,
            "browserid": payload.browserid,
        }
        empty = [k for k, v in cookies.items() if not (v or "").strip()]
        if empty:
            raise HTTPException(400, f"缺少 cookie 字段: {empty}")
    task = await MGR.start("account_bind", {
        "account": payload.account, "cookies": cookies,
        "proxy": payload.proxy, "force": payload.force,
        "skip_verify": payload.skip_verify,
    })
    return task.as_dict(with_logs=False)


@router.post("/accounts/check")
async def check_accounts(account: str | None = None) -> dict:
    task = await MGR.start("account_check",
                           {"account": account} if account else {})
    return task.as_dict(with_logs=False)


class ImportBrowserPayload(BaseModel):
    account: str = "acc1"
    proxy: str | None = None
    wait_seconds: int = 0
    write: bool = True
    pick: str | None = None


@router.get("/accounts/browser-scan")
async def browser_scan() -> dict:
    """扫一遍本机浏览器，看有没有可用的 Steam cookie（不写入）."""
    from app.core.browser_import import diag_hint, scan

    res = await asyncio.get_running_loop().run_in_executor(None, scan)
    return {**res.as_dict(), "hint": diag_hint(res)}


@router.post("/accounts/import-browser")
async def import_from_browser(payload: ImportBrowserPayload) -> dict:
    """从本机浏览器直接导入（异步任务：可能要等浏览器关闭）."""
    task = await MGR.start("account_import_browser", {
        "account": payload.account, "proxy": payload.proxy,
        "wait_seconds": payload.wait_seconds, "write": payload.write,
        "pick": payload.pick,
    })
    return task.as_dict(with_logs=False)


@router.post("/accounts/import-har")
async def import_har(
    file: UploadFile = File(...),
    account: str = Form("acc1"),
    proxy: str = Form(""),
    bind: bool = Form(True),
) -> dict:
    """从 DevTools 导出的 HAR 里提取 Steam cookie.

    用户只要：F12 → Network → 右键任一请求 → Save all as HAR with content，
    然后把文件拖进来。比手工复制一千多字符的 JWT 可靠。
    """
    import tempfile

    from app.core.har_parse import har_hint, harvest

    raw = await file.read()
    if not raw:
        raise HTTPException(400, "文件是空的")
    if len(raw) > 60 * 1024 * 1024:
        raise HTTPException(400, "HAR 超过 60MB，请在 DevTools 里只导出必要条目")

    tmp = Path(tempfile.mkdtemp(prefix="har_")) / "u.har"
    try:
        tmp.write_bytes(raw)
        res = harvest(tmp)
    except json.JSONDecodeError as e:
        raise HTTPException(400, f"不是合法的 HAR JSON: {e}")
    except Exception as e:  # noqa: BLE001
        raise HTTPException(400, f"解析失败: {type(e).__name__}: {e}")
    finally:
        shutil.rmtree(tmp.parent, ignore_errors=True)

    cookies = res["cookies"]
    out = {
        "ok": not res["missing"],
        "found": {k: len(v) for k, v in cookies.items()},
        "sources": res["sources"],
        "missing": res["missing"],
        "stats": res["stats"],
        "hint": har_hint(res),
        "bound": False,
    }
    if res["missing"] or not bind:
        return out

    # 有完整 cookie → 起一个绑定任务（走和粘贴一样的验证/写入路径）
    task = await MGR.start("account_bind", {
        "account": account, "cookies": cookies,
        "proxy": proxy or None, "force": False, "skip_verify": False,
    })
    out["bound"] = True
    out["task"] = task.as_dict(with_logs=False)
    return out


@router.delete("/accounts/{account}")
async def unbind_account(account: str) -> dict:
    import keyring

    removed = 0
    for k in COOKIE_KEYS:
        try:
            keyring.delete_password(settings.KEYRING_SERVICE, f"{account}:{k}")
            removed += 1
        except Exception:
            pass
    log.info("account unbound via web", account=account, fields=removed)
    return {"ok": True, "account": account, "removed": removed,
            "message": f"已删除 {removed} 个 cookie 字段"}


# ══════════════════════════════════════════════════════════
# 配置
# ══════════════════════════════════════════════════════════
EDITABLE = {
    "DRY_RUN": bool,
    "CAPITAL_CASH": float,
    "CAPITAL_WALLET": float,
    "DAILY_RATE": float,
    "MIN_ROI": float,
    "MIN_ANNUALIZED": float,
    "MIN_LIQUIDITY": float,
    "BALANCE_DISCOUNT": float,
    "MAX_SINGLE_ITEM_PCT": float,
    "MAX_CATEGORY_PCT": float,
    "MAX_POSITIONS": int,
    "CASH_BUFFER_PCT": float,
    "STEAM_CURRENCY": int,
    "GLOBAL_RATE_PER_MIN": int,
    "WEBHOOK_URL": str,
    "WEBHOOK_ENABLED": bool,
}
ENV_LINE = {k: k for k in EDITABLE}


@router.get("/config")
async def get_config() -> dict:
    env_path = BASE_DIR / ".env"
    cur = {k: getattr(settings, k) for k in EDITABLE}
    return {
        "config": {k: (float(v) if isinstance(v, type(settings.MIN_ROI)) else v)
                   for k, v in cur.items()},
        "editable": {k: t.__name__ for k, t in EDITABLE.items()},
        "env_file": str(env_path),
        "env_exists": env_path.exists(),
    }


class ConfigPayload(BaseModel):
    values: dict[str, Any] = Field(default_factory=dict)


@router.post("/config")
async def set_config(payload: ConfigPayload) -> dict:
    """把改动写回 .env（只改白名单里的键，其他保持原样）."""
    env_path = BASE_DIR / ".env"
    if not env_path.exists():
        if (BASE_DIR / ".env.example").exists():
            env_path.write_text(
                (BASE_DIR / ".env.example").read_text("utf-8"), "utf-8")
        else:
            env_path.write_text("", "utf-8")

    lines = env_path.read_text("utf-8").splitlines()
    changed: dict[str, Any] = {}

    for key, val in (payload.values or {}).items():
        if key not in EDITABLE:
            continue
        try:
            cast = EDITABLE[key]
            if cast is bool:
                v = val if isinstance(val, bool) else \
                    str(val).strip().lower() in ("1", "true", "yes", "on")
                text = "true" if v else "false"
            elif cast is int:
                v = int(val)
                text = str(v)
            elif cast is float:
                v = float(val)
                text = repr(v)
            else:
                v = str(val)
                text = v
        except Exception:
            raise HTTPException(400, f"{key} 的值不合法: {val!r}")
        changed[key] = v

        found = False
        for i, line in enumerate(lines):
            s = line.strip()
            if s.startswith("#") or "=" not in s:
                continue
            if s.split("=", 1)[0].strip() == key:
                lines[i] = f"{key}={text}"
                found = True
                break
        if not found:
            lines.append(f"{key}={text}")

    env_path.write_text("\n".join(lines) + "\n", "utf-8")
    new = reload_settings()
    log.info("config updated via web", keys=list(changed))
    return {
        "ok": True, "changed": changed, "env_file": str(env_path),
        "applied": {k: getattr(new, k) for k in changed},
        "note": "已写入 .env 并热加载；已在执行中的任务仍用启动时的参数",
    }


# ══════════════════════════════════════════════════════════
# 关闭服务
# ══════════════════════════════════════════════════════════
SHUTDOWN_FLAG = BASE_DIR / "data" / ".shutdown_requested"


@router.post("/shutdown")
async def shutdown() -> dict:
    """请求关闭服务（前端显示 "已关闭"，进程自行退出）."""
    log.warning("shutdown requested via web")
    SHUTDOWN_FLAG.parent.mkdir(parents=True, exist_ok=True)
    SHUTDOWN_FLAG.write_text("1", "utf-8")

    async def _die() -> None:
        await asyncio.sleep(0.6)
        await MGR.shutdown()
        os.kill(os.getpid(), signal.SIGTERM) if os.name != "nt" else os._exit(0)

    asyncio.create_task(_die())
    return {"ok": True, "message": "服务正在关闭，可以关闭这个页面了"}


__all__ = ["router", "SHUTDOWN_FLAG"]
