"""风控: 熔断器.

触发条件 (任意一条连续 3 次 → 账号冻结 24h, 不重试):
  429 / 403 / 登录失效 / 验证码 / 封禁文案
设计: DB(account.frozen_until) 持久化 + 进程内缓存, 无 Redis 也能跑.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Iterable

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.logging import get_logger
from app.core.timeutil import epoch, utcnow
from app.db.repo import AccountRepo, AlertRepo

log = get_logger("risk.circuit")

FAIL_CODES = {
    "429": "RATE_LIMITED",
    "403": "FORBIDDEN",
    "AUTH_EXPIRED": "AUTH_EXPIRED",
    "CAPTCHA": "CAPTCHA",
    "BANNED": "BANNED_HINT",
}

FREEZE_ON = {"RATE_LIMITED", "FORBIDDEN", "AUTH_EXPIRED", "CAPTCHA", "BANNED_HINT"}
HARD_BAN = {"BANNED_HINT"}


@dataclass
class BreakerState:
    fail_streak: int = 0
    frozen_until: int = 0
    last_code: str | None = None
    last_fail_ts: int = 0
    total_fails: int = 0
    total_freezes: int = 0

    @property
    def frozen(self) -> bool:
        return self.frozen_until > epoch()


class CircuitBreaker:
    """按账号维护熔断状态."""

    _states: dict[str, BreakerState] = {}
    _lock = asyncio.Lock()

    @classmethod
    def _state(cls, account: str) -> BreakerState:
        if account not in cls._states:
            cls._states[account] = BreakerState()
        return cls._states[account]

    @classmethod
    async def hydrate(cls, session: AsyncSession, account: str) -> BreakerState:
        """从 DB 恢复状态 (进程重启后仍生效)."""
        st = cls._state(account)
        row = await AccountRepo.get(session, account)
        if row:
            st.fail_streak = int(row.get("fail_streak") or 0)
            st.frozen_until = int(row.get("frozen_until") or 0)
        return st

    @classmethod
    async def is_frozen(cls, session: AsyncSession, account: str,
                        auto_hydrate: bool = True) -> tuple[bool, int]:
        st = cls._state(account)
        if auto_hydrate and st.frozen_until == 0:
            await cls.hydrate(session, account)
        if st.frozen:
            return True, int(st.frozen_until - epoch())
        if st.frozen_until and not st.frozen:
            # 冻结到期, 自动解冻
            st.frozen_until = 0
            st.fail_streak = 0
            await AccountRepo.set_status(session, account, "ACTIVE", frozen_until=0, fail_streak=0)
        return False, 0

    @classmethod
    async def record_failure(
        cls, session: AsyncSession, account: str, code: str,
        detail: str | None = None, threshold: int | None = None,
        freeze_hours: int | None = None,
    ) -> dict:
        th = int(threshold if threshold is not None else settings.BREAKER_FAIL_THRESHOLD)
        fh = int(freeze_hours if freeze_hours is not None else settings.BREAKER_FREEZE_HOURS)
        code = FAIL_CODES.get(code, code.upper())

        async with cls._lock:
            st = cls._state(account)
            st.fail_streak += 1
            st.total_fails += 1
            st.last_code = code
            st.last_fail_ts = epoch()

            frozen = False
            # 硬封禁文案: 立即冻结, 不等 3 次
            if code in HARD_BAN or st.fail_streak >= th:
                st.frozen_until = epoch() + fh * 3600
                st.total_freezes += 1
                st.fail_streak = 0 if code in HARD_BAN else st.fail_streak
                frozen = True

            if await AccountRepo.get(session, account) is None:
                from app.risk.fingerprint import AccountEnv

                await AccountRepo.upsert(
                    session, account=account, proxy_id=f"unregistered-{account}",
                    user_agent="unknown", accept_language="zh-CN",
                    timezone="Asia/Shanghai",
                )
            await AccountRepo.set_status(
                session, account,
                "FROZEN" if frozen else "ACTIVE",
                frozen_until=st.frozen_until if frozen else None,
                fail_streak=st.fail_streak,
            )
            alert_id = await AlertRepo.add(
                session,
                level="CRIT" if frozen else "WARN",
                code=code,
                account=account,
                message=(f"account {account} frozen {fh}h by {code}" if frozen
                         else f"account {account} failure {st.fail_streak}/{th} ({code})"),
                detail={"detail": detail, "streak": st.fail_streak,
                        "frozen_until": st.frozen_until},
            )
            await session.commit()

        log.warning("breaker failure", account=account, code=code,
                    streak=st.fail_streak, frozen=frozen, alert=alert_id)
        return {"frozen": frozen, "streak": st.fail_streak,
                "frozen_until": st.frozen_until, "alert_id": alert_id}

    @classmethod
    async def record_success(cls, session: AsyncSession, account: str) -> None:
        st = cls._state(account)
        if st.fail_streak:
            st.fail_streak = 0
            await AccountRepo.set_status(session, account, "ACTIVE", fail_streak=0)
            await session.commit()

    @classmethod
    def status(cls, accounts: Iterable[str] | None = None) -> dict[str, dict]:
        names = list(accounts) if accounts else list(cls._states)
        out: dict[str, dict] = {}
        for a in names:
            st = cls._state(a)
            out[a] = {
                "fail_streak": st.fail_streak,
                "frozen": st.frozen,
                "frozen_until": st.frozen_until or None,
                "last_code": st.last_code,
                "total_fails": st.total_fails,
                "total_freezes": st.total_freezes,
            }
        return out

    @classmethod
    def reset(cls, account: str | None = None) -> None:
        if account:
            cls._states.pop(account, None)
        else:
            cls._states.clear()


def classify_exception(exc: BaseException) -> str:
    """把采集/执行异常映射成熔断码."""
    from app.collect.client import (
        AuthExpired, BannedHint, CaptchaRequired, Forbidden, RateLimited,
    )

    if isinstance(exc, RateLimited):
        return "429"
    if isinstance(exc, Forbidden):
        return "403"
    if isinstance(exc, AuthExpired):
        return "AUTH_EXPIRED"
    if isinstance(exc, CaptchaRequired):
        return "CAPTCHA"
    if isinstance(exc, BannedHint):
        return "BANNED"
    return "UNKNOWN"


__all__ = ["CircuitBreaker", "BreakerState", "classify_exception",
           "FAIL_CODES", "FREEZE_ON", "HARD_BAN"]
