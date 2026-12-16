"""告警推送: webhook + DB 留痕 + 去重."""
from __future__ import annotations

import asyncio
import hashlib
import json
import time
from dataclasses import dataclass
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.logging import get_logger
from app.core.timeutil import epoch
from app.db.repo import AlertRepo

log = get_logger("risk.notify")

# 去重窗口 (秒): 同 code+account 在窗口内只推一次
DEDUPE_WINDOW = 300


@dataclass
class Notifier:
    url: str = ""
    enabled: bool = False
    timeout: float = 8.0
    _seen: dict[str, float] | None = None

    def __post_init__(self) -> None:
        if self._seen is None:
            self._seen = {}

    @classmethod
    def from_settings(cls) -> "Notifier":
        return cls(url=settings.WEBHOOK_URL, enabled=settings.WEBHOOK_ENABLED)

    def _should_send(self, key: str) -> bool:
        now = time.monotonic()
        assert self._seen is not None
        last = self._seen.get(key)
        if last is not None and now - last < DEDUPE_WINDOW:
            return False
        self._seen[key] = now
        if len(self._seen) > 2000:
            cutoff = now - DEDUPE_WINDOW * 4
            self._seen = {k: v for k, v in self._seen.items() if v >= cutoff}
        return True

    async def send(self, level: str, code: str, message: str,
                   account: str | None = None, detail: dict | None = None) -> bool:
        key = f"{code}:{account}:{message[:60]}"
        if not self._should_send(key):
            log.info("alert deduped", code=code, account=account)
            return False
        payload = {
            "level": level, "code": code, "message": message,
            "account": account, "ts": epoch(),
            "detail": detail or {},
        }
        if not self.enabled or not self.url:
            log.info("alert (local only)", fields=payload)
            return True
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as c:
                r = await c.post(self.url, json=payload,
                                 headers={"Content-Type": "application/json"})
            ok = 200 <= r.status_code < 300
            if not ok:
                log.warning("webhook rejected", status=r.status_code, code=code)
            return ok
        except Exception as e:
            log.warning("webhook failed", err=str(e)[:160], code=code)
            return False

    async def emit(self, session: AsyncSession, level: str, code: str, message: str,
                   account: str | None = None, detail: dict | None = None) -> str:
        """落 DB + 推送 webhook."""
        alert_id = await AlertRepo.add(session, level, code, message, account, detail)
        await session.commit()
        await self.send(level, code, message, account, detail)
        return alert_id


_default: Notifier | None = None


def get_notifier() -> Notifier:
    global _default
    if _default is None:
        _default = Notifier.from_settings()
    return _default


async def alert(session: AsyncSession, level: str, code: str, message: str,
                account: str | None = None, detail: dict | None = None) -> str | None:
    try:
        return await get_notifier().emit(session, level, code, message, account, detail)
    except Exception as e:
        log.warning("alert emit failed", err=str(e)[:160], code=code)
        return None


__all__ = ["Notifier", "get_notifier", "alert", "DEDUPE_WINDOW"]
