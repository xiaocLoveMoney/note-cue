"""管理后台 SQLite 数据库的部署工具：读结构版本、做一致的备份。

由 ``deploy/hub/deploy.sh`` 在 hub 镜像的一次性容器里运行（uid 1000，``/app/data`` 挂载数据目录），只用标准库::

    hub_db.py revision            打印 hub_alembic_version 的值，没有表时打印空行
    hub_db.py backup <文件名>     备份到数据目录下的这个文件，并核对完整性

出错时原因写到标准错误，退出码 1；参数不对时退出码 2。
"""

import argparse
import os
import re
import sqlite3
import sys
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path

DATA_DIR = Path("/app/data")
DATABASE_NAME = "hub.db"
VERSION_TABLE = "hub_alembic_version"
"""与 ``note_cue_hub.model.orm.HUB_VERSION_TABLE`` 一致，由测试核对。"""
BACKUP_NAME_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,99}\.db")
BACKUP_MODE = 0o600
BUSY_TIMEOUT_SECONDS = 30
INTEGRITY_OK = "ok"
TABLE_EXISTS_SQL = "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?"
REVISION_SQL = "SELECT version_num FROM hub_alembic_version"
EXIT_OK = 0
EXIT_FAILED = 1


class HubDatabaseError(Exception):
    """数据库不是预期的状态，不能继续。"""


def _connect(path: Path) -> sqlite3.Connection:
    """打开已有的数据库；文件不存在时报错，而不是像默认那样新建一个空库。"""
    return sqlite3.connect(f"{path.resolve().as_uri()}?mode=rw", uri=True, timeout=BUSY_TIMEOUT_SECONDS)


def read_revision(database: Path) -> str:
    """读数据库的结构版本。

    Args:
        database: 数据库文件。

    Returns:
        ``hub_alembic_version`` 里的版本；没有这张表或表是空的时返回空串。

    Raises:
        HubDatabaseError: 表里不止一行。
        sqlite3.Error: 文件打不开或不是数据库。
    """
    with closing(_connect(database)) as connection:
        if connection.execute(TABLE_EXISTS_SQL, (VERSION_TABLE,)).fetchone() is None:
            return ""
        rows = connection.execute(REVISION_SQL).fetchall()
    if len(rows) > 1:
        raise HubDatabaseError(f"{VERSION_TABLE} 里有 {len(rows)} 行，应当只有一行")
    return str(rows[0][0]) if rows else ""


def back_up(database: Path, target: Path) -> None:
    """用 SQLite 的备份接口复制整个库（含 WAL 里还没合并的内容），再核对副本。

    Args:
        database: 数据库文件。
        target: 备份文件，必须还不存在。

    Raises:
        HubDatabaseError: 副本没有通过完整性检查。
        FileExistsError: ``target`` 已存在。
        sqlite3.Error: 读写数据库失败。
    """
    # O_EXCL：不覆盖已有的备份，也不跟随符号链接
    os.close(os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, BACKUP_MODE))
    try:
        with closing(_connect(database)) as source, closing(_connect(target)) as copy:
            source.backup(copy)
            result = copy.execute("PRAGMA integrity_check").fetchall()
        if result != [(INTEGRITY_OK,)]:
            raise HubDatabaseError("备份没有通过完整性检查")
    except BaseException:
        target.unlink(missing_ok=True)
        raise


def _parse(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="hub_db.py", description="管理后台 SQLite 数据库的部署工具")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("revision", help="打印结构版本")
    commands.add_parser("backup", help="备份到数据目录").add_argument("name", help="备份文件名，不含目录")
    options = parser.parse_args(argv)
    if options.command == "backup" and (
        not BACKUP_NAME_PATTERN.fullmatch(options.name) or options.name == DATABASE_NAME
    ):
        parser.error("备份文件名不合格")
    return options


def main(argv: Sequence[str] | None = None, data_dir: Path = DATA_DIR) -> int:
    """命令行入口。

    Args:
        argv: 参数；``None`` 时取 ``sys.argv``。
        data_dir: 数据目录，测试时换掉。

    Returns:
        退出码。
    """
    options = _parse(argv)
    database = data_dir / DATABASE_NAME
    try:
        if options.command == "backup":
            back_up(database, data_dir / options.name)
        else:
            sys.stdout.write(read_revision(database) + "\n")
    except (HubDatabaseError, OSError, sqlite3.Error) as error:
        sys.stderr.write(f"hub_db: {options.command} 失败：{error}\n")
        return EXIT_FAILED
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
