"""执行引擎: 下单编排 (默认 DRY_RUN=true 只算不下单).

单次下单的完整链路:
  熔断检查 → 钱包校准 → 风控闸门 → 拟人预热 → 幂等建单 → 下单 → 落库 → 成交后延迟

幂等: client_order_id = sha1(account|side|item_key|price|day|seq)
      同一 id 第二次进来直接命中 order_log, 不会重复下单.
"""
from __future__ import annotations

import asyncio
import hashlib
import random
import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from app.collect.client import warmup_browse
from app.config import settings
from app.core.logging import get_logger
from app.core.money import D, ZERO, cents, to_dec, yuan
from app.core.ratelimit import human_gap
from app.core.timeutil import day_key, epoch, utcnow
from app.db.repo import (
    AssetRepo, CapitalRepo, ItemRepo, OrderRepo, TickRepo,
)
from app.exec import market as mkt
from app.exec.auth import Session, build_session, sync_wallet, validate_session
from app.exec.state import AssetState, list_sellable, register_acquisition
from app.finance.knapsack import Pick, SelectionResult
from app.finance.pricing import Route, TradePlan, nth_price
from app.risk import guard
from app.risk.circuit import CircuitBreaker, classify_exception
from app.risk.fingerprint import AccountEnv
from app.risk.notify import alert
from app.strategy.indicators import build_series

log = get_logger("exec.engine")


@dataclass
class ExecReport:
    dry_run: bool = True
    buys_attempted: int = 0
    buys_ok: int = 0
    buys_skipped: int = 0
    sells_attempted: int = 0
    sells_ok: int = 0
    sells_skipped: int = 0
    capital_used: Decimal = ZERO
    errors: list[dict] = field(default_factory=list)
    skipped: list[dict] = field(default_factory=list)
    orders: list[dict] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "dry_run": self.dry_run,
            "buys_attempted": self.buys_attempted, "buys_ok": self.buys_ok,
            "buys_skipped": self.buys_skipped,
            "sells_attempted": self.sells_attempted, "sells_ok": self.sells_ok,
            "sells_skipped": self.sells_skipped,
            "capital_used": float(self.capital_used),
            "errors": self.errors[:50], "skipped": self.skipped[:100],
            "orders": self.orders[:100],
        }


def make_client_order_id(account: str, side: str, item_key: str, price_cents: int,
                         salt: str = "", run_tag: str | None = None) -> str:
    """幂等键: 同 account/side/item/price/run_tag 只会落一次.

    run_tag 默认取当天日期 → 同日重复执行不会重复下单;
    换天 / 显式传 --run-tag 打开新批次.
    """
    raw = f"{account}|{side}|{item_key}|{price_cents}|{run_tag or day_key()}|{salt}"
    return hashlib.sha1(raw.encode()).hexdigest()[:32]


class ExecutionEngine:
    def __init__(
        self,
        db: AsyncSession,
        envs: Sequence[AccountEnv],
        dry_run: bool | None = None,
        cfg=None,
        run_tag: str | None = None,
    ):
        self.db = db
        self.envs = list(envs)
        self.cfg = cfg or settings
        self.dry_run = self.cfg.DRY_RUN if dry_run is None else bool(dry_run)
        self.run_tag = run_tag or day_key()
        self.sessions: dict[str, Session] = {}
        self.report = ExecReport(dry_run=self.dry_run)

    # ───────────────────── 生命周期 ─────────────────────
    async def open(self, validate: bool = True) -> None:
        for env in self.envs:
            sess = await build_session(env, self.cfg)
            self.sessions[env.account] = sess
            if validate:
                try:
                    await validate_session(sess, require_cookies=not self.dry_run)
                    await sync_wallet(sess, self.db)
                    log.info("session ready", account=env.account,
                             balance=float(sess.wallet_balance))
                except Exception as e:
                    code = classify_exception(e)
                    log.warning("session invalid", account=env.account, code=code,
                                err=str(e)[:160])
                    if self.dry_run:
                        # DRY_RUN 下无 cookie 是正常的, 继续用占位余额
                        sess.wallet_balance = sess.wallet_balance or to_dec(
                            self.cfg.CAPITAL_WALLET)
                    else:
                        await CircuitBreaker.record_failure(self.db, env.account, code,
                                                            detail=str(e)[:300])

    async def close(self) -> None:
        for s in self.sessions.values():
            await s.aclose()
        self.sessions.clear()

    # ───────────────────── 买入 ─────────────────────
    async def execute_pick(self, pick: Pick, account: str | None = None) -> list[dict]:
        """执行一个选品 (可能多件, 逐件下)."""
        out: list[dict] = []
        acct = account or self._pick_account(pick)
        sess = self.sessions.get(acct)
        if sess is None:
            self.report.skipped.append({"item": pick.item_key, "reason": "no session"})
            return out

        frozen, left = await CircuitBreaker.is_frozen(self.db, acct)
        if frozen:
            self.report.skipped.append({"item": pick.item_key,
                                        "reason": f"account frozen {left}s"})
            self.report.buys_skipped += 1
            return out

        for i in range(pick.qty):
            r = await self._execute_one_buy(sess, pick, seq=i)
            out.append(r)
            if not r.get("ok"):
                break
            if i < pick.qty - 1 and not self.dry_run:
                # 成交后随机延迟, 不做整齐连发 (DRY_RUN 下不浪费时间)
                await asyncio.sleep(human_gap(self.cfg.POST_TRADE_DELAY_MIN_SEC,
                                              self.cfg.POST_TRADE_DELAY_MAX_SEC))
        return out

    async def _execute_one_buy(self, sess: Session, pick: Pick, seq: int = 0) -> dict:
        self.report.buys_attempted += 1
        plan = pick.plan
        acct = sess.account
        item_key = pick.item_key

        try:
            # 1) 资金池: A 线走 cash (第三方现金), B 线走 wallet (Steam 余额)
            pool = "cash" if plan.route == Route.A else "wallet"
            if pool == "wallet" and not self.dry_run:
                await sync_wallet(sess, self.db)
            balance = await CapitalRepo.available(self.db, pool, acct)
            if balance <= ZERO:
                balance = to_dec(self.cfg.CAPITAL_CASH if pool == "cash"
                                 else self.cfg.CAPITAL_WALLET)

            # 2) 风控闸门
            rows = await TickRepo.series(self.db, item_key)
            series = build_series(item_key, "steam_market", rows) if rows else None
            gd = await guard.run_all(
                self.db, acct, plan, balance, item_key, series,
                (len(series) - 1) if series is not None and len(series) else None,
                self.cfg, pool=pool,
            )
            if not gd.ok:
                self.report.buys_skipped += 1
                self.report.skipped.append({"item": item_key, "reason": gd.reason,
                                            "flags": gd.flags})
                log.info("buy blocked by guard", item=item_key, reason=gd.reason)
                return {"ok": False, "reason": gd.reason, "flags": gd.flags}

            # 3) 拟人预热 (仅真实下单前)
            if not self.dry_run and seq == 0:
                names = await self._warmup_names()
                await warmup_browse(sess.client, names)

            # 4) 幂等建单
            price_cents = cents(plan.p_buy)
            coid = make_client_order_id(acct, "BUY", item_key, price_cents,
                                        salt=f"s{seq}", run_tag=self.run_tag)
            created = await OrderRepo.create(
                self.db, client_order_id=coid, account=acct, side="BUY",
                venue=plan.buy_venue, item_key=item_key, price_cents=price_cents,
                qty=1, status="PENDING", risk_flags=gd.flags,
            )
            await self.db.commit()
            if not created:
                self.report.buys_skipped += 1
                return {"ok": False, "reason": "duplicate client_order_id", "coid": coid}

            # 5) 下单
            if plan.route == Route.B or plan.buy_venue == "steam_market":
                subtotal, fee = mkt.listing_price_split(price_cents)
                res = await mkt.buy_item(
                    sess, subtotal_cents=subtotal, fee_cents=fee, qty=1,
                    item_name=await self._item_name(item_key),
                    dry_run=self.dry_run,
                )
            else:
                # A 线在第三方平台买入 —— 这里留接口, 默认按 DRY_RUN 记账
                res = await self._third_party_buy(sess, plan, item_key, price_cents)

            # 6) 落库 + 资产登记
            status = "DRY_RUN" if self.dry_run else ("SUBMITTED" if res.ok else "FAILED")
            await OrderRepo.update(
                self.db, coid, status=status, http_status=res.http_status,
                steam_order_id=res.order_id, error=res.message if not res.ok else None,
            )
            if res.ok:
                assetid = self._synthetic_assetid(coid)
                await register_acquisition(
                    self.db, assetid=assetid, account=acct, item_key=item_key,
                    cost_basis=plan.p_buy, source_venue=plan.buy_venue,
                    order_id=coid,
                )
                if not self.dry_run:
                    pool = "cash" if plan.route == Route.A else "wallet"
                    await CapitalRepo.apply(
                        self.db, pool, acct, -plan.p_buy, ref_type="ORDER",
                        ref_id=coid, note=f"buy {item_key}",
                        check_sufficient=True,
                    )
                await self.db.commit()
                self.report.buys_ok += 1
                self.report.capital_used += plan.p_buy
                await CircuitBreaker.record_success(self.db, acct)
            else:
                self.report.buys_skipped += 1
                await self.db.commit()

            rec = {"ok": res.ok, "coid": coid, "item": item_key,
                   "price_cents": price_cents, "dry_run": self.dry_run,
                   "result": res.as_dict()}
            self.report.orders.append(rec)

            # 7) 成交后随机延迟
            if not self.dry_run:
                await asyncio.sleep(human_gap(self.cfg.POST_TRADE_DELAY_MIN_SEC,
                                              self.cfg.POST_TRADE_DELAY_MAX_SEC))
            return rec

        except Exception as e:
            code = classify_exception(e)
            detail = str(e)[:400]
            log.warning("buy failed", account=acct, item=item_key, code=code, err=detail)
            self.report.errors.append({"item": item_key, "code": code, "error": detail})
            if code != "UNKNOWN":
                await CircuitBreaker.record_failure(self.db, acct, code, detail)
            await alert(self.db, "WARN", f"BUY_{code}", f"buy failed: {detail}",
                        account=acct, detail={"item": item_key})
            return {"ok": False, "reason": detail, "code": code}

    async def batch_buy(self, selection: SelectionResult,
                        account: str | None = None) -> ExecReport:
        for pick in selection.picks:
            await self.execute_pick(pick, account)
        return self.report

    # ───────────────────── 卖出 ─────────────────────
    async def sell_available(self, account: str, max_items: int = 20) -> list[dict]:
        """把 AVAILABLE 资产按当前最低挂单价 ×(1-jitter) 挂出."""
        sess = self.sessions.get(account)
        if sess is None:
            return []
        frozen, _ = await CircuitBreaker.is_frozen(self.db, account)
        if frozen:
            return [{"ok": False, "reason": "account frozen"}]

        assets = await list_sellable(self.db, account, limit=max_items)
        out: list[dict] = []
        for a in assets:
            self.report.sells_attempted += 1
            try:
                gd = await guard.check_cooldown(self.db, a.assetid, self.cfg)
                if not gd.ok:
                    self.report.sells_skipped += 1
                    self.report.skipped.append({"asset": a.assetid, "reason": gd.reason})
                    continue

                latest = await TickRepo.latest(self.db, a.item_key)
                if not latest or not latest.get("lowest_price"):
                    self.report.sells_skipped += 1
                    continue

                # 卖出价 = 最低挂单价 × (1 - 0.001~0.004 随机抖动), 不取整
                jitter = random.uniform(float(self.cfg.UNDERPRICE_JITTER_MIN),
                                        float(self.cfg.UNDERPRICE_JITTER_MAX))
                lowest = to_dec(latest["lowest_price"])
                price = yuan(lowest * (D(1) - to_dec(jitter)))
                price_cents = max(3, cents(price))

                coid = make_client_order_id(account, "SELL", a.item_key, price_cents,
                                            salt=a.assetid[:8], run_tag=self.run_tag)
                created = await OrderRepo.create(
                    self.db, client_order_id=coid, account=account, side="SELL",
                    venue="steam_market", item_key=a.item_key, assetid=a.assetid,
                    price_cents=price_cents, qty=1, status="PENDING",
                )
                await self.db.commit()
                if not created:
                    self.report.sells_skipped += 1
                    continue

                res = await mkt.sell_item(
                    sess, assetid=a.assetid, price_cents=price_cents,
                    item_name=await self._item_name(a.item_key),
                    dry_run=self.dry_run,
                )
                status = "DRY_RUN" if self.dry_run else (
                    "SUBMITTED" if res.ok else "FAILED")
                await OrderRepo.update(self.db, coid, status=status,
                                       http_status=res.http_status,
                                       error=res.message if not res.ok else None)
                if res.ok:
                    from app.exec.state import mark_listed

                    await mark_listed(self.db, a.assetid, price, coid)
                    self.report.sells_ok += 1
                    await CircuitBreaker.record_success(self.db, account)
                else:
                    self.report.sells_skipped += 1
                await self.db.commit()
                rec = {"ok": res.ok, "asset": a.assetid, "item": a.item_key,
                       "price_cents": price_cents, "coid": coid,
                       "needs_mobile": res.needs_mobile_confirmation,
                       "dry_run": self.dry_run}
                out.append(rec)
                self.report.orders.append(rec)

                if not self.dry_run:
                    await asyncio.sleep(human_gap(
                        self.cfg.POST_TRADE_DELAY_MIN_SEC,
                        self.cfg.POST_TRADE_DELAY_MAX_SEC))
            except Exception as e:
                code = classify_exception(e)
                self.report.errors.append({"asset": a.assetid, "code": code,
                                           "error": str(e)[:300]})
                if code != "UNKNOWN":
                    await CircuitBreaker.record_failure(self.db, account, code,
                                                        str(e)[:300])
        return out

    # ───────────────────── 辅助 ─────────────────────
    def _pick_account(self, pick: Pick) -> str:
        names = list(self.sessions)
        if not names:
            return "default"
        # 按 item_key 稳定哈希 → 固定落到同一账号, 避免同一标的被多号抢
        h = int(hashlib.md5(pick.item_key.encode()).hexdigest()[:8], 16)
        return names[h % len(names)]

    @staticmethod
    def _synthetic_assetid(coid: str) -> str:
        h = int(hashlib.sha1(coid.encode()).hexdigest()[:15], 16)
        return str(h)

    async def _item_name(self, item_key: str) -> str | None:
        it = await ItemRepo.get(self.db, item_key)
        return (it or {}).get("market_hash_name")

    async def _warmup_names(self, n: int = 30) -> list[str]:
        keys = await TickRepo.distinct_items(self.db)
        names = []
        for k in keys[:n]:
            nm = await self._item_name(k)
            if nm:
                names.append(nm)
        return names or ["AK-47 | Redline (Field-Tested)"]

    async def _third_party_buy(self, sess: Session, plan: TradePlan, item_key: str,
                               price_cents: int) -> mkt.TradeResult:
        """第三方平台买入接口占位.

        接 BUFF/悠悠/C5 时在这里实现真实下单; 默认只做本地记账,
        保证 A 线在 DRY_RUN 下也能跑完整链路.
        """
        log.info("third-party buy (stub)", account=sess.account, item=item_key,
                 price_cents=price_cents, venue=plan.buy_venue,
                 dry_run=self.dry_run)
        return mkt.TradeResult(ok=True, dry_run=self.dry_run,
                               message="third_party_stub",
                               raw={"venue": plan.buy_venue,
                                    "price_cents": price_cents})


__all__ = ["ExecutionEngine", "ExecReport", "make_client_order_id"]
