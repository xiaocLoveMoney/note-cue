"""Alembic 迁移环境：数据库地址来自 Settings（DATABASE_URL），模型元数据来自 note_cue.model.orm。"""

import asyncio
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

from note_cue.config import Settings
from note_cue.model.orm import Base

DATABASE_URL_ATTRIBUTE = "database_url"
CONFIGURE_LOGGER_ATTRIBUTE = "configure_logger"

config = context.config

# 程序内调用迁移时不重置应用的日志配置
if config.config_file_name is not None and config.attributes.get(CONFIGURE_LOGGER_ATTRIBUTE, True):
    fileConfig(config.config_file_name)

target_metadata = Base.metadata
database_url = config.attributes.get(DATABASE_URL_ATTRIBUTE) or Settings().database_url
config.set_main_option("sqlalchemy.url", database_url)


def run_migrations_offline() -> None:
    """离线模式：只生成 SQL。"""
    context.configure(
        url=database_url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        render_as_batch=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    """在给定连接上执行迁移；SQLite 需要 batch 模式才能修改列。"""
    context.configure(connection=connection, target_metadata=target_metadata, render_as_batch=True)
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    """在线模式：用异步引擎连接数据库执行迁移。"""
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_async_migrations())
