"""数据库引擎与会话工厂。"""

from pathlib import Path
from typing import Any

from sqlalchemy import event
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

SQLITE_BACKEND = "sqlite"
IN_MEMORY_DATABASE = ":memory:"

SessionFactory = async_sessionmaker[AsyncSession]


def _enable_sqlite_foreign_keys(dbapi_connection: Any, _record: Any) -> None:
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


def create_engine(database_url: str) -> AsyncEngine:
    """创建异步引擎；SQLite 会自动创建数据库所在目录并开启外键约束。

    Args:
        database_url: 如 ``sqlite+aiosqlite:///data/note_cue.db``。
    """
    url = make_url(database_url)
    if url.get_backend_name() == SQLITE_BACKEND and url.database and url.database != IN_MEMORY_DATABASE:
        Path(url.database).parent.mkdir(parents=True, exist_ok=True)
    engine = create_async_engine(database_url)
    if url.get_backend_name() == SQLITE_BACKEND:
        event.listen(engine.sync_engine, "connect", _enable_sqlite_foreign_keys)
    return engine


def create_session_factory(engine: AsyncEngine) -> SessionFactory:
    """创建会话工厂；提交后对象不过期，便于在会话外读取已加载字段。"""
    return async_sessionmaker(engine, expire_on_commit=False)
