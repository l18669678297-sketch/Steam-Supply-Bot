"""登录态: cookie 装载 / 会话校验 / 钱包校准.

三个 cookie 缺一不可: steamLoginSecure / sessionid / browserid
启动校验: GET /market/ 必须含 g_rgWalletInfo
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.collect.client import AuthExpired, COMMUNITY, SteamClient
from app.config import settings
from app.core.logging import get_logger
from app.core.money import to_dec
from app.db.repo import AccountRepo
from app.risk.fingerprint import AccountEnv

log = get_logger("exec.auth")

REQUIRED_COOKIES = ("steamLoginSecure", "sessionid", "browserid")


@dataclass
class Session:
    """一个账号的完整执行上下文."""
    env: AccountEnv
    client: SteamClient
    wallet_balance: Decimal = Decimal("0")
    currency: int = 23
    validated: bool = False
    last_wallet_sync: int = 0

    @property
    def account(self) -> str:
        return self.env.account

    async def aclose(self) -> None:
        await self.client.aclose()


async def build_session(env: AccountEnv, cfg=None) -> Session:
    c = cfg or settings
    cookies = dict(env.cookies)
    if not all(cookies.get(k) for k in REQUIRED_COOKIES):
        loaded = c.load_credentials(env.account)
        for k in REQUIRED_COOKIES:
            if not cookies.get(k) and loaded.get(k):
                cookies[k] = loaded[k]
    client = SteamClient(
        account=env.account,
        user_agent=env.user_agent,
        accept_language=env.accept_language,
        timezone=env.timezone,
        proxy_url=env.proxy_url,
        cookies=cookies,
    )
    return Session(env=env, client=client, currency=int(c.STEAM_CURRENCY))


async def validate_session(session: Session, require_cookies: bool = True) -> dict[str, Any]:
    missing = [k for k in REQUIRED_COOKIES if not session.client.cookies.get(k)]
    if missing and require_cookies:
        raise AuthExpired(f"missing cookies: {missing} — 先 keyring set 再启动")

    info = await session.client.validate_session()
    if not info.get("has_wallet_info"):
        raise AuthExpired("g_rgWalletInfo missing — 登录态不可用")
    session.validated = True
    if info.get("wallet_balance") is not None:
        session.wallet_balance = to_dec(info["wallet_balance"])
    if info.get("wallet_currency"):
        session.currency = int(info["wallet_currency"])
    return info


async def sync_wallet(session: Session, db: AsyncSession | None = None) -> dict[str, Any]:
    """每次下单前拉最新 g_rgWalletInfo 校准余额."""
    from app.core.timeutil import epoch

    info = await session.client.wallet_info()
    session.wallet_balance = to_dec(info["balance"])
    session.last_wallet_sync = epoch()
    if info.get("currency"):
        session.currency = int(info["currency"])
    if db is not None:
        await AccountRepo.set_wallet(db, session.account, session.wallet_balance)
        await db.commit()
    log.info("wallet synced", account=session.account,
             balance=float(session.wallet_balance), currency=session.currency)
    return info


async def register_account(db: AsyncSession, env: AccountEnv) -> None:
    await AccountRepo.upsert(
        db, account=env.account, proxy_id=env.proxy_id, user_agent=env.user_agent,
        accept_language=env.accept_language, timezone=env.timezone,
        proxy_url=env.proxy_url,
    )
    await db.commit()


__all__ = ["Session", "build_session", "validate_session", "sync_wallet",
           "register_account", "REQUIRED_COOKIES"]
