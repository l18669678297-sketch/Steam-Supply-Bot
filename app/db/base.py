"""引擎 / 会话 / schema 建立 / 按天分区管理."""
from __future__ import annotations

import asyncio
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.schema import CreateIndex, CreateTable
from sqlalchemy.dialects import postgresql, sqlite

from app.config import settings
from app.core.logging import get_logger
from app.core.timeutil import day_key, day_range, utcnow
from app.db.models import ALL_TABLES, metadata, price_tick

log = get_logger("db.base")

TICK_BASE = "price_tick"
_PARTITION_SEP = "_"


def tick_partition_name(day: str) -> str:
    return f"{TICK_BASE}{_PARTITION_SEP}{day}"


class DB:
    """全局引擎持有者. 惰性建连, 支持 SQLite / PostgreSQL."""

    _engine: AsyncEngine | None = None
    _session_factory: async_sessionmaker[AsyncSession] | None = None
    _init_lock = asyncio.Lock()
    _partitions: set[str] = set()
    _partitions_synced_at: float = 0.0

    # ───────────────────── 连接 ─────────────────────
    @classmethod
    def engine(cls) -> AsyncEngine:
        if cls._engine is None:
            url = settings.DB_URL
            kwargs: dict[str, Any] = {"echo": settings.DB_ECHO, "future": True}
            if url.startswith("sqlite"):
                kwargs["connect_args"] = {"timeout": 30, "check_same_thread": False}
            else:
                kwargs.update(
                    pool_size=settings.DB_POOL_SIZE,
                    max_overflow=settings.DB_POOL_SIZE,
                    pool_pre_ping=True,
                    pool_recycle=1800,
                )
            cls._engine = create_async_engine(url, **kwargs)
        return cls._engine

    @classmethod
    def session_factory(cls) -> async_sessionmaker[AsyncSession]:
        if cls._session_factory is None:
            cls._session_factory = async_sessionmaker(
                cls.engine(), expire_on_commit=False, class_=AsyncSession,
            )
        return cls._session_factory

    @classmethod
    def session(cls) -> AsyncSession:
        return cls.session_factory()()

    # ───────────────────── 建表 ─────────────────────
    @classmethod
    async def init_schema(cls, create_partitions_days: int = 3) -> None:
        async with cls._init_lock:
            eng = cls.engine()
            async with eng.begin() as conn:
                if settings.is_sqlite:
                    await conn.execute(text("PRAGMA journal_mode=WAL"))
                    await conn.execute(text("PRAGMA synchronous=NORMAL"))
                    await conn.execute(text("PRAGMA busy_timeout=30000"))
                    await conn.execute(text("PRAGMA foreign_keys=ON"))

                for tbl in ALL_TABLES:
                    if tbl.name == TICK_BASE:
                        continue  # 分区表单独处理
                    ddl = cls._create_table_ddl(conn, tbl)
                    await conn.execute(text(ddl))
                    for idx in tbl.indexes:
                        try:
                            await conn.execute(text(cls._create_index_ddl(conn, idx)))
                        except Exception:
                            pass  # 索引已存在

                await cls._init_tick_storage(conn, create_partitions_days)
            log.info("schema ready", url=settings.DB_URL.split("://")[0],
                     partitioned=settings.PARTITION_BY_DAY)

    @staticmethod
    def _create_table_ddl(conn, tbl) -> str:
        dialect = conn.dialect
        if dialect.name == "postgresql":
            comp = CreateTable(tbl).compile(dialect=postgresql.dialect())
        else:
            comp = CreateTable(tbl).compile(dialect=sqlite.dialect())
        return str(comp).replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1)

    @staticmethod
    def _create_index_ddl(conn, idx) -> str:
        dialect = conn.dialect
        if dialect.name == "postgresql":
            comp = CreateIndex(idx).compile(dialect=postgresql.dialect())
        else:
            comp = CreateIndex(idx).compile(dialect=sqlite.dialect())
        return str(comp).replace("CREATE INDEX ", "CREATE INDEX IF NOT EXISTS ", 1) \
                         .replace("CREATE UNIQUE INDEX ", "CREATE UNIQUE INDEX IF NOT EXISTS ", 1)

    @classmethod
    async def _init_tick_storage(cls, conn, days: int) -> None:
        """建 price_tick 存储: PG 声明式分区, SQLite 物理分表."""
        if settings.is_postgres:
            parent = str(
                CreateTable(price_tick).compile(dialect=postgresql.dialect())
            )
            parent = parent.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1)
            # 把尾部 ')' 换成分区子句
            head = parent.rstrip()
            assert head.endswith(")")
            parent = head[:-1].rstrip() + "\n) PARTITION BY RANGE (ts)"
            await conn.execute(text(parent))
            await conn.execute(text(
                "CREATE INDEX IF NOT EXISTS ix_tick_key_ts "
                "ON price_tick (item_key, source, ts)"
            ))
        # 预建最近 N 天 + 明天
        base = utcnow()
        for d in [day_key(base)] + day_range(base, base):
            await cls.ensure_partition(conn, d)
        # 顺带建未来 2 天
        from datetime import timedelta
        for i in range(1, max(2, days) + 1):
            await cls.ensure_partition(conn, day_key(base + timedelta(days=i)))

    @classmethod
    async def ensure_partition_via_session(cls, session, day: str) -> str:
        """在写数据前建好分区.

        SQLite 单写者: 必须先把 session 的写事务落盘(释放写锁),
        再用独立连接做 DDL, 否则 DDL 与 session 写事务互锁 30s 后失败.
        """
        name = tick_partition_name(day)
        if name in cls._partitions:
            return name
        await session.commit()
        async with cls.engine().begin() as conn:
            await cls.ensure_partition(conn, day)
        return name

    @classmethod
    async def ensure_partition(cls, conn, day: str) -> str:
        """幂等建日分区. 返回分区表名."""
        name = tick_partition_name(day)
        if name in cls._partitions:
            return name
        if settings.is_postgres:
            from datetime import datetime, timezone
            import datetime as _dt
            start = datetime.strptime(day, "%Y%m%d").replace(tzinfo=timezone.utc)
            end = start + _dt.timedelta(days=1)
            await conn.execute(text(
                f"CREATE TABLE IF NOT EXISTS {name} PARTITION OF {TICK_BASE} "
                f"FOR VALUES FROM ('{start.isoformat()}') TO ('{end.isoformat()}')"
            ))
        else:
            ddl = str(CreateTable(price_tick).compile(dialect=sqlite.dialect()))
            ddl = ddl.replace("CREATE TABLE price_tick", f"CREATE TABLE IF NOT EXISTS {name}", 1)
            await conn.execute(text(ddl))
            await conn.execute(text(
                f"CREATE INDEX IF NOT EXISTS ix_{name}_key_ts ON {name} (item_key, source, ts)"
            ))
        cls._partitions.add(name)
        return name

    # ───────────────────── 分区查询辅助 ─────────────────────
    @classmethod
    def tick_source_sql(cls, days: list[str]) -> list[str]:
        """返回需要 UNION ALL 的表名列表."""
        if settings.is_postgres:
            return [TICK_BASE]  # 分区裁剪由 PG 负责
        return [tick_partition_name(d) for d in days]

    @classmethod
    async def existing_partitions(cls, conn=None) -> set[str]:
        if settings.is_postgres:
            return {"price_tick"}
        if conn is None:
            async with cls.engine().connect() as c:
                rows = await c.execute(text(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'price_tick_%'"
                ))
                return {r[0] for r in rows}
        rows = await conn.execute(text(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'price_tick_%'"
        ))
        return {r[0] for r in rows}

    @classmethod
    async def close(cls) -> None:
        if cls._engine is not None:
            await cls._engine.dispose()
            cls._engine = None
            cls._session_factory = None
            cls._partitions.clear()


async def get_session() -> AsyncSession:  # FastAPI 依赖
    async with DB.session() as s:
        yield s


__all__ = ["DB", "get_session", "tick_partition_name", "TICK_BASE", "metadata"]
