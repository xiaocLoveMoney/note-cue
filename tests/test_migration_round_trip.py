"""空库上迁移往返：升到 head → 降回多用户之前的 ``361ed094ab61`` → 再升回 head，两次升级后的表结构都与 ORM 无差异。

默认在临时 SQLite 上跑；设了 ``TEST_DATABASE_URL``（PostgreSQL）时在该库上跑，开始前清空 public schema。
"""

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import AsyncEngine

from note_cue.dao.database import create_engine
from note_cue.model.orm import Base
from tests.fakes import test_database_url as resolve_test_database_url
from tests.test_notification_index_migration import _config

HEAD_REVISION = "head"
PRE_MULTI_USER_REVISION = "361ed094ab61"
POSTGRES_PREFIX = "postgresql"
MULTI_USER_TABLES = frozenset(
    {"app_user", "invite_code", "auth_token", "audit_log", "user_setting", "user_profile", "announcement"}
)
"""多用户迁移新建的表：降级后应当全部消失。"""


@pytest.fixture
async def empty_db(tmp_path: Path) -> AsyncIterator[tuple[str, AsyncEngine]]:
    url = resolve_test_database_url(tmp_path)
    engine = create_engine(url)
    if url.startswith(POSTGRES_PREFIX):
        async with engine.begin() as connection:
            await connection.execute(text("DROP SCHEMA public CASCADE"))
            await connection.execute(text("CREATE SCHEMA public"))
    try:
        yield url, engine
    finally:
        await engine.dispose()


async def _migrate(url: str, revision: str, *, down: bool = False) -> None:
    action = command.downgrade if down else command.upgrade
    await asyncio.to_thread(action, _config(url), revision)


async def _schema_diff(engine: AsyncEngine) -> list:
    async with engine.connect() as connection:
        return await connection.run_sync(
            lambda sync_conn: compare_metadata(MigrationContext.configure(sync_conn), Base.metadata)
        )


async def _table_names(engine: AsyncEngine) -> set[str]:
    async with engine.connect() as connection:
        return await connection.run_sync(lambda sync_conn: set(inspect(sync_conn).get_table_names()))


async def test_upgrade_downgrade_upgrade_matches_models(empty_db: tuple[str, AsyncEngine]) -> None:
    url, engine = empty_db
    await _migrate(url, HEAD_REVISION)
    assert await _schema_diff(engine) == []
    await _migrate(url, PRE_MULTI_USER_REVISION, down=True)
    assert MULTI_USER_TABLES.isdisjoint(await _table_names(engine))
    await _migrate(url, HEAD_REVISION)
    assert await _schema_diff(engine) == []
