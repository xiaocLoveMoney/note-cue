"""SQLite → PostgreSQL 一次性搬迁工具：小规模部署长大后，把 ``data/note_cue.db`` 整库搬进 PostgreSQL。

运行（先停掉 note-cue，备份 SQLite 文件）::

    python -m note_cue.tools.migrate_sqlite_to_pg \\
        --source sqlite+aiosqlite:///data/note_cue.db \\
        --target postgresql+asyncpg://<用户>:<口令>@<主机>:5432/<库名>

``--target`` 省略时读环境变量 ``TARGET_DATABASE_URL``，避免口令出现在命令行与 shell 历史里。

流程：

1. 校验两个地址（源必须是已存在的 SQLite 文件，目标必须是 ``postgresql+asyncpg``）。
2. 目标库里已有的业务表只要有一张非空就拒绝执行；加 ``--replace-target`` 才会清空后覆盖。
3. 用 Alembic 把目标库迁移到 head，并要求源库的迁移版本与之相同（源库版本旧时先用当前版本启动一次应用）。
4. 在**一个事务**里：清空目标业务表（迁移脚本可能预置了行）→ 按 ``Base.metadata.sorted_tables``
   的外键顺序逐表分批复制 → 回填自引用 / 成环的外键列 → 逐表比对行数 → 把自增序列对齐到各表最大 id。
   任何一步失败整个事务回滚，目标库保持复制前的样子。

不写死表名：表与列全部来自 ORM 元数据，表结构变化后无需改本工具。
日志只打表名与行数，不打任何行内容与数据库地址；出错时只报表名、异常类型与 SQLSTATE。
"""

import argparse
import asyncio
import logging
import os
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from alembic.migration import MigrationContext
from sqlalchemy import (
    Column,
    Connection,
    Integer,
    Table,
    and_,
    bindparam,
    delete,
    func,
    insert,
    inspect,
    select,
    update,
)
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection

from note_cue.dao.database import create_engine
from note_cue.dao.migration import ALEMBIC_INI_PATH, upgrade_to_head
from note_cue.model.orm import Base

logger = logging.getLogger(__name__)

SOURCE_BACKEND = "sqlite"
SOURCE_DRIVER = "aiosqlite"
TARGET_BACKEND = "postgresql"
TARGET_DRIVER = "asyncpg"
IN_MEMORY_DATABASE = ":memory:"
TARGET_URL_ENV = "TARGET_DATABASE_URL"
DEFAULT_BATCH_SIZE = 500
"""每批插入的行数：单表二三十列时参数个数远低于 PostgreSQL 单语句 32767 个的上限。"""
MIN_BATCH_SIZE = 1
MAX_BATCH_SIZE = 5000
EMPTY_SEQUENCE_START = 1
"""空表的序列：``setval(seq, 1, false)`` 让下一个 id 从 1 开始。"""
PK_PARAM_PREFIX = "pk_"
VALUE_PARAM_PREFIX = "value_"
"""回填外键时绑定参数的前缀：UPDATE 里的绑定参数不能与列同名。"""

EXIT_OK = 0
EXIT_INVALID_ARGUMENT = 2
EXIT_TARGET_NOT_EMPTY = 3
EXIT_REVISION_MISMATCH = 4
EXIT_COPY_FAILED = 5
EXIT_ROW_COUNT_MISMATCH = 6


class MigrationToolError(Exception):
    """搬迁失败的基类；``exit_code`` 是命令行的退出码。"""

    exit_code = EXIT_COPY_FAILED


class InvalidDatabaseUrlError(MigrationToolError):
    """源或目标地址不合要求。"""

    exit_code = EXIT_INVALID_ARGUMENT


class TargetNotEmptyError(MigrationToolError):
    """目标库已有数据，且没有加 ``--replace-target``。"""

    exit_code = EXIT_TARGET_NOT_EMPTY


class RevisionMismatchError(MigrationToolError):
    """源库与目标库的 Alembic 版本不同，按当前元数据复制会丢列或缺列。"""

    exit_code = EXIT_REVISION_MISMATCH


class TableCopyError(MigrationToolError):
    """某张表复制失败（整个事务已回滚）。只带表名、异常类型与 SQLSTATE，不带行内容。"""

    exit_code = EXIT_COPY_FAILED


class RowCountMismatchError(MigrationToolError):
    """复制后有表的行数与源库不一致（整个事务已回滚）。"""

    exit_code = EXIT_ROW_COUNT_MISMATCH


@dataclass(frozen=True, slots=True)
class TableReport:
    """一张表的搬迁结果。"""

    name: str
    source_rows: int
    target_rows: int


@dataclass(slots=True)
class _DeferredForeignKeys:
    """一张表里插入时先置空、全部表复制完再回填的外键列（自引用，或指向排序在后面的表）。"""

    table: Table
    columns: tuple[Column[Any], ...]
    pending: list[dict[str, Any]] = field(default_factory=list)


def _validate_source(source_url: str) -> URL:
    try:
        url = make_url(source_url)
    except ArgumentError as exc:
        raise InvalidDatabaseUrlError("source is not a valid database URL") from exc
    if url.get_backend_name() != SOURCE_BACKEND or url.get_driver_name() != SOURCE_DRIVER:
        raise InvalidDatabaseUrlError(f"source must be a {SOURCE_BACKEND}+{SOURCE_DRIVER} URL")
    if not url.database or url.database == IN_MEMORY_DATABASE:
        raise InvalidDatabaseUrlError("source must point to a SQLite file")
    # create_engine 会自动建目录、连接会自动建库：源文件不存在时必须在这里拦下，免得把空库当成源库
    if not Path(url.database).is_file():
        raise InvalidDatabaseUrlError("source SQLite file does not exist")
    return url


def _validate_target(target_url: str) -> URL:
    try:
        url = make_url(target_url)
    except ArgumentError as exc:
        raise InvalidDatabaseUrlError("target is not a valid database URL") from exc
    if url.get_backend_name() != TARGET_BACKEND or url.get_driver_name() != TARGET_DRIVER:
        raise InvalidDatabaseUrlError(f"target must be a {TARGET_BACKEND}+{TARGET_DRIVER} URL")
    return url


def _validate_batch_size(batch_size: int) -> None:
    if not MIN_BATCH_SIZE <= batch_size <= MAX_BATCH_SIZE:
        raise InvalidDatabaseUrlError(f"batch size must be between {MIN_BATCH_SIZE} and {MAX_BATCH_SIZE}")


def _business_tables() -> list[Table]:
    """按外键依赖排好序的业务表（被引用的在前）。``alembic_version`` 不在元数据里，不会被复制。"""
    return list(Base.metadata.sorted_tables)


def _existing_table_names(connection: Connection) -> set[str]:
    return set(inspect(connection).get_table_names())


def _current_revision(connection: Connection) -> str | None:
    return MigrationContext.configure(connection).get_current_revision()


async def _count_rows(connection: AsyncConnection, table: Table) -> int:
    return (await connection.execute(select(func.count()).select_from(table))).scalar_one()


async def _ensure_target_empty(target: AsyncConnection, tables: Sequence[Table]) -> list[str]:
    """返回目标库里已存在且非空的业务表名。迁移前检查，表可能还不存在或列不全，所以只数行。"""
    existing = await target.run_sync(_existing_table_names)
    non_empty: list[str] = []
    for table in tables:
        if table.name in existing and await _count_rows(target, table) > 0:
            non_empty.append(table.name)
    return non_empty


def _deferred_foreign_keys(tables: Sequence[Table]) -> dict[str, _DeferredForeignKeys]:
    """找出插入时引用的行可能还不存在的外键列：自引用，或被引用表在排序中不早于本表（``use_alter`` 成环）。

    只处理可空列且有主键的表：先插 NULL，全部表复制完后按主键回填。不可空的这类列无法拆开，
    只能按主键顺序原样插入，引用不到时会报错回滚。
    """
    position = {table.name: index for index, table in enumerate(tables)}
    deferred: dict[str, _DeferredForeignKeys] = {}
    for table in tables:
        if not table.primary_key.columns:
            continue
        columns: dict[str, Column[Any]] = {}
        for constraint in table.foreign_key_constraints:
            if position[constraint.referred_table.name] < position[table.name]:
                continue
            columns.update({column.key: column for column in constraint.columns if column.nullable})
        if columns:
            deferred[table.name] = _DeferredForeignKeys(table, tuple(columns.values()))
    return deferred


def _split_deferred(row: dict[str, Any], deferred: _DeferredForeignKeys | None) -> dict[str, Any]:
    """把行里要回填的外键列置空，非空的原值连同主键记到 ``deferred.pending``。"""
    if deferred is None:
        return row
    values = {column.key: row[column.key] for column in deferred.columns}
    if all(value is None for value in values.values()):
        return row
    pending = {f"{PK_PARAM_PREFIX}{column.key}": row[column.key] for column in deferred.table.primary_key.columns}
    pending.update({f"{VALUE_PARAM_PREFIX}{key}": value for key, value in values.items()})
    deferred.pending.append(pending)
    return {**row, **dict.fromkeys(values)}


async def _copy_table(
    source: AsyncConnection,
    target: AsyncConnection,
    table: Table,
    deferred: _DeferredForeignKeys | None,
    batch_size: int,
) -> int:
    columns = list(table.columns)
    statement = select(*columns)
    if table.primary_key.columns:
        statement = statement.order_by(*table.primary_key.columns)
    copied = 0
    result = await source.stream(statement)
    async for partition in result.partitions(batch_size):
        rows = [
            _split_deferred({column.key: value for column, value in zip(columns, row, strict=True)}, deferred)
            for row in partition
        ]
        await target.execute(insert(table), rows)
        copied += len(rows)
    return copied


async def _restore_deferred(target: AsyncConnection, deferred: _DeferredForeignKeys) -> None:
    if not deferred.pending:
        return
    table = deferred.table
    condition = and_(*(column == bindparam(f"{PK_PARAM_PREFIX}{column.key}") for column in table.primary_key.columns))
    values = {column.key: bindparam(f"{VALUE_PARAM_PREFIX}{column.key}") for column in deferred.columns}
    await target.execute(update(table).where(condition).values(values), deferred.pending)


def _serial_column(table: Table) -> Column[Any] | None:
    """单列整数主键才可能挂着序列；复合主键（关联表、按用户分区的表）没有。"""
    primary_columns = list(table.primary_key.columns)
    if len(primary_columns) != 1 or not isinstance(primary_columns[0].type, Integer):
        return None
    return primary_columns[0]


async def _align_sequence(target: AsyncConnection, table: Table) -> None:
    """把表的自增序列对齐到最大 id：下一个 id = 最大 id + 1；空表从 1 开始。没有序列的列跳过。"""
    column = _serial_column(table)
    if column is None:
        return
    qualified_name = target.dialect.identifier_preparer.format_table(table)
    sequence = (await target.execute(select(func.pg_get_serial_sequence(qualified_name, column.name)))).scalar_one()
    if sequence is None:
        return
    max_id = (await target.execute(select(func.max(column)))).scalar_one()
    if max_id is None:
        await target.execute(select(func.setval(sequence, EMPTY_SEQUENCE_START, False)))
        return
    await target.execute(select(func.setval(sequence, max_id, True)))


def _describe_failure(exc: SQLAlchemyError) -> str:
    """异常类型与 SQLSTATE；不取异常消息，消息里可能带键值。"""
    driver_error = getattr(exc, "orig", None)
    sqlstate = getattr(driver_error, "sqlstate", None) or getattr(driver_error, "pgcode", None)
    return f"{type(exc).__name__} sqlstate={sqlstate or 'n/a'}"


async def _copy_all(
    source: AsyncConnection, target: AsyncConnection, tables: Sequence[Table], batch_size: int
) -> list[TableReport]:
    """在调用方开启的目标事务里完成清空、复制、回填、核对与序列对齐。"""
    for table in reversed(tables):
        await target.execute(delete(table))
    deferred = _deferred_foreign_keys(tables)
    source_counts: dict[str, int] = {}
    for table in tables:
        current = table.name
        try:
            source_counts[current] = await _count_rows(source, table)
            copied = await _copy_table(source, target, table, deferred.get(current), batch_size)
        except SQLAlchemyError as exc:
            raise TableCopyError(f"copy failed at table {current}: {_describe_failure(exc)}") from exc
        logger.info("copied %s: %d rows", current, copied)
        if copied != source_counts[current]:
            raise RowCountMismatchError(f"table {current}: source has {source_counts[current]} rows, read {copied}")
    for item in deferred.values():
        try:
            await _restore_deferred(target, item)
        except SQLAlchemyError as exc:
            raise TableCopyError(
                f"restore foreign keys failed at table {item.table.name}: {_describe_failure(exc)}"
            ) from exc
    reports = [TableReport(table.name, source_counts[table.name], await _count_rows(target, table)) for table in tables]
    mismatched = [report for report in reports if report.source_rows != report.target_rows]
    for report in mismatched:
        logger.error("row count mismatch %s: source %d, target %d", report.name, report.source_rows, report.target_rows)
    if mismatched:
        raise RowCountMismatchError(f"{len(mismatched)} table(s) row count mismatch")
    # setval 不随事务回滚，所以放在核对之后
    for table in tables:
        await _align_sequence(target, table)
    return reports


async def migrate(
    source_url: str,
    target_url: str,
    *,
    replace_target: bool = False,
    batch_size: int = DEFAULT_BATCH_SIZE,
    ini_path: Path = ALEMBIC_INI_PATH,
) -> list[TableReport]:
    """把 SQLite 源库整库复制到 PostgreSQL 目标库。

    Args:
        source_url: ``sqlite+aiosqlite:///path/to.db``，文件必须已存在。
        target_url: ``postgresql+asyncpg://user:pass@host:port/db``，库必须已创建。
        replace_target: 目标库业务表非空时是否清空覆盖；默认拒绝。
        batch_size: 每批插入行数。
        ini_path: ``alembic.ini`` 路径。

    Returns:
        每张业务表的源 / 目标行数，按外键顺序。

    Raises:
        InvalidDatabaseUrlError: 地址或批大小不合要求。
        TargetNotEmptyError: 目标库已有数据且未允许覆盖。
        RevisionMismatchError: 源库迁移版本与目标库 head 不同。
        TableCopyError: 复制或回填失败，事务已回滚。
        RowCountMismatchError: 行数核对不一致，事务已回滚。
    """
    _validate_source(source_url)
    _validate_target(target_url)
    _validate_batch_size(batch_size)
    tables = _business_tables()
    source_engine = create_engine(source_url)
    target_engine = create_engine(target_url)
    try:
        async with target_engine.connect() as target:
            non_empty = await _ensure_target_empty(target, tables)
        if non_empty and not replace_target:
            raise TargetNotEmptyError(
                f"target has data in {len(non_empty)} table(s): {', '.join(non_empty)}; "
                "pass --replace-target to overwrite"
            )
        if non_empty:
            logger.warning("target is not empty, %d table(s) will be replaced", len(non_empty))
        logger.info("upgrading target schema to head")
        await upgrade_to_head(target_url, ini_path)
        async with source_engine.connect() as source:
            source_revision = await source.run_sync(_current_revision)
            async with target_engine.begin() as target:
                target_revision = await target.run_sync(_current_revision)
                if source_revision != target_revision:
                    raise RevisionMismatchError(
                        f"source revision {source_revision} != target revision "
                        f"{target_revision}; start the current app once on the source "
                        "database to upgrade it first"
                    )
                return await _copy_all(source, target, tables, batch_size)
    finally:
        await source_engine.dispose()
        await target_engine.dispose()


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Copy a note-cue SQLite database into PostgreSQL.")
    parser.add_argument("--source", required=True, help="sqlite+aiosqlite:///path/to/note_cue.db")
    parser.add_argument(
        "--target", default=None, help=f"postgresql+asyncpg://... (default: environment variable {TARGET_URL_ENV})"
    )
    parser.add_argument("--replace-target", action="store_true", help="clear existing data in the target first")
    parser.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE)
    parser.add_argument("--alembic-ini", type=Path, default=ALEMBIC_INI_PATH)
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """命令行入口，返回退出码：0 成功；2 参数错误；3 目标非空；4 迁移版本不一致；5 复制失败；6 行数不一致。"""
    args = _parse_args(argv)
    target_url = args.target or os.environ.get(TARGET_URL_ENV, "")
    if not target_url:
        logger.error("target database URL is required (--target or %s)", TARGET_URL_ENV)
        return EXIT_INVALID_ARGUMENT
    try:
        reports = asyncio.run(
            migrate(
                args.source,
                target_url,
                replace_target=args.replace_target,
                batch_size=args.batch_size,
                ini_path=args.alembic_ini,
            )
        )
    except MigrationToolError as exc:
        logger.error("migration aborted, no data copied: %s", exc)
        return exc.exit_code
    total = sum(report.target_rows for report in reports)
    logger.info("done: %d tables, %d rows, row counts match", len(reports), total)
    return EXIT_OK


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    sys.exit(main())
