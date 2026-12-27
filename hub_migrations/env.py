"""管理后台的 Alembic 迁移环境：数据库地址来自 HubSettings（HUB_DATABASE_URL），模型是共享账号表加 ``HubBase``。

结构与 ``migrations/env.py`` 相同，只有配置、模型与版本表名不同。
"""

import asyncio
from logging.config import fileConfig

from alembic import context
from sqlalchemy import event, pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

from note_cue_hub.config import HubSettings
from note_cue_hub.model.orm import HUB_VERSION_TABLE, build_hub_metadata

DATABASE_URL_ATTRIBUTE = "database_url"
CONFIGURE_LOGGER_ATTRIBUTE = "configure_logger"
SQLITE_DIALECT = "sqlite"
SQLITE_BEGIN = "BEGIN"

config = context.config

# 程序内调用迁移时不重置应用的日志配置
if config.config_file_name is not None and config.attributes.get(CONFIGURE_LOGGER_ATTRIBUTE, True):
    fileConfig(config.config_file_name)

target_metadata = build_hub_metadata()
database_url = config.attributes.get(DATABASE_URL_ATTRIBUTE) or HubSettings().database_url
config.set_main_option("sqlalchemy.url", database_url)


def run_migrations_offline() -> None:
    """离线模式：只生成 SQL。"""
    context.configure(
        url=database_url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        render_as_batch=True,
        version_table=HUB_VERSION_TABLE,
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    """在给定连接上执行迁移；SQLite 需要 batch 模式才能修改列。"""
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        render_as_batch=True,
        version_table=HUB_VERSION_TABLE,
    )
    with context.begin_transaction():
        context.run_migrations()


def _use_transactional_ddl(sync_engine) -> None:
    """SQLite：由 SQLAlchemy 自己发 ``BEGIN``，让建表、改表与数据回填都在同一个事务里。

    驱动默认的「旧事务模式」遇到 DDL 不会开事务、每条语句自动提交，迁移中途失败会留下建了一半的表，
    重跑时报「表已存在」。做法见 SQLAlchemy 文档 SQLite 方言「Enabling Non-Legacy SQLite Transactional Modes」：
    连接时把驱动的 ``isolation_level`` 置为 None（驱动不再自己发 BEGIN），在 ``begin`` 事件里发 ``BEGIN``。
    """

    @event.listens_for(sync_engine, "connect")
    def _disable_driver_begin(dbapi_connection, _connection_record) -> None:
        dbapi_connection.isolation_level = None

    @event.listens_for(sync_engine, "begin")
    def _emit_begin(connection) -> None:
        connection.exec_driver_sql(SQLITE_BEGIN)


async def run_async_migrations() -> None:
    """在线模式：用异步引擎连接数据库执行迁移。"""
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    if connectable.dialect.name == SQLITE_DIALECT:
        _use_transactional_ddl(connectable.sync_engine)
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_async_migrations())
