"""pytest 共享夹具: 每个测试用独立临时 SQLite, 不污染生产库."""
from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest
import pytest_asyncio

os.environ.setdefault("LOG_JSON", "false")
os.environ.setdefault("LOG_LEVEL", "WARNING")

# 关键: app.config.settings 是模块级单例, 各模块用 `from app.config import settings`
# 拿的是同一个对象引用. 测试隔离必须改这个对象的属性, 而不是 reload 换新对象,
# 否则已导入的模块仍指向旧 URL.
from app.config import settings as S  # noqa: E402


@pytest.fixture(scope="session")
def event_loop():
    loop = asyncio.new_event_loop()
    yield loop
    loop.close()


@pytest_asyncio.fixture
async def db(tmp_path: Path):
    from app.db.base import DB

    db_file = tmp_path / "test.db"
    prev_url = S.DB_URL
    S.DB_URL = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    S.PARTITION_BY_DAY = True

    DB._engine = None
    DB._session_factory = None
    DB._partitions.clear()
    DB._partitions_synced_at = 0.0

    await DB.init_schema(create_partitions_days=2)
    try:
        yield DB
    finally:
        await DB.close()
        S.DB_URL = prev_url
        DB._engine = None
        DB._session_factory = None
        DB._partitions.clear()
        DB._partitions_synced_at = 0.0


@pytest_asyncio.fixture
async def session(db):
    async with db.session() as s:
        yield s


@pytest.fixture
def synth_rows():
    """15 分钟步长、30 天的合成序列 (纯内存, 不落库)."""
    from datetime import timedelta

    from app.collect.collector import DEFAULT_TARGETS, SyntheticCollector
    from app.core.timeutil import utcnow

    sc = SyntheticCollector(seed=99, step_min=15)
    end = utcnow()
    start = end - timedelta(days=30)
    name = DEFAULT_TARGETS[0][0]
    return name, sc.series(name, start, end, step_min=15)
