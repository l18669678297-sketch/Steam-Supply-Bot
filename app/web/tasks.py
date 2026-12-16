"""Web 后台任务系统.

为什么需要它
------------
采集真实行情要跑几十分钟，回测要几秒到几十秒，执行要逐笔下单 ——
这些都不能塞进一个 HTTP 请求里同步跑（浏览器会超时，用户会以为卡死）。

所以：
  * 每个操作是一个 Task，在后台 asyncio.Task 里跑
  * 前端轮询 /api/tasks/{id} 拿进度和日志
  * 支持取消（真的 cancel 掉协程，不是只改个标志位）
  * 日志用 logging.Handler 挂到根 logger 上，实时进任务缓冲区

设计上的取舍
------------
任务直接在**同进程**跑（不是 subprocess），好处是：
  * 能拿到结构化结果，不用解析 CLI 的 stdout
  * 取消是真的取消
  * 不用处理跨进程的编码/管道问题
代价是任务共享事件循环 —— 所以所有 runner 内部必须 await，不能有长阻塞调用。
"""
from __future__ import annotations

import asyncio
import logging
import time
import traceback
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Awaitable, Callable

from app.core.logging import get_logger

log = get_logger("web.tasks")

MAX_LOG_LINES = 400          # 单任务日志环形缓冲
MAX_TASKS_KEPT = 60          # 任务表上限（超出淘汰最老的已完成任务）


# ══════════════════════════════════════════════════════════
# 日志捕获
# ══════════════════════════════════════════════════════════
class TaskLogHandler(logging.Handler):
    """把日志记录塞进指定任务的环形缓冲."""

    def __init__(self, task: "Task"):
        super().__init__(level=logging.INFO)
        self.task = task

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = record.getMessage()
            if record.exc_info:
                msg += " | " + "".join(
                    traceback.format_exception_only(*record.exc_info[:2])
                ).strip()
            fields = getattr(record, "extra_fields", None)
            if isinstance(fields, dict) and fields:
                extra = " ".join(
                    f"{k}={v}" for k, v in fields.items()
                    if k not in ("trace", "account")
                )
                if extra:
                    msg = f"{msg}  [{extra}]"
            self.task.append_log(record.levelname, msg)
        except Exception:
            pass


# ══════════════════════════════════════════════════════════
# 任务
# ══════════════════════════════════════════════════════════
@dataclass
class Task:
    kind: str
    params: dict[str, Any] = field(default_factory=dict)
    title: str = ""
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    status: str = "pending"          # pending|running|done|failed|cancelled
    progress: float = 0.0
    message: str = ""
    result: dict[str, Any] = field(default_factory=dict)
    error: str = ""
    created_at: float = field(default_factory=time.time)
    started_at: float = 0.0
    finished_at: float = 0.0
    logs: deque = field(default_factory=lambda: deque(maxlen=MAX_LOG_LINES))
    _handle: asyncio.Task | None = None
    _cancelled: bool = False

    # ── 给 runner 用的接口 ──
    def append_log(self, level: str, msg: str) -> None:
        self.logs.append({
            "t": round(time.time() - (self.started_at or self.created_at), 2),
            "level": level,
            "msg": msg[:600],
        })

    def note(self, message: str) -> None:
        self.message = message
        self.append_log("INFO", message)

    def set_progress(self, p: float, message: str | None = None) -> None:
        self.progress = max(0.0, min(1.0, float(p)))
        if message:
            self.message = message
            self.append_log("INFO", message)

    @property
    def elapsed(self) -> float:
        end = self.finished_at or time.time()
        return round(end - (self.started_at or self.created_at), 2)

    @property
    def running(self) -> bool:
        return self.status in ("pending", "running")

    def as_dict(self, with_logs: bool = True, log_tail: int = MAX_LOG_LINES) -> dict:
        d = {
            "id": self.id, "kind": self.kind, "title": self.title,
            "status": self.status, "progress": round(self.progress, 4),
            "message": self.message, "error": self.error,
            "elapsed": self.elapsed, "params": self.params,
            "created_at": self.created_at, "result": self.result,
            "log_count": len(self.logs),
        }
        if with_logs:
            d["logs"] = list(self.logs)[-log_tail:]
        return d


@dataclass
class TaskContext:
    """传给 runner，用来汇报进度 / 检查取消."""
    task: Task

    def progress(self, p: float, message: str | None = None) -> None:
        if self.task._cancelled:
            raise asyncio.CancelledError("cancelled by user")
        self.task.set_progress(p, message)

    def note(self, message: str) -> None:
        self.task.note(message)

    @property
    def params(self) -> dict:
        return self.task.params

    def check_cancel(self) -> None:
        if self.task._cancelled:
            raise asyncio.CancelledError("cancelled by user")


Runner = Callable[[TaskContext], Awaitable[dict[str, Any]]]


class TaskManager:
    """全局任务表（单进程内存）."""

    def __init__(self) -> None:
        self._tasks: dict[str, Task] = {}
        self._by_kind: dict[str, str] = {}      # 独占型任务: kind → task_id
        self._lock = asyncio.Lock()

    # ── 注册 runner ──
    RUNNERS: dict[str, tuple[Runner, str, bool]] = {}
    # kind → (runner, 显示名, 是否独占)

    @classmethod
    def register(cls, kind: str, title: str, exclusive: bool = True,
                 runner: Runner | None = None):
        def deco(fn: Runner) -> Runner:
            cls.RUNNERS[kind] = (fn, title, exclusive)
            return fn

        return deco(runner) if runner else deco

    # ── 生命周期 ──
    async def start(self, kind: str, params: dict[str, Any] | None = None) -> Task:
        if kind not in self.RUNNERS:
            raise ValueError(f"未知任务类型: {kind}")
        runner, title, exclusive = self.RUNNERS[kind]
        params = params or {}

        async with self._lock:
            if exclusive:
                cur_id = self._by_kind.get(kind)
                cur = self._tasks.get(cur_id) if cur_id else None
                if cur and cur.running:
                    raise RuntimeError(
                        f"「{title}」正在运行中（{cur.id}），等它结束或先取消"
                    )
            task = Task(kind=kind, params=params, title=title)
            self._tasks[task.id] = task
            if exclusive:
                self._by_kind[kind] = task.id
            self._gc()

        task._handle = asyncio.create_task(self._run(task, runner))
        return task

    async def _run(self, task: Task, runner: Runner) -> None:
        task.status = "running"
        task.started_at = time.time()
        handler = TaskLogHandler(task)
        root = logging.getLogger()
        root.addHandler(handler)
        task.append_log("INFO", f"任务开始: {task.title}  参数={task.params}")
        try:
            result = await runner(TaskContext(task=task))
            task.result = result or {}
            if task._cancelled:
                task.status = "cancelled"
                task.message = "已取消"
            else:
                task.status = "done"
                task.progress = 1.0
                task.message = task.message or "完成"
                task.append_log("INFO", "任务完成")
        except asyncio.CancelledError:
            task.status = "cancelled"
            task.message = "已取消"
            task.append_log("WARN", "任务被取消")
        except Exception as e:  # noqa: BLE001
            task.status = "failed"
            task.error = f"{type(e).__name__}: {e}"
            task.message = task.error
            task.append_log("ERROR", task.error)
            log.warning("task failed", kind=task.kind, err=task.error[:300])
        finally:
            root.removeHandler(handler)
            task.finished_at = time.time()

    async def cancel(self, task_id: str) -> bool:
        async with self._lock:
            task = self._tasks.get(task_id)
        if task is None or not task.running:
            return False
        task._cancelled = True
        if task._handle is not None:
            task._handle.cancel()
        return True

    # ── 查询 ──
    def get(self, task_id: str) -> Task | None:
        return self._tasks.get(task_id)

    def list(self, limit: int = 20, kind: str | None = None) -> list[Task]:
        items = [t for t in self._tasks.values() if kind is None or t.kind == kind]
        items.sort(key=lambda t: t.created_at, reverse=True)
        return items[:limit]

    def running(self) -> list[Task]:
        return [t for t in self._tasks.values() if t.running]

    def _gc(self) -> None:
        if len(self._tasks) <= MAX_TASKS_KEPT:
            return
        finished = sorted(
            (t for t in self._tasks.values() if not t.running),
            key=lambda t: t.created_at,
        )
        for t in finished[: len(self._tasks) - MAX_TASKS_KEPT]:
            self._tasks.pop(t.id, None)
            if self._by_kind.get(t.kind) == t.id:
                self._by_kind.pop(t.kind, None)

    async def shutdown(self) -> None:
        for t in self.running():
            await self.cancel(t.id)
        await asyncio.sleep(0)


MANAGER = TaskManager()


def get_manager() -> TaskManager:
    return MANAGER


__all__ = [
    "Task", "TaskContext", "TaskManager", "MANAGER", "get_manager",
    "TaskLogHandler", "Runner", "MAX_LOG_LINES",
]
