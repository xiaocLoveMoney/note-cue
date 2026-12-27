"""管理后台的迁移：结果与模型一致、可升可降、带 owner 占位行；启动初始化可以重复执行。

设了 ``TEST_DATABASE_URL`` 时在 PostgreSQL 上跑。
"""

import asyncio
from pathlib import Path

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import inspect, select

from note_cue.consts.auth_consts import OWNER_PLACEHOLDER_EMAIL, OWNER_PLACEHOLDER_USERNAME, Role, UserStatus
from note_cue.consts.setting_consts import SystemSettingKey
from note_cue.dao import app_setting_dao, user_dao
from note_cue.dao.database import create_engine, create_session_factory
from note_cue.model.account_orm import AppUser
from note_cue_hub.app_context import HubContext, build_context
from note_cue_hub.main import prepare_database
from note_cue_hub.model.orm import HUB_VERSION_TABLE, build_hub_metadata
from tests.hub.conftest import make_hub_settings

ROOT = Path(__file__).parent.parent.parent
HUB_INI = ROOT / "alembic_hub.ini"
HEAD = "head"
BASE = "base"
HUB_TABLES = {
    "app_user",
    "invite_code",
    "auth_token",
    "audit_log",
    "app_setting",
    "node",
    "node_install_token",
    "release",
}


async def _migrate(url: str, revision: str, *, down: bool = False) -> None:
    config = Config(str(HUB_INI))
    config.attributes["database_url"] = url
    config.attributes["configure_logger"] = False
    await asyncio.to_thread(command.downgrade if down else command.upgrade, config, revision)


async def _inspect_schema(url: str) -> tuple[set[str], list]:
    engine = create_engine(url)
    options = {"version_table": HUB_VERSION_TABLE, "compare_server_default": True}

    def read(connection) -> tuple[set[str], list]:
        context = MigrationContext.configure(connection, opts=options)
        return set(inspect(connection).get_table_names()), compare_metadata(context, build_hub_metadata())

    try:
        async with engine.connect() as connection:
            return await connection.run_sync(read)
    finally:
        await engine.dispose()


def test_metadata_has_only_hub_tables() -> None:
    """测试进程里加载过事务前台的业务表，合并出的 metadata 不能把它们带进来。"""
    assert set(build_hub_metadata().tables) == HUB_TABLES


async def test_upgrade_downgrade_upgrade_matches_models(hub_database_url: str) -> None:
    await _migrate(hub_database_url, HEAD)
    tables, diff = await _inspect_schema(hub_database_url)
    assert diff == []
    assert tables == HUB_TABLES | {HUB_VERSION_TABLE}
    await _migrate(hub_database_url, BASE, down=True)
    tables, _ = await _inspect_schema(hub_database_url)
    assert tables == {HUB_VERSION_TABLE}
    await _migrate(hub_database_url, HEAD)
    _, diff = await _inspect_schema(hub_database_url)
    assert diff == []


async def test_upgrade_inserts_placeholder_owner(hub_database_url: str) -> None:
    await _migrate(hub_database_url, HEAD)
    engine = create_engine(hub_database_url)
    try:
        async with create_session_factory(engine)() as session:
            rows = list(await session.scalars(select(AppUser)))
    finally:
        await engine.dispose()
    assert [(row.username, row.email) for row in rows] == [(OWNER_PLACEHOLDER_USERNAME, OWNER_PLACEHOLDER_EMAIL)]
    assert (rows[0].role, rows[0].status) == (Role.OWNER, UserStatus.ACTIVE)
    assert rows[0].password_hash == ""
    assert rows[0].must_change_password
    assert rows[0].account_key


async def _load_owner(context: HubContext) -> tuple[AppUser | None, int | None]:
    async with context.session_factory() as session:
        return await user_dao.get_owner(session), await app_setting_dao.get_initial_owner_id(session)


async def test_prepare_database_initializes_owner_once(hub_database_url: str) -> None:
    settings = make_hub_settings(hub_database_url, owner_username="Hub_Owner", owner_email="Owner@Example.test")
    context = build_context(settings)
    try:
        await prepare_database(context, HUB_INI)
        first, initial_id = await _load_owner(context)
        assert first is not None
        assert (first.username, first.email, first.id) == ("hub_owner", "owner@example.test", initial_id)
        assert first.must_change_password
        password = settings.dashboard_password.get_secret_value()
        assert await context.password_hasher.verify_async(first.password_hash, password)
        await prepare_database(context, HUB_INI)
        second, _ = await _load_owner(context)
        assert second is not None
        assert second.password_hash == first.password_hash
    finally:
        await context.close()


async def test_settings_table_has_only_hub_relevant_keys(hub_database_url: str) -> None:
    """启动初始化只写初始 owner，不带入事务前台的设置项。"""
    context = build_context(make_hub_settings(hub_database_url))
    try:
        await prepare_database(context, HUB_INI)
        async with context.session_factory() as session:
            stored = await app_setting_dao.list_values(session, list(SystemSettingKey))
    finally:
        await context.close()
    assert set(stored) == {SystemSettingKey.INITIAL_OWNER_ID}


@pytest.mark.parametrize("name", ["env.py", "script.py.mako"])
def test_migration_directory_is_separate(name: str) -> None:
    assert (ROOT / "hub_migrations" / name).is_file()
    assert "hub_migrations" in HUB_INI.read_text(encoding="utf-8")
