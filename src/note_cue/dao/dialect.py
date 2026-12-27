"""方言相关的 SQL 构造集中在这里：「插入时忽略重复」「冲突时更新」按当前连接的方言选 SQLite / PostgreSQL 各自的写法。

DAO 里需要这类语句时一律经这里构造，不在别处 import 某个方言的 ``insert``。
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from sqlalchemy import ColumnElement, func, text
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.dao.errors import wrap_dao_errors

SQLITE_DIALECT = "sqlite"
POSTGRESQL_DIALECT = "postgresql"
BEGIN_IMMEDIATE = text("BEGIN IMMEDIATE")


class UnsupportedDialectError(Exception):
    """当前数据库方言不在支持范围（只支持 SQLite 与 PostgreSQL）。"""


def dialect_name(session: AsyncSession) -> str:
    """会话绑定的数据库方言名。"""
    return session.get_bind().dialect.name


def upsert_insert(session: AsyncSession, table: Any) -> sqlite.Insert | postgresql.Insert:
    """返回支持 ``on_conflict_do_nothing`` / ``on_conflict_do_update`` 的 INSERT 构造器。

    Args:
        session: 当前会话，用来判断方言。
        table: ORM 类或 ``Table``。

    Raises:
        UnsupportedDialectError: 方言既不是 SQLite 也不是 PostgreSQL。
    """
    name = dialect_name(session)
    if name == SQLITE_DIALECT:
        return sqlite.insert(table)
    if name == POSTGRESQL_DIALECT:
        return postgresql.insert(table)
    raise UnsupportedDialectError(f"unsupported dialect: {name}")


class LateWriteLockError(Exception):
    """事务里已经执行过查询才来取写锁：那些查询不在写事务里，读到的可能已经过期。属于调用方的编程错误。"""


@wrap_dao_errors
async def begin_write(session: AsyncSession) -> None:
    """SQLite：让当前事务一开始就拿到写锁，给「先读、在 Python 里算、再写回」的操作用；PostgreSQL 什么也不做。

    SQLite 没有行锁，驱动又只在第一条写语句之前才发 ``BEGIN``：在那之前的 SELECT 不属于任何事务，读完到写入之间
    别的会话可以提交，写回去的就是过期的值。先取写锁，读和写就在同一个串行的写事务里。PostgreSQL 靠
    ``SELECT ... FOR UPDATE`` 锁住要改的行。

    须在事务的第一条查询之前调用，service 层一律经 ``database.write_session`` 进入；事务里已经写过（已持有写锁）时
    什么也不做。调用后到提交之前，不得等待网络请求，
    也不得在别的会话里写库，否则对方要一直等到 ``busy_timeout``。

    Raises:
        DAOError: 等了 ``busy_timeout`` 仍拿不到写锁。
        LateWriteLockError: SQLite 上本事务已经执行过查询，却还没有写锁。
    """
    if dialect_name(session) != SQLITE_DIALECT:
        return
    # 要在取连接之前看：取连接本身就会让会话进入事务
    has_started = session.in_transaction()
    raw_connection = await (await session.connection()).get_raw_connection()
    if raw_connection.driver_connection.in_transaction:
        return
    if has_started:
        raise LateWriteLockError("begin_write must run before the first query of the transaction")
    await session.execute(BEGIN_IMMEDIATE)


@asynccontextmanager
async def conflict_savepoint(session: AsyncSession) -> AsyncIterator[None]:
    """包住可能撞上唯一约束的单条语句：PostgreSQL 里语句失败会让整个事务作废，用保存点只退回这一条。

    SQLite 不需要：写事务本身串行，条件写在语句里就不会再撞约束；而且驱动在保存点之前不发 ``BEGIN``，
    释放保存点等于提交，反而会把调用方的事务提前拆开。
    """
    if dialect_name(session) != POSTGRESQL_DIALECT:
        yield
        return
    async with session.begin_nested():
        yield


def least(session: AsyncSession, left: Any, right: Any) -> ColumnElement[Any]:
    """两个值里较小的那个：SQLite 用两参 ``min``，PostgreSQL 用 ``LEAST``。任一为 NULL 时两边结果不同，调用方先补齐。

    Raises:
        UnsupportedDialectError: 方言既不是 SQLite 也不是 PostgreSQL。
    """
    name = dialect_name(session)
    if name == SQLITE_DIALECT:
        return func.min(left, right)
    if name == POSTGRESQL_DIALECT:
        return func.least(left, right)
    raise UnsupportedDialectError(f"unsupported dialect: {name}")


def greatest(session: AsyncSession, left: Any, right: Any) -> ColumnElement[Any]:
    """两个值里较大的那个：SQLite 用两参 ``max``，PostgreSQL 用 ``GREATEST``。

    Raises:
        UnsupportedDialectError: 方言既不是 SQLite 也不是 PostgreSQL。
    """
    name = dialect_name(session)
    if name == SQLITE_DIALECT:
        return func.max(left, right)
    if name == POSTGRESQL_DIALECT:
        return func.greatest(left, right)
    raise UnsupportedDialectError(f"unsupported dialect: {name}")
