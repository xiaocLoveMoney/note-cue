"""数据库引擎与会话工厂。"""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from sqlalchemy import event, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from note_cue.dao.dialect import SQLITE_DIALECT, begin_write, dialect_name
from note_cue.dao.errors import wrap_dao_errors

SQLITE_BACKEND = "sqlite"
POSTGRESQL_BACKEND = "postgresql"
PG_POOL_SIZE = 10
"""PostgreSQL 连接池常驻连接数：单进程 + 定时任务并发有限，10 个足够 30 人规模。"""
PG_MAX_OVERFLOW = 10
"""高峰时允许临时多开的连接数。"""
PG_POOL_TIMEOUT_SECONDS = 30
PG_POOL_RECYCLE_SECONDS = 1800
"""连接最长复用时间，避免被数据库或中间网络设备的空闲超时断开后拿到死连接。"""
IN_MEMORY_DATABASE = ":memory:"
SQLITE_BUSY_TIMEOUT_MILLIS = 30_000
"""拿不到写锁时等待的毫秒数；sqlite3 默认只等 5 秒，补漏与实时消息并发写库时不够。"""
SQLITE_JOURNAL_MODE_WAL = "wal"
SQLITE_OPTIMIZE_MASK = 0x10012
"""``PRAGMA optimize`` 的选项：执行 ANALYZE（0x02）、限制单次分析的行数（0x10）、检查全部表（0x10000）。

连接池里的连接不一定查过每张表，缺省选项只看本连接用过的表，在这里会漏掉。
"""
STATISTICS_REFRESH_HOURS = 24
"""刷新 SQLite 统计信息的间隔。"""
DRIVER_LOGGER_NAME = "aiosqlite"
"""aiosqlite 在 DEBUG 级别会把每条语句连同参数（消息原文、QQ 号、昵称）打进日志。"""

SessionFactory = async_sessionmaker[AsyncSession]


def _configure_sqlite_connection(dbapi_connection: Any, _record: Any) -> None:
    """每个新连接：开外键约束、设写锁等待时间、切到 WAL。

    WAL 让读不再阻塞写、写也不阻塞读；它记在数据库文件里，已有的库第一次连上时自动切换，
    内存库不支持 WAL，PRAGMA 会保持 memory 模式而不报错。
    """
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MILLIS:d}")
    cursor.execute(f"PRAGMA journal_mode={SQLITE_JOURNAL_MODE_WAL}")
    cursor.close()


def create_engine(database_url: str) -> AsyncEngine:
    """创建异步引擎。

    SQLite：自动创建数据库所在目录，并开启外键约束、写锁等待与 WAL。
    PostgreSQL（``postgresql+asyncpg://``）：使用有上限的连接池，取连接前探活。

    报错时不在异常与日志里带 SQL 参数（``hide_parameters``）：参数里有消息原文、QQ 号与昵称。

    Args:
        database_url: 如 ``sqlite+aiosqlite:///data/note_cue.db`` 或 ``postgresql+asyncpg://user@host/db``。
    """
    url = make_url(database_url)
    if url.get_backend_name() == SQLITE_BACKEND and url.database and url.database != IN_MEMORY_DATABASE:
        Path(url.database).parent.mkdir(parents=True, exist_ok=True)
    # 即使应用开了 DEBUG，驱动日志也只放行 WARNING 以上，避免绕过 hide_parameters 泄露参数
    logging.getLogger(DRIVER_LOGGER_NAME).setLevel(logging.WARNING)
    options: dict[str, Any] = {}
    if url.get_backend_name() == POSTGRESQL_BACKEND:
        options = {
            "pool_size": PG_POOL_SIZE,
            "max_overflow": PG_MAX_OVERFLOW,
            "pool_timeout": PG_POOL_TIMEOUT_SECONDS,
            "pool_recycle": PG_POOL_RECYCLE_SECONDS,
            "pool_pre_ping": True,
        }
    engine = create_async_engine(database_url, hide_parameters=True, **options)
    if url.get_backend_name() == SQLITE_BACKEND:
        event.listen(engine.sync_engine, "connect", _configure_sqlite_connection)
    return engine


def create_session_factory(engine: AsyncEngine) -> SessionFactory:
    """创建会话工厂；提交后对象不过期，便于在会话外读取已加载字段。"""
    return async_sessionmaker(engine, expire_on_commit=False)


@asynccontextmanager
async def write_session(session_factory: SessionFactory) -> AsyncIterator[AsyncSession]:
    """「先读、在 Python 里算、再写回」的操作用的会话：进入时就取得写锁（见 ``begin_write``），正常退出时提交。

    代码块里抛出异常时不提交，会话关闭时回滚。块内不得等待网络请求，也不得在别的会话里写库。
    PostgreSQL 上没有整库的写锁，要改的行仍须用 ``item_dao.lock_item`` 这类函数锁住。

    Raises:
        DAOError: 等了 ``busy_timeout`` 仍拿不到写锁。
    """
    async with session_factory() as session:
        await begin_write(session)
        yield session
        await session.commit()


@wrap_dao_errors
async def refresh_statistics(session: AsyncSession) -> None:
    """SQLite：让规划器的统计信息跟上数据量，选对连接顺序；表没有明显变化时几乎不做事。

    PostgreSQL 由 autovacuum 维护统计信息，这里什么也不做。

    Raises:
        DAOError: 执行失败，例如一直拿不到写锁。
    """
    if dialect_name(session) != SQLITE_DIALECT:
        return
    await session.execute(text(f"PRAGMA optimize={SQLITE_OPTIMIZE_MASK:d}"))
    await session.commit()
