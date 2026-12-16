"""网络恢复后自动同步余额与库存.

背景
----
这台机器到 Steam 是硬阻断（DNS 污染 + SNI 阻断），Python 和 Chromium
都连不上。用户装了加速器/代理之后，只要服务还在跑，就不该再让人手点按钮。

所以这里挂一个后台巡线：
  * 每 3 分钟探一次 steamcommunity.com 是否可达
  * 一旦可达，立刻跑一次 inventory_sync
  * 之后每 30 分钟刷一次（库存/余额会变）
  * 全程静默失败，不刷日志噪音
"""
from __future__ import annotations

import asyncio
import contextlib

import httpx

from app.config import settings
from app.core.logging import get_logger

log = get_logger("web.autosync")

PROBE_TIMEOUT = 8.0
PROBE_INTERVAL = 180          # 探测间隔（网络不通时）
SYNC_INTERVAL = 600           # 网络通了之后的重刷间隔（10 分钟）
PROBE_URL = "https://steamcommunity.com/market/?l=schinese"

_state = {"reachable": False, "last_sync": 0.0, "last_error": "",
          "runs": 0, "last_ok_at": 0.0, "next_in": 0}


def status() -> dict:
    st = dict(_state)
    import time as _t

    now = _t.time()
    if st.get("last_ok_at"):
        st["last_ok_ago"] = int(now - st["last_ok_at"])
        st["next_in"] = max(0, int(SYNC_INTERVAL - (now - st["last_ok_at"])))
    else:
        st["last_ok_ago"] = None
        st["next_in"] = PROBE_INTERVAL
    st["sync_interval"] = SYNC_INTERVAL
    return st


async def _reachable() -> tuple[bool, str]:
    proxy = settings.EGRESS_PROXY or None
    try:
        async with httpx.AsyncClient(timeout=PROBE_TIMEOUT, proxy=proxy,
                                     follow_redirects=False) as c:
            r = await c.get(PROBE_URL, headers={
                "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                               "AppleWebKit/537.36 (KHTML, like Gecko) "
                               "Chrome/158.0.0.0 Safari/537.36"),
            })
        if r.status_code in (200, 302):
            return True, ""
        return False, f"HTTP {r.status_code}"
    except Exception as e:  # noqa: BLE001
        return False, f"{type(e).__name__}: {str(e)[:80]}"


class _LightCtx:
    """轻量上下文：结构跟 TaskContext 一致，但 params 可写.

    不能继承 TaskContext —— 它的 `params` 是只读 property（转发到 task.params），
    赋值会抛 AttributeError。这里只实现 runner 用到的那几个成员。
    """

    def __init__(self, params: dict) -> None:  # noqa: D107
        self.params = dict(params)
        self.logs: list[str] = []

    def progress(self, p: float, message: str | None = None) -> None:  # noqa: D102
        pass

    def note(self, message: str) -> None:  # noqa: D102
        self.logs.append(message)

    def check_cancel(self) -> None:  # noqa: D102
        pass


async def _run_sync(account: str = "acc1") -> tuple[bool, str]:
    """直接调 runner 的实现，不经过任务队列（不占任务位）.

    注意：**不要传 appid**。传了会让 run_inventory_sync 只扫那一个 appid，
    结果就是用 42 件 CS2 覆盖掉全部游戏（112 件）的数据。
    """
    from app.web.runners import run_inventory_sync

    ctx = _LightCtx({"account": account})
    try:
        res = await run_inventory_sync(ctx)
        return (True,
                f"库存={res.get('inv_count')} 余额={res.get('wallet')} "
                f"账号={res.get('account_name')}")
    except Exception as e:  # noqa: BLE001
        return False, f"{type(e).__name__}: {str(e)[:100]}"


async def watch_forever() -> None:
    """后台巡线，直到进程结束。"""
    global _state
    # 启动时先等一会，别和 init 抢资源
    await asyncio.sleep(20)
    next_sync_at = 0.0

    while True:
        loop_t = asyncio.get_running_loop().time()
        try:
            ok, err = await _reachable()
            if ok != _state["reachable"]:
                if ok:
                    log.info("steam reachable again", event="autosync_up")
                else:
                    log.info("steam unreachable", event="autosync_down",
                             error=err)
                _state["reachable"] = ok
            if not ok:
                _state["last_error"] = err
                await asyncio.sleep(PROBE_INTERVAL)
                continue

            # 网络可用：到点就同步
            if loop_t >= next_sync_at:
                acct = getattr(settings, "AUTOSYNC_ACCOUNT", "") or "acc1"
                good, msg = await _run_sync(account=acct)
                _state["runs"] += 1
                if good:
                    import time as _tw

                    _state["last_sync"] = loop_t
                    _state["last_ok_at"] = _tw.time()
                    _state["last_error"] = ""
                    next_sync_at = loop_t + SYNC_INTERVAL
                    log.info("autosync ok", event="autosync_ok", detail=msg)
                else:
                    _state["last_error"] = msg
                    next_sync_at = loop_t + PROBE_INTERVAL
                    log.info("autosync failed", event="autosync_fail",
                             detail=msg)
            await asyncio.sleep(PROBE_INTERVAL if loop_t < next_sync_at else 5)
        except asyncio.CancelledError:
            log.info("autosync stopped", event="autosync_stop")
            raise
        except Exception as e:  # noqa: BLE001
            _state["last_error"] = f"{type(e).__name__}: {e}"
            await asyncio.sleep(PROBE_INTERVAL)


_task: asyncio.Task | None = None


def start() -> None:
    global _task
    if _task and not _task.done():
        return
    _task = asyncio.create_task(watch_forever(), name="autosync")


async def stop() -> None:
    global _task
    if _task and not _task.done():
        _task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await _task
    _task = None


__all__ = ["start", "stop", "status", "watch_forever"]
