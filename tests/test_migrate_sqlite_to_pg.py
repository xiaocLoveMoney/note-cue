"""SQLite → PostgreSQL 搬迁工具。

需要一个 PostgreSQL：设环境变量 ``TEST_DATABASE_URL=postgresql+asyncpg://...`` 才运行，否则整个文件跳过。
测试会删除该库里 note-cue 的全部表，只能指向专门用于测试的库。

测试数据按 ORM 元数据自动生成（每张表同样行数、按类型造值、外键指向别的行、自引用与成环的外键指向
排序在后面的行），不依赖具体表结构；新增列或新表时无需改测试，除非用了这里没覆盖的列类型。
"""

import logging
import os
import socket
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Column,
    Float,
    ForeignKeyConstraint,
    Integer,
    MetaData,
    String,
    Table,
    delete,
    func,
    insert,
    select,
    update,
)
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from note_cue.dao.database import create_engine
from note_cue.dao.migration import upgrade_to_head
from note_cue.model.orm import Base
from note_cue.tools import migrate_sqlite_to_pg as tool

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "")
PROJECT_ROOT = Path(__file__).parent.parent
ALEMBIC_INI = PROJECT_ROOT / "alembic.ini"
ALEMBIC_VERSION_TABLE = "alembic_version"
ALEMBIC_VERSION_LENGTH = 32

ROW_COUNT = 7
SMALL_BATCH_SIZE = 3
"""小于行数，覆盖多批插入。"""
ID_BASE = 100
ID_STEP = 3
"""自增主键取 100、103、106……：最大 id 与行数不同，才能看出序列对齐的是最大 id。"""
BIG_INTEGER_BASE = 1_700_000_000_000
FLOAT_OFFSET = 0.5
TEXT_MARKER = "#"
DEFAULT_POSTGRES_PORT = 5432

pytestmark = pytest.mark.skipif(not TEST_DATABASE_URL, reason="TEST_DATABASE_URL (PostgreSQL) not set")

TABLES = list(Base.metadata.sorted_tables)


def _serial_primary_key(table: Table) -> Column[Any] | None:
    """单列、整数、不是外键的主键：由序列生成，测试里按 ``ID_BASE + i * ID_STEP`` 取值。

    显式关掉自增的（``qq_slot.id`` 来自槽位清单）没有序列，按普通列处理。
    """
    columns = list(table.primary_key.columns)
    if len(columns) != 1 or not isinstance(columns[0].type, Integer) or columns[0].foreign_keys:
        return None
    if columns[0].autoincrement is False:
        return None
    return columns[0]


def _primary_key_value(index: int) -> int:
    return ID_BASE + index * ID_STEP


def _scalar_value(column: Column[Any], index: int) -> Any:
    """按列类型造值；字符串以行号开头，截断后仍各行不同。"""
    column_type = column.type
    if isinstance(column_type, Boolean):
        return index % 2 == 0
    if isinstance(column_type, BigInteger):
        return BIG_INTEGER_BASE + index
    if isinstance(column_type, Integer):
        return index + 1
    if isinstance(column_type, Float):
        return index + FLOAT_OFFSET
    if isinstance(column_type, JSON):
        return [index]
    if isinstance(column_type, String):
        text = f"{index}{TEXT_MARKER}{column.table.name}.{column.name}"
        return text[: column_type.length] if column_type.length else text
    raise TypeError(f"test data generator does not cover {column_type!r} ({column.table.name}.{column.name})")


def _referenced_row(
    constraint: ForeignKeyConstraint, index: int, generated: dict[str, list[dict[str, Any]]]
) -> dict[str, Any]:
    referred = constraint.referred_table
    if referred.name in generated:
        return generated[referred.name][index]
    # 自引用或指向排序在后面的表：被引用的只能是按公式取值的自增主键
    primary_key = _serial_primary_key(referred)
    assert primary_key is not None, f"forward reference to {referred.name} without a serial primary key"
    return {primary_key.key: _primary_key_value(index)}


def _generate_rows() -> dict[str, list[dict[str, Any]]]:
    generated: dict[str, list[dict[str, Any]]] = {}
    for table in TABLES:
        serial = _serial_primary_key(table)
        # 列少的外键先填、复合外键后填并覆盖：重叠的列（如 user_id）与复合外键指向的行保持一致
        constraints = sorted(table.foreign_key_constraints, key=lambda item: len(item.columns))
        rows: list[dict[str, Any]] = []
        for index in range(ROW_COUNT):
            row = {column.key: _scalar_value(column, index) for column in table.columns}
            if serial is not None:
                row[serial.key] = _primary_key_value(index)
            for constraint in constraints:
                referenced = _referenced_row(constraint, (index + 1) % ROW_COUNT, generated)
                for column, element in zip(constraint.columns, constraint.elements, strict=True):
                    row[column.key] = referenced[element.column.key]
            rows.append(row)
        generated[table.name] = rows
    return generated


async def _build_source(path: Path) -> tuple[str, dict[str, list[dict[str, Any]]]]:
    """建一个迁移到 head、每张表 ``ROW_COUNT`` 行的 SQLite 库。"""
    url = f"sqlite+aiosqlite:///{path}"
    await upgrade_to_head(url, ALEMBIC_INI)
    rows = _generate_rows()
    # 不经 database.create_engine：它会打开外键约束，而前向引用的行要先于被引用行插入
    engine = create_async_engine(url)
    async with engine.begin() as connection:
        for table in reversed(TABLES):
            await connection.execute(delete(table))
        for table in TABLES:
            await connection.execute(insert(table), rows[table.name])
    await engine.dispose()
    return url, rows


def _drop_everything(connection: Any) -> None:
    Base.metadata.drop_all(connection)
    Table(ALEMBIC_VERSION_TABLE, MetaData(), Column("version_num", String(ALEMBIC_VERSION_LENGTH))).drop(
        connection, checkfirst=True
    )


@pytest.fixture(autouse=True)
def allow_test_database(network_guard: Any) -> None:
    """conftest 的网络隔离只放行本进程监听的端口：这里额外放行 ``TEST_DATABASE_URL`` 指向的那一个地址。"""
    url = make_url(TEST_DATABASE_URL)
    port = url.port or DEFAULT_POSTGRES_PORT
    hosts = {url.host} | {info[4][0] for info in socket.getaddrinfo(url.host, port, proto=socket.IPPROTO_TCP)}
    original_check = network_guard.check

    def check(address: object) -> bool:
        if isinstance(address, tuple) and len(address) >= 2 and address[0] in hosts and address[1] == port:
            return True
        return original_check(address)

    network_guard.check = check


@pytest.fixture
async def pg_url():
    engine = create_engine(TEST_DATABASE_URL)
    async with engine.begin() as connection:
        await connection.run_sync(_drop_everything)
    yield TEST_DATABASE_URL
    async with engine.begin() as connection:
        await connection.run_sync(_drop_everything)
    await engine.dispose()


async def _table_contents(connection: AsyncConnection, table: Table) -> list[tuple[Any, ...]]:
    statement = select(*table.columns).order_by(*(table.primary_key.columns or table.columns))
    return [tuple(row) for row in (await connection.execute(statement)).all()]


async def _row_counts(url: str) -> dict[str, int]:
    engine = create_engine(url)
    async with engine.connect() as connection:
        counts = {
            table.name: (await connection.execute(select(func.count()).select_from(table))).scalar_one()
            for table in TABLES
        }
    await engine.dispose()
    return counts


async def test_copies_rows_foreign_keys_and_sequences(
    tmp_path: Path, pg_url: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    source_url, generated = await _build_source(tmp_path / "source.db")

    reports = await tool.migrate(source_url, pg_url, batch_size=SMALL_BATCH_SIZE, ini_path=ALEMBIC_INI)

    assert [report.name for report in reports] == [table.name for table in TABLES]
    assert all(report.source_rows == report.target_rows == ROW_COUNT for report in reports)

    source_engine = create_engine(source_url)
    target_engine = create_engine(pg_url)
    checked_sequences = 0
    async with source_engine.connect() as source, target_engine.connect() as target:
        for table in TABLES:
            # 内容逐行一致，含插入时先置空、事后回填的自引用与成环外键列
            assert await _table_contents(target, table) == await _table_contents(source, table), table.name
            serial = _serial_primary_key(table)
            if serial is None:
                continue
            sequence = func.pg_get_serial_sequence(table.name, serial.name)
            next_id = (await target.execute(select(func.nextval(sequence)))).scalar_one()
            assert next_id == _primary_key_value(ROW_COUNT - 1) + 1, table.name
            checked_sequences += 1
    await source_engine.dispose()
    await target_engine.dispose()
    assert checked_sequences > 0

    deferred = tool._deferred_foreign_keys(TABLES)
    assert deferred, "metadata should contain self-referencing or cyclic foreign keys to exercise back-filling"
    # 日志只有表名与行数，不含任何行内容
    string_values = {
        value for rows in generated.values() for row in rows for value in row.values() if isinstance(value, str)
    }
    assert not [value for value in string_values if value in caplog.text]


async def test_refuses_non_empty_target_unless_replace(tmp_path: Path, pg_url: str) -> None:
    source_url, _ = await _build_source(tmp_path / "source.db")
    await tool.migrate(source_url, pg_url, ini_path=ALEMBIC_INI)

    with pytest.raises(tool.TargetNotEmptyError):
        await tool.migrate(source_url, pg_url, ini_path=ALEMBIC_INI)

    reports = await tool.migrate(source_url, pg_url, replace_target=True, ini_path=ALEMBIC_INI)
    assert all(report.target_rows == ROW_COUNT for report in reports)


def _overflow_target(tables: list[Table]) -> tuple[Table, Column[Any]]:
    """排序最靠后、带定长字符串列（且不是键）的表：前面的表都已复制，才看得出整体回滚。"""
    for table in reversed(tables):
        for column in table.columns:
            is_key = column.primary_key or column.foreign_keys
            if isinstance(column.type, String) and column.type.length and not is_key:
                return table, column
    raise AssertionError("no bounded string column to overflow")


async def test_failure_rolls_back_whole_copy(tmp_path: Path, pg_url: str) -> None:
    source_url, _ = await _build_source(tmp_path / "source.db")
    table, column = _overflow_target(TABLES)
    # SQLite 不检查字符串长度，PostgreSQL 会拒绝：模拟复制到一半失败
    engine = create_async_engine(source_url)
    async with engine.begin() as connection:
        await connection.execute(update(table).values({column.key: "x" * (column.type.length + 1)}))
    await engine.dispose()
    # 先迁移目标库：迁移脚本预置的行让目标非空，失败后它们也应原样留着（清空那一步同样回滚）
    await upgrade_to_head(pg_url, ALEMBIC_INI)
    before = await _row_counts(pg_url)

    with pytest.raises(tool.TableCopyError, match=table.name):
        await tool.migrate(source_url, pg_url, replace_target=True, ini_path=ALEMBIC_INI)

    assert await _row_counts(pg_url) == before


def test_cli_rejects_missing_source(tmp_path: Path) -> None:
    missing = f"sqlite+aiosqlite:///{tmp_path / 'missing.db'}"
    # 源库校验在连接目标之前，目标地址不会被连接
    assert tool.main(["--source", missing, "--target", TEST_DATABASE_URL]) == tool.EXIT_INVALID_ARGUMENT
    assert not (tmp_path / "missing.db").exists()
