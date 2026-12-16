"""数据访问层. 所有 SQL 集中在这里, 上层不拼字符串."""
from __future__ import annotations

import json
import time
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Iterable, Sequence

from sqlalchemy import and_, delete, func, insert, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.logging import get_logger
from app.core.money import to_dec, yuan
from app.core.timeutil import as_tz, day_key, epoch, utcnow
from app.db.base import DB, TICK_BASE, tick_partition_name
from app.db.models import (
    account_snapshot, alert, asset, blacklist, capital_ledger, capital_pool,
    collect_checkpoint, collect_run, decision, event_calendar, item, order_log,
    price_tick,
)

log = get_logger("db.repo")


# ══════════════════════════════════════════════════════════
# 通用 upsert
# ══════════════════════════════════════════════════════════
def _upsert(session_or_conn, table, rows: list[dict], conflict_cols: Sequence[str],
            update_cols: Sequence[str]):
    if not rows:
        return None
    if settings.is_postgres:
        from sqlalchemy.dialects.postgresql import insert as _ins
    else:
        from sqlalchemy.dialects.sqlite import insert as _ins
    stmt = _ins(table).values(rows)
    if update_cols:
        stmt = stmt.on_conflict_do_update(
            index_elements=list(conflict_cols),
            set_={c: getattr(stmt.excluded, c) for c in update_cols},
        )
    else:
        stmt = stmt.on_conflict_do_nothing(index_elements=list(conflict_cols))
    return stmt


def _q2(x: Any) -> Decimal | None:
    if x is None:
        return None
    try:
        return to_dec(x).quantize(Decimal("0.0001"))
    except Exception:
        return None


def _f(x: Any) -> float | None:
    """原始 SQL 绑参用: sqlite3 / asyncpg 的 DBAPI 层不直接吃 Decimal."""
    if x is None:
        return None
    try:
        return float(to_dec(x))
    except Exception:
        return None


# ══════════════════════════════════════════════════════════
# 行情 tick
# ══════════════════════════════════════════════════════════
class TickRepo:
    @staticmethod
    def _normalize(row: dict) -> dict:
        ts = row.get("ts")
        ts_i = int(ts) if isinstance(ts, (int, float)) else epoch(ts)
        return {
            "item_key": str(row["item_key"]),
            "source": str(row.get("source", "steam_market")),
            "ts": ts_i,
            "lowest_price": _f(row.get("lowest_price")),
            "median_price": _f(row.get("median_price")),
            "volume_24h": int(row["volume_24h"]) if row.get("volume_24h") is not None else None,
            "sell_orders": int(row["sell_orders"]) if row.get("sell_orders") is not None else None,
            "buy_orders": int(row["buy_orders"]) if row.get("buy_orders") is not None else None,
            "spread": _f(row.get("spread")),
            "fee_rate": _f(row.get("fee_rate")),
            "sell_qty_5": int(row["sell_qty_5"]) if row.get("sell_qty_5") is not None else None,
            "buy_qty_5": int(row["buy_qty_5"]) if row.get("buy_qty_5") is not None else None,
            "raw": json.dumps(row["raw"], ensure_ascii=False) if row.get("raw") else None,
        }

    @classmethod
    async def write_many(cls, session: AsyncSession, rows: Iterable[dict]) -> int:
        """按天分组写入对应分区, 幂等 (同 item/source/ts 覆盖)."""
        buckets: dict[str, list[dict]] = {}
        total = 0
        for r in rows:
            n = cls._normalize(r)
            if n["lowest_price"] is None and n["median_price"] is None:
                continue
            dk = day_key(datetime.fromtimestamp(n["ts"], tz=timezone.utc))
            buckets.setdefault(dk, []).append(n)

        if not buckets:
            return 0

        # 确保分区存在 (同一 session 连接, 避免 SQLite 写锁互斥)
        for dk in buckets:
            await DB.ensure_partition_via_session(session, dk)

        cols = ["item_key", "source", "ts", "lowest_price", "median_price", "volume_24h",
                "sell_orders", "buy_orders", "spread", "fee_rate", "sell_qty_5",
                "buy_qty_5", "raw"]
        collist = ", ".join(cols)
        holders = ", ".join(f":{c}" for c in cols)
        updates = ", ".join(f"{c}=excluded.{c}" for c in cols if c not in
                            ("item_key", "source", "ts"))
        for dk, batch in buckets.items():
            tbl = TICK_BASE if settings.is_postgres else tick_partition_name(dk)
            sql = (
                f"INSERT INTO {tbl} ({collist}) VALUES ({holders}) "
                f"ON CONFLICT (item_key, source, ts) DO UPDATE SET {updates}"
            )
            for i in range(0, len(batch), 400):
                chunk = batch[i:i + 400]
                await session.execute(text(sql), chunk)
                total += len(chunk)
        await session.flush()
        return total

    @classmethod
    async def write_one(cls, session: AsyncSession, row: dict) -> int:
        return await cls.write_many(session, [row])

    @classmethod
    async def _tables(cls, session: AsyncSession) -> list[str]:
        """返回真实存在的 tick 存储表 (PG=父表, SQLite=各日分区)."""
        if settings.is_postgres:
            return [TICK_BASE]
        now_mono = time.monotonic()
        if DB._partitions and (now_mono - DB._partitions_synced_at) < 30:
            return sorted(DB._partitions)
        conn = await session.connection()
        rows = await conn.execute(text(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name LIKE 'price_tick\\_%' ESCAPE '\\' ORDER BY name"
        ))
        DB._partitions.update(r[0] for r in rows)
        DB._partitions_synced_at = now_mono
        return sorted(DB._partitions)

    @classmethod
    async def _union_sql(cls, session: AsyncSession) -> str | None:
        tables = await cls._tables(session)
        if not tables:
            return None
        if len(tables) == 1:
            return tables[0]
        return " UNION ALL ".join(f"SELECT * FROM {t}" for t in tables)

    @classmethod
    async def series(
        cls,
        session: AsyncSession,
        item_key: str,
        source: str = "steam_market",
        since_ts: int | None = None,
        limit: int = 100000,
    ) -> list[dict]:
        """返回按 ts 升序的 tick 列表 (跨分区)."""
        base = await cls._union_sql(session)
        if base is None:
            return []
        since = since_ts if since_ts is not None else 0
        sql = (
            f"SELECT item_key, source, ts, lowest_price, median_price, volume_24h, "
            f"sell_orders, buy_orders, spread, fee_rate, sell_qty_5, buy_qty_5 "
            f"FROM ({base}) WHERE item_key = :k AND source = :s AND ts >= :t "
            f"ORDER BY ts ASC LIMIT :lim"
        )
        try:
            res = await session.execute(
                text(sql), {"k": item_key, "s": source, "t": since, "lim": limit}
            )
        except Exception as e:
            log.warning("series query failed", item_key=item_key, err=str(e)[:200])
            return []
        return [_row_to_float(dict(m)) for m in res.mappings()]

    @classmethod
    async def latest(cls, session: AsyncSession, item_key: str,
                     source: str = "steam_market") -> dict | None:
        base = await cls._union_sql(session)
        if base is None:
            return None
        sql = (
            f"SELECT * FROM ({base}) WHERE item_key = :k AND source = :s "
            f"ORDER BY ts DESC LIMIT 1"
        )
        try:
            res = await session.execute(text(sql), {"k": item_key, "s": source})
        except Exception:
            return None
        m = res.mappings().first()
        return _row_to_float(dict(m)) if m else None

    @classmethod
    async def count(cls, session: AsyncSession, item_key: str | None = None,
                    source: str | None = None) -> int:
        total = 0
        for t in await cls._tables(session):
            try:
                sql = f"SELECT COUNT(*) FROM {t} WHERE 1=1"
                params: dict[str, Any] = {}
                if item_key:
                    sql += " AND item_key = :k"
                    params["k"] = item_key
                if source:
                    sql += " AND source = :s"
                    params["s"] = source
                res = await session.execute(text(sql), params)
                total += int(res.scalar() or 0)
            except Exception:
                continue
        return total

    @classmethod
    async def distinct_items(cls, session: AsyncSession,
                             source: str = "steam_market") -> list[str]:
        base = await cls._union_sql(session)
        if base is None:
            return []
        try:
            res = await session.execute(
                text(f"SELECT DISTINCT item_key FROM ({base}) WHERE source = :s"), {"s": source}
            )
            return [r[0] for r in res]
        except Exception:
            return []

    @classmethod
    async def coverage(cls, session: AsyncSession) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for t in await cls._tables(session):
            try:
                res = await session.execute(text(
                    f"SELECT COUNT(*), MIN(ts), MAX(ts), COUNT(DISTINCT item_key) FROM {t}"
                ))
                cnt, mn, mx, items = res.first() or (0, None, None, 0)
                if not cnt:
                    continue
                out[t] = {"rows": int(cnt or 0), "min_ts": mn, "max_ts": mx,
                          "items": int(items or 0)}
            except Exception:
                continue
        return out


def _row_to_float(m: dict) -> dict:
    for k, v in list(m.items()):
        if isinstance(v, Decimal):
            m[k] = float(v)
        elif isinstance(v, datetime):
            m[k] = int(v.timestamp())
    return m


# ══════════════════════════════════════════════════════════
# 断点续采
# ══════════════════════════════════════════════════════════
class CheckpointRepo:
    @staticmethod
    async def get(session: AsyncSession, task_key: str) -> dict | None:
        res = await session.execute(select(collect_checkpoint).where(
            collect_checkpoint.c.task_key == task_key))
        m = res.mappings().first()
        return dict(m) if m else None

    @staticmethod
    async def put(session: AsyncSession, task_key: str, **fields) -> None:
        now = epoch()
        payload: dict[str, Any] = {
            "task_key": task_key, "updated_at": now, **fields,
        }
        stmt = _upsert(session, collect_checkpoint, [payload], ["task_key"],
                       ["item_key", "source", "cursor", "last_ts", "rows_done", "status",
                        "error", "updated_at"])
        await session.execute(stmt)
        await session.flush()

    @staticmethod
    async def advance(session: AsyncSession, task_key: str, last_ts: int,
                      rows: int = 1, status: str = "running", error: str | None = None) -> None:
        cur = await CheckpointRepo.get(session, task_key)
        done = (cur["rows_done"] if cur else 0) + rows
        await CheckpointRepo.put(
            session, task_key, last_ts=last_ts, rows_done=done, status=status, error=error,
        )


class RunRepo:
    @staticmethod
    async def start(session: AsyncSession, task_key: str) -> str:
        run_id = uuid.uuid4().hex[:16]
        await session.execute(insert(collect_run).values(
            run_id=run_id, task_key=task_key, started_at=epoch(), status="running",
        ))
        await session.flush()
        return run_id

    @staticmethod
    async def finish(session: AsyncSession, run_id: str, written: int, failed: int,
                     status: str = "done", detail: str | None = None) -> None:
        await session.execute(update(collect_run).where(collect_run.c.run_id == run_id).values(
            finished_at=epoch(), rows_written=written, rows_failed=failed,
            status=status, detail=detail,
        ))
        await session.flush()


# ══════════════════════════════════════════════════════════
# 标的
# ══════════════════════════════════════════════════════════
class ItemRepo:
    @staticmethod
    def make_key(appid: int, market_hash_name: str) -> str:
        return f"{appid}:{market_hash_name}"

    @staticmethod
    async def upsert(session: AsyncSession, *, item_key: str, appid: int,
                     market_hash_name: str, category: str = "misc",
                     nameid: str | None = None, display_cn: str | None = None,
                     icon_url: str | None = None) -> None:
        now = epoch()
        stmt = _upsert(session, item, [{
            "item_key": item_key, "appid": appid, "market_hash_name": market_hash_name,
            "nameid": nameid, "category": category, "display_cn": display_cn,
            "icon_url": icon_url, "is_active": True, "blacklisted": False,
            "created_at": now, "updated_at": now,
        }], ["item_key"], ["nameid", "category", "display_cn", "icon_url",
                           "is_active", "updated_at", "market_hash_name"])
        await session.execute(stmt)
        await session.flush()

    @staticmethod
    async def get(session: AsyncSession, item_key: str) -> dict | None:
        res = await session.execute(select(item).where(item.c.item_key == item_key))
        m = res.mappings().first()
        return dict(m) if m else None

    @staticmethod
    async def list_active(session: AsyncSession, limit: int = 5000) -> list[dict]:
        res = await session.execute(
            select(item).where(and_(item.c.is_active.is_(True),
                                    item.c.blacklisted.is_(False))).limit(limit))
        return [dict(m) for m in res.mappings()]

    @staticmethod
    async def set_blacklist(session: AsyncSession, item_key: str, reason: str,
                            flag: bool = True) -> None:
        await session.execute(update(item).where(item.c.item_key == item_key).values(
            blacklisted=flag, blacklist_reason=reason if flag else None, updated_at=epoch()))
        await session.flush()


# ══════════════════════════════════════════════════════════
# 订单
# ══════════════════════════════════════════════════════════
class OrderRepo:
    @staticmethod
    def new_client_order_id(prefix: str = "") -> str:
        return f"{prefix}{uuid.uuid4().hex[:24]}"

    @staticmethod
    async def create(session: AsyncSession, *, client_order_id: str, account: str, side: str,
                     venue: str, item_key: str, price_cents: int, qty: int = 1,
                     assetid: str | None = None, status: str = "PENDING",
                     risk_flags: list[str] | None = None) -> bool:
        """返回 True=新建, False=已存在(幂等命中)."""
        exists = await session.execute(select(order_log.c.client_order_id).where(
            order_log.c.client_order_id == client_order_id))
        if exists.first():
            return False
        now = epoch()
        await session.execute(insert(order_log).values(
            client_order_id=client_order_id, account=account, side=side, venue=venue,
            item_key=item_key, assetid=assetid, price_cents=int(price_cents), qty=int(qty),
            status=status, created_at=now, updated_at=now,
            risk_flags=json.dumps(risk_flags or [], ensure_ascii=False),
        ))
        await session.flush()
        return True

    @staticmethod
    async def update(session: AsyncSession, client_order_id: str, **fields) -> None:
        fields["updated_at"] = epoch()
        await session.execute(update(order_log).where(
            order_log.c.client_order_id == client_order_id).values(**fields))
        await session.flush()

    @staticmethod
    async def get(session: AsyncSession, client_order_id: str) -> dict | None:
        res = await session.execute(select(order_log).where(
            order_log.c.client_order_id == client_order_id))
        m = res.mappings().first()
        return dict(m) if m else None

    @staticmethod
    async def recent(session: AsyncSession, limit: int = 100,
                     account: str | None = None) -> list[dict]:
        q = select(order_log).order_by(order_log.c.created_at.desc()).limit(limit)
        if account:
            q = q.where(order_log.c.account == account)
        res = await session.execute(q)
        return [dict(m) for m in res.mappings()]

    # 计入日成交额的状态: DRY_RUN 是模拟, 不占用真实配额, 否则反复演练会把
    # 30% 日成交上限提前打满, 真实下单时反而一笔都过不了
    TURNOVER_STATUSES = ("FILLED", "SUBMITTED")

    @staticmethod
    async def turnover_today(session: AsyncSession, account: str) -> Decimal:
        start = epoch(utcnow().replace(hour=0, minute=0, second=0, microsecond=0))
        res = await session.execute(
            select(func.coalesce(func.sum(order_log.c.price_cents), 0)).where(
                and_(order_log.c.account == account,
                     order_log.c.created_at >= start,
                     order_log.c.status.in_(OrderRepo.TURNOVER_STATUSES))))
        return to_dec(int(res.scalar() or 0)) / 100


# ══════════════════════════════════════════════════════════
# 账号快照（余额 / 库存）
# ══════════════════════════════════════════════════════════
class SnapshotRepo:
    @staticmethod
    async def add(session: AsyncSession, *, account: str, steamid: str | None = None,
                  wallet: Any = None, currency: int | None = None,
                  inv_count: int = 0, inv_tradable: int = 0,
                  inv_marketable: int = 0, inv_value: Any = None,
                  source: str = "extension",
                  detail: dict | None = None) -> str:
        sid = uuid.uuid4().hex[:24]
        await session.execute(insert(account_snapshot).values(
            id=sid, account=account, ts=epoch(), steamid=steamid,
            wallet=_q2(wallet) if wallet is not None else None,
            currency=currency, inv_count=int(inv_count),
            inv_tradable=int(inv_tradable), inv_marketable=int(inv_marketable),
            inv_value=_q2(inv_value) if inv_value is not None else None,
            source=source,
            detail=json.dumps(detail, ensure_ascii=False) if detail else None,
        ))
        # 顺手更新 account 表的余额与 steamid
        if wallet is not None:
            try:
                await AccountRepo.set_wallet(session, account, to_dec(wallet))
            except Exception:
                pass
        await session.flush()
        return sid

    @staticmethod
    async def latest(session: AsyncSession, account: str | None = None) -> dict | None:
        """最新一条快照，但 wallet / inv_count 各自取"最近的非空值".

        为什么不直接读最新一行：余额和库存走不同域名，经常一次只成功一边。
        直接读最新行会让"这次没读到余额"把上次读到的余额抹成空。
        """
        q = select(account_snapshot).order_by(account_snapshot.c.ts.desc()).limit(1)
        if account:
            q = q.where(account_snapshot.c.account == account)
        res = await session.execute(q)
        m = res.mappings().first()
        if not m:
            return None
        d = dict(m)

        async def _last_nonnull(col, cast=None, default=None):
            qq = select(col).where(col.isnot(None)).order_by(
                account_snapshot.c.ts.desc()).limit(1)
            if account:
                qq = qq.where(account_snapshot.c.account == account)
            v = (await session.execute(qq)).scalars().first()
            if v is None:
                return default
            return cast(v) if cast else v

        # 余额：最近一次读到过的值
        w = await _last_nonnull(account_snapshot.c.wallet, float)
        if w is not None:
            d["wallet"] = w
        # 库存件数：最近一次"读成功"的（inv_count>0 或者 有 inv_error 为空）
        inv = await _last_nonnull(
            account_snapshot.c.inv_count, int, None)
        if inv is not None and (d.get("inv_count") or 0) == 0:
            d["inv_count"] = inv
        for k in ("wallet", "inv_value"):
            if d.get(k) is not None:
                try:
                    d[k] = float(d[k])
                except Exception:
                    pass
        if d.get("detail"):
            try:
                d["detail"] = json.loads(d["detail"])
            except Exception:
                pass
        return d

    @staticmethod
    async def history(session: AsyncSession, account: str | None = None,
                      limit: int = 50) -> list[dict]:
        q = select(account_snapshot).order_by(account_snapshot.c.ts.desc()).limit(limit)
        if account:
            q = q.where(account_snapshot.c.account == account)
        res = await session.execute(q)
        out = []
        for m in res.mappings():
            d = dict(m)
            for k in ("wallet", "inv_value"):
                if d.get(k) is not None:
                    d[k] = float(d[k])
            out.append(d)
        return out


# ══════════════════════════════════════════════════════════
# 账号
# ══════════════════════════════════════════════════════════
class AccountRepo:
    @staticmethod
    async def upsert(session: AsyncSession, *, account: str, proxy_id: str,
                     user_agent: str, accept_language: str, timezone: str,
                     proxy_url: str | None = None) -> None:
        from app.db.models import account as account_tbl
        now = epoch()
        stmt = _upsert(session, account_tbl, [{
            "account": account, "proxy_id": proxy_id, "proxy_url": proxy_url,
            "user_agent": user_agent, "accept_language": accept_language,
            "timezone": timezone, "status": "ACTIVE", "created_at": now, "updated_at": now,
            "wallet_balance": _q2(Decimal("0")), "fail_streak": 0,
        }], ["account"], ["proxy_id", "proxy_url", "user_agent", "accept_language",
                          "timezone", "updated_at"])
        await session.execute(stmt)
        await session.flush()

    @staticmethod
    async def get(session: AsyncSession, account: str) -> dict | None:
        from app.db.models import account as account_tbl
        res = await session.execute(select(account_tbl).where(account_tbl.c.account == account))
        m = res.mappings().first()
        return dict(m) if m else None

    @staticmethod
    async def list_all(session: AsyncSession) -> list[dict]:
        from app.db.models import account as account_tbl
        res = await session.execute(select(account_tbl))
        return [dict(m) for m in res.mappings()]

    @staticmethod
    async def set_status(session: AsyncSession, account: str, status: str,
                         frozen_until: int | None = None, fail_streak: int | None = None) -> None:
        from app.db.models import account as account_tbl
        vals: dict[str, Any] = {"status": status, "updated_at": epoch()}
        if frozen_until is not None:
            vals["frozen_until"] = frozen_until
        if fail_streak is not None:
            vals["fail_streak"] = fail_streak
        await session.execute(update(account_tbl).where(
            account_tbl.c.account == account).values(**vals))
        await session.flush()

    @staticmethod
    async def set_wallet(session: AsyncSession, account: str, balance: Decimal) -> None:
        from app.db.models import account as account_tbl
        await session.execute(update(account_tbl).where(account_tbl.c.account == account).values(
            wallet_balance=_q2(balance), last_check_at=epoch(), updated_at=epoch()))
        await session.flush()


def dict_table(name: str):
    from app.db import models as m
    return getattr(m, name)


# ══════════════════════════════════════════════════════════
# 资金池
# ══════════════════════════════════════════════════════════
class CapitalRepo:
    POOLS = ("cash", "wallet")

    @staticmethod
    async def init_pool(session: AsyncSession, pool: str, account: str,
                        balance: Decimal) -> None:
        now = epoch()
        stmt = _upsert(session, capital_pool, [{
            "pool": pool, "account": account, "balance": _q2(balance),
            "locked": _q2(Decimal("0")), "updated_at": now,
        }], ["pool", "account"], ["updated_at"])
        await session.execute(stmt)
        await session.flush()

    @staticmethod
    async def get(session: AsyncSession, pool: str, account: str) -> dict:
        res = await session.execute(select(capital_pool).where(and_(
            capital_pool.c.pool == pool, capital_pool.c.account == account)))
        m = res.mappings().first()
        if not m:
            bal = settings.CAPITAL_CASH if pool == "cash" else settings.CAPITAL_WALLET
            await CapitalRepo.init_pool(session, pool, account, bal)
            return {"pool": pool, "account": account, "balance": bal, "locked": Decimal("0")}
        d = dict(m)
        d["balance"] = to_dec(d["balance"])
        d["locked"] = to_dec(d.get("locked") or 0)
        return d

    @staticmethod
    async def available(session: AsyncSession, pool: str, account: str) -> Decimal:
        p = await CapitalRepo.get(session, pool, account)
        return to_dec(p["balance"]) - to_dec(p["locked"])

    @staticmethod
    async def apply(session: AsyncSession, pool: str, account: str, delta: Decimal,
                    ref_type: str, ref_id: str | None = None, note: str | None = None,
                    check_sufficient: bool = True) -> Decimal:
        p = await CapitalRepo.get(session, pool, account)
        bal = to_dec(p["balance"])
        new_bal = bal + to_dec(delta)
        if check_sufficient and new_bal < Decimal("-0.01"):
            raise ValueError(f"insufficient {pool} balance: {bal} + {delta} = {new_bal}")
        await session.execute(update(capital_pool).where(and_(
            capital_pool.c.pool == pool, capital_pool.c.account == account)).values(
            balance=_q2(new_bal), updated_at=epoch()))
        await session.execute(insert(capital_ledger).values(
            entry_id=uuid.uuid4().hex[:24], ts=epoch(), pool=pool, account=account,
            delta=_q2(delta), balance_after=_q2(new_bal), ref_type=ref_type,
            ref_id=ref_id, note=note,
        ))
        await session.flush()
        return new_bal

    @staticmethod
    async def top_up(session: AsyncSession, pool: str, account: str,
                     target: Decimal, ref: str = "DEPOSIT") -> Decimal:
        """把池子余额对齐到 target (差额记一笔 ledger). 用于 CLI --capital 注入."""
        p = await CapitalRepo.get(session, pool, account)
        cur = to_dec(p["balance"])
        target = yuan(target)
        delta = target - cur
        if abs(delta) < Decimal("0.01"):
            return cur
        return await CapitalRepo.apply(session, pool, account, delta,
                                       ref_type="ADJUST", ref_id=None,
                                       note=f"{ref} align {float(cur):.2f} -> {float(target):.2f}",
                                       check_sufficient=False)

    @staticmethod
    async def snapshot(session: AsyncSession) -> dict[str, dict]:
        out: dict[str, dict] = {}
        for pool in CapitalRepo.POOLS:
            res = await session.execute(select(capital_pool).where(capital_pool.c.pool == pool))
            rows = [dict(m) for m in res.mappings()]
            out[pool] = {
                "balance": float(sum(to_dec(r["balance"]) for r in rows)) if rows else 0.0,
                "locked": float(sum(to_dec(r.get("locked") or 0) for r in rows)) if rows else 0.0,
                "accounts": len(rows),
            }
        return out

    @staticmethod
    async def ledger(session: AsyncSession, limit: int = 200) -> list[dict]:
        res = await session.execute(
            select(capital_ledger).order_by(capital_ledger.c.ts.desc()).limit(limit))
        out = []
        for m in res.mappings():
            d = dict(m)
            d["delta"] = float(to_dec(d["delta"]))
            d["balance_after"] = float(to_dec(d["balance_after"]))
            out.append(d)
        return out


# ══════════════════════════════════════════════════════════
# 资产状态机
# ══════════════════════════════════════════════════════════
class AssetRepo:
    @staticmethod
    async def upsert(session: AsyncSession, *, assetid: str, account: str, item_key: str,
                     acquired_at: int, hold_until: int, cost_basis: Decimal,
                     state: str = "COOLDOWN", source_venue: str | None = None,
                     order_id: str | None = None) -> None:
        stmt = _upsert(session, asset, [{
            "assetid": assetid, "account": account, "item_key": item_key,
            "state": state, "acquired_at": acquired_at, "hold_until": hold_until,
            "cost_basis": _q2(cost_basis), "source_venue": source_venue,
            "order_id": order_id, "updated_at": epoch(),
        }], ["assetid"], ["state", "hold_until", "cost_basis", "source_venue",
                          "order_id", "updated_at"])
        await session.execute(stmt)
        await session.flush()

    @staticmethod
    async def transition(session: AsyncSession, assetid: str, to_state: str,
                         **fields) -> bool:
        """状态机校验: COOLDOWN→AVAILABLE→LISTED→SOLD (不回退)."""
        order = {"COOLDOWN": 0, "AVAILABLE": 1, "LISTED": 2, "SOLD": 3}
        res = await session.execute(select(asset.c.state).where(asset.c.assetid == assetid))
        row = res.first()
        if not row:
            return False
        cur = row[0]
        if order.get(to_state, -1) < order.get(cur, -1):
            log.warning("illegal asset transition", assetid=assetid, frm=cur, to=to_state)
            return False
        vals = {"state": to_state, "updated_at": epoch(), **fields}
        await session.execute(update(asset).where(asset.c.assetid == assetid).values(**vals))
        await session.flush()
        return True

    @staticmethod
    async def mature(session: AsyncSession) -> int:
        """把冷却到期的 COOLDOWN 资产推进到 AVAILABLE."""
        res = await session.execute(update(asset).where(and_(
            asset.c.state == "COOLDOWN", asset.c.hold_until <= epoch())).values(
            state="AVAILABLE", updated_at=epoch()))
        await session.flush()
        return res.rowcount or 0

    @staticmethod
    async def by_state(session: AsyncSession, state: str, limit: int = 500,
                       account: str | None = None) -> list[dict]:
        q = select(asset).where(asset.c.state == state).limit(limit)
        if account:
            q = q.where(asset.c.account == account)
        res = await session.execute(q)
        return [dict(m) for m in res.mappings()]

    @staticmethod
    async def summary(session: AsyncSession) -> dict[str, int]:
        res = await session.execute(
            select(asset.c.state, func.count()).group_by(asset.c.state))
        return {k: int(v) for k, v in res}


# ══════════════════════════════════════════════════════════
# 事件日历
# ══════════════════════════════════════════════════════════
class EventRepo:
    @staticmethod
    async def upsert(session: AsyncSession, *, event_id: str, name: str, appid: int,
                     starts_at: int, ends_at: int, relax: float = 0.0,
                     tags: str = "", note: str = "") -> None:
        stmt = _upsert(session, event_calendar, [{
            "event_id": event_id, "name": name, "appid": appid,
            "starts_at": starts_at, "ends_at": ends_at,
            "relax": _q2(relax) or Decimal("0"), "tags": tags, "note": note,
        }], ["event_id"], ["name", "starts_at", "ends_at", "relax", "tags", "note"])
        await session.execute(stmt)
        await session.flush()

    @staticmethod
    async def active(session: AsyncSession, at_ts: int | None = None,
                     appid: int | None = None) -> list[dict]:
        ts = at_ts if at_ts is not None else epoch()
        q = select(event_calendar).where(and_(
            event_calendar.c.starts_at <= ts, event_calendar.c.ends_at >= ts))
        if appid is not None:
            q = q.where(event_calendar.c.appid == appid)
        res = await session.execute(q)
        return [dict(m) for m in res.mappings()]

    @staticmethod
    async def between(session: AsyncSession, start_ts: int, end_ts: int) -> list[dict]:
        res = await session.execute(select(event_calendar).where(and_(
            event_calendar.c.ends_at >= start_ts, event_calendar.c.starts_at <= end_ts)))
        return [dict(m) for m in res.mappings()]


# ══════════════════════════════════════════════════════════
# 黑名单
# ══════════════════════════════════════════════════════════
class BlacklistRepo:
    @staticmethod
    async def add(session: AsyncSession, item_key: str, reason: str, code: str,
                  until: int | None = None) -> None:
        stmt = _upsert(session, blacklist, [{
            "item_key": item_key, "reason": reason, "code": code,
            "until": until, "created_at": epoch(),
        }], ["item_key"], ["reason", "code", "until", "created_at"])
        await session.execute(stmt)
        await session.flush()

    @staticmethod
    async def is_blocked(session: AsyncSession, item_key: str) -> tuple[bool, str | None]:
        res = await session.execute(select(blacklist).where(blacklist.c.item_key == item_key))
        m = res.mappings().first()
        if not m:
            return False, None
        d = dict(m)
        if d["until"] is not None and d["until"] <= epoch():
            return False, None
        return True, d["reason"]

    @staticmethod
    async def all(session: AsyncSession) -> list[dict]:
        res = await session.execute(select(blacklist).order_by(blacklist.c.created_at.desc()))
        return [dict(m) for m in res.mappings()]


# ══════════════════════════════════════════════════════════
# 决策 / 告警
# ══════════════════════════════════════════════════════════
class DecisionRepo:
    @staticmethod
    async def add(session: AsyncSession, rows: list[dict]) -> int:
        if not rows:
            return 0
        now = epoch()
        payload = []
        for r in rows:
            payload.append({
                "decision_id": r.get("decision_id") or uuid.uuid4().hex[:24],
                "ts": r.get("ts", now), "mode": r.get("mode", "LIVE"),
                "route": r.get("route", "A"), "item_key": r["item_key"],
                "p_buy": _q2(r["p_buy"]), "p_sell": _q2(r["p_sell"]),
                "net_profit": _q2(r.get("net_profit", 0)),
                "roi": to_dec(r.get("roi", 0)).quantize(Decimal("0.00000001")),
                "annualized": to_dec(r.get("annualized", 0)).quantize(Decimal("0.00000001")),
                "regime": r.get("regime"), "pct_rank": r.get("pct_rank"),
                "z_score": r.get("z_score"), "imbalance": r.get("imbalance"),
                "qty": int(r.get("qty", 1)), "selected": bool(r.get("selected", False)),
                "reject_reason": (r.get("reject_reason") or "")[:250] or None,
                "detail": json.dumps(r.get("detail"), ensure_ascii=False)
                if r.get("detail") else None,
            })
        for i in range(0, len(payload), 200):
            await session.execute(insert(decision), payload[i:i + 200])
        await session.flush()
        return len(payload)

    @staticmethod
    async def recent(session: AsyncSession, limit: int = 200,
                     selected_only: bool = False) -> list[dict]:
        q = select(decision).order_by(decision.c.ts.desc()).limit(limit)
        if selected_only:
            q = q.where(decision.c.selected.is_(True))
        res = await session.execute(q)
        out = []
        for m in res.mappings():
            d = dict(m)
            for k in ("p_buy", "p_sell", "net_profit", "roi", "annualized"):
                if d.get(k) is not None:
                    d[k] = float(d[k])
            out.append(d)
        return out


class AlertRepo:
    @staticmethod
    async def add(session: AsyncSession, level: str, code: str, message: str,
                  account: str | None = None, detail: dict | None = None) -> str:
        alert_id = uuid.uuid4().hex[:20]
        await session.execute(insert(alert).values(
            alert_id=alert_id, ts=epoch(), level=level, account=account, code=code,
            message=message[:2000], detail=json.dumps(detail, ensure_ascii=False)
            if detail else None, delivered=False,
        ))
        await session.flush()
        return alert_id

    @staticmethod
    async def recent(session: AsyncSession, limit: int = 100) -> list[dict]:
        res = await session.execute(select(alert).order_by(alert.c.ts.desc()).limit(limit))
        return [dict(m) for m in res.mappings()]


__all__ = [
    "SnapshotRepo", "TickRepo", "CheckpointRepo", "RunRepo", "ItemRepo", "OrderRepo", "AccountRepo",
    "CapitalRepo", "AssetRepo", "EventRepo", "BlacklistRepo", "DecisionRepo", "AlertRepo",
    "dict_table",
]
