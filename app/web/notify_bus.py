"""站内通知总线：后端推、前端轮询拉。

轻量到极致——一个内存里的环形队列，前端每 15 秒拉一次新条目。
不引消息队列，不引 WebSocket，够用就行。
"""
from __future__ import annotations

import time
import uuid

_MAX = 200
_items: list[dict] = []
_seq = 0


def push(title: str, body: str, kind: str = "info",
         data: dict | None = None) -> dict:
    global _seq
    _seq += 1
    item = {
        "id": _seq,
        "uid": uuid.uuid4().hex[:12],
        "ts": int(time.time()),
        "title": title,
        "body": body,
        "kind": kind,          # info / warn / sell / buy / error
        "read": False,
        "data": data or {},
    }
    _items.append(item)
    if len(_items) > _MAX:
        del _items[: len(_items) - _MAX]
    return item


def list_since(after_id: int = 0, limit: int = 50) -> list[dict]:
    if after_id <= 0:
        return list(reversed(_items[-limit:]))
    return [x for x in _items if x["id"] > after_id][:limit]


def latest(n: int = 20) -> list[dict]:
    return list(reversed(_items[-n:]))


def unread_count() -> int:
    return sum(1 for x in _items if not x["read"])


def mark_read(ids: list[int] | None = None) -> int:
    n = 0
    for x in _items:
        if ids is None or x["id"] in ids:
            if not x["read"]:
                x["read"] = True
                n += 1
    return n


def clear() -> None:
    _items.clear()


__all__ = ["push", "list_since", "latest", "unread_count", "mark_read", "clear"]
