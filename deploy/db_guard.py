"""部署时的配置检查与数据库备份 / 恢复，由 ``deploy/deploy.sh`` 送进新版本的 note-cue 镜像里执行。

在应用容器里运行（工作目录 ``/app``，``data/`` 已挂载），所以能直接用 note-cue 自己的校验规则和迁移脚本，
宿主机不需要 Python::

    docker compose run --rm --no-deps -T app python -c "$(cat deploy/db_guard.py)" check

子命令：

- ``check``：校验配置、读数据库版本，不改数据库。stdout 每行一个 ``键=值``，供 ``deploy.sh`` 读取。加 ``--node`` 时按
  自带服务器节点检查：管理员在网页上用开通码创建，所以要求 ``SETUP_CODE_HASH``，不要求 ``OWNER_*`` 与
  ``DASHBOARD_PASSWORD``；但接手单用户版的库时，迁移会用它们建 owner 账号，所以照样要求。
- ``backup <名字>``：用 SQLite 备份接口做一致快照并核对完整性，再清理旧备份。
- ``restore <名字>``：用备份换掉当前 SQLite 库，被换下的库留作 ``data/backups/replaced.db``。
- ``receive <名字>`` / ``finalize <名字>`` / ``send <名字>``：PostgreSQL 的转储经 stdin / stdout 传递。先收成
  ``.partial``，``pg_dump`` 确认成功后才改成正式文件名，残缺的转储不会被当成备份。

``backup`` 与 ``finalize`` 可以加 ``--keep <名字>``（可重复）：清理旧备份时不删它，节点回滚要用。

任何输出都不含配置的取值：里面有口令与密钥。
"""

import argparse
import asyncio
import os
import re
import shutil
import sqlite3
import sys
from collections.abc import Callable, Collection, Sequence
from contextlib import closing
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory
from pydantic import ValidationError
from sqlalchemy import Connection, inspect, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from note_cue.config import Settings
from note_cue.consts.auth_consts import (
    EMAIL_PATTERN,
    MAX_EMAIL_LENGTH,
    OWNER_PLACEHOLDER_EMAIL,
    USERNAME_PATTERN,
)
from note_cue.consts.node_update_consts import SETUP_CODE_HASH_ENV_VAR
from note_cue.consts.web_consts import MIN_SECRET_LENGTH
from note_cue.dao.database import POSTGRESQL_BACKEND, SQLITE_BACKEND
from note_cue.dao.migration import ALEMBIC_INI_PATH
from note_cue.main import load_slot_specs
from note_cue.manager.slot_manifest import ManifestError

BACKUP_DIR = Path("data/backups")
KEEP_BACKUPS = 5
"""保留最近几份自动备份；只在需要迁移时才备份，所以是最近 5 次改动表结构的部署。"""
BACKUP_NAME_PATTERN = re.compile(r"auto-\d{8}T\d{6}Z-[0-9a-f]{7,40}\.(?:db|dump)")
BACKUP_GLOB = "auto-*"
REPLACED_NAME = "replaced.db"
PARTIAL_SUFFIX = ".partial"
SQLITE_SIDE_SUFFIXES = ("-wal", "-shm")
PG_DUMP_MAGIC = b"PGDMP"
PRIVATE_DIR_MODE = 0o700
PRIVATE_FILE_MODE = 0o600
COMPOSE_PG_HOST = "postgres"
DEFAULT_SQLITE_PATH = Path("data/note_cue.db")

HTTPS_PREFIX = "https://"
USER_TABLE = "app_user"
SETTING_TABLE = "app_setting"
VERSION_TABLE = "alembic_version"
LEGACY_HASH_PREFIX = "scrypt$"
OWNER_HASH_QUERY = text("SELECT password_hash FROM app_user WHERE role = 'owner'")
LEGACY_HASH_QUERY = text("SELECT value FROM app_setting WHERE key = 'dashboard_password_hash'")
VERSION_QUERY = text("SELECT version_num FROM alembic_version")

STATE_FRESH = "fresh"
STATE_CURRENT = "current"
STATE_UPGRADE = "upgrade"
STATE_SINGLE_USER = "single_user"

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_INVALID_CONFIG = 3


class GuardError(Exception):
    """检查或备份失败；``str(e)`` 可以直接给部署者看，不含密钥。"""


def owner_problems(settings: Settings) -> list[str]:
    """owner 账号的启动配置是否可用；全新的节点不检查这些，管理员在网页上创建。"""
    problems = []
    if not USERNAME_PATTERN.fullmatch(settings.owner_username.strip().lower()):
        problems.append("OWNER_USERNAME 须为 3-32 位小写字母、数字、下划线")
    email = settings.owner_email.strip().lower()
    if email == OWNER_PLACEHOLDER_EMAIL or len(email) > MAX_EMAIL_LENGTH or not EMAIL_PATTERN.fullmatch(email):
        problems.append("OWNER_EMAIL 不是可用的邮箱地址")
    return problems


def node_problems(settings: Settings) -> list[str]:
    """节点特有的要求：打开了节点模式，且有创建管理员用的开通码；开通码的格式由 ``Settings`` 校验。"""
    problems = []
    if not settings.node_mode:
        problems.append("NODE_MODE 不是 true")
    if not settings.setup_code_hash.get_secret_value():
        problems.append(f"{SETUP_CODE_HASH_ENV_VAR} 未设置，请运行 sudo note-cue-node setup-code 重新生成")
    return problems


def config_problems(settings: Settings, *, is_node: bool = False) -> list[str]:
    """列出不能带着上线的配置；取值是容器里实际生效的（compose 覆盖文件优先于 ``.env``）。"""
    problems = []
    if len(settings.session_secret.get_secret_value()) < MIN_SECRET_LENGTH:
        problems.append(f"SESSION_SECRET 至少 {MIN_SECRET_LENGTH} 位")
    optional_secrets = {
        "DASHBOARD_PASSWORD": settings.dashboard_password,
        "CALENDAR_TOKEN": settings.calendar_token,
    }
    for name, secret in optional_secrets.items():
        if 0 < len(secret.get_secret_value()) < MIN_SECRET_LENGTH:
            problems.append(f"{name} 要么留空，要么至少 {MIN_SECRET_LENGTH} 位")
    problems.extend(node_problems(settings) if is_node else owner_problems(settings))
    if not settings.public_base_url:
        problems.append("PUBLIC_BASE_URL 未设置")
    if not settings.client_ip_header or not settings.trusted_proxy_networks:
        problems.append("CLIENT_IP_HEADER / TRUSTED_PROXY_CIDRS 没有生效，所有人会共用一份频控")
    if any(network.prefixlen == 0 for network in settings.trusted_proxy_networks):
        problems.append("TRUSTED_PROXY_CIDRS 不能信任所有地址，否则客户端可以伪造来源")
    try:
        load_slot_specs(settings)
    except ManifestError as error:
        problems.append(f"槽位清单 SLOT_MANIFEST_PATH 不可用：{error}")
    return problems


def _owner_has_password(connection: Connection, tables: set[str]) -> bool:
    """库里是否已有 owner 能用的口令：多用户版看 owner 账号，单用户版看待搬迁的看板口令哈希。"""
    if USER_TABLE in tables:
        return bool(connection.execute(OWNER_HASH_QUERY).scalar())
    if SETTING_TABLE not in tables:
        return False
    return str(connection.execute(LEGACY_HASH_QUERY).scalar() or "").startswith(LEGACY_HASH_PREFIX)


def _inspect(connection: Connection) -> tuple[str, bool, bool]:
    """返回（当前迁移版本，是否已是多用户结构，owner 是否已有口令）；还没有表时版本为空串。

    Raises:
        GuardError: 有业务表但没有迁移版本，说明不是 note-cue 的库或上次建库没有完成。
    """
    tables = set(inspect(connection).get_table_names())
    revision = connection.execute(VERSION_QUERY).scalar() if VERSION_TABLE in tables else None
    if not revision and tables - {VERSION_TABLE}:
        raise GuardError("数据库里有表但没有迁移版本号，无法判断结构，请人工检查")
    return revision or "", USER_TABLE in tables, _owner_has_password(connection, tables)


async def read_database(url: URL) -> tuple[str, bool, bool]:
    """连接数据库读版本信息，见 :func:`_inspect`。SQLite 文件不存在时不创建。"""
    if url.get_backend_name() == SQLITE_BACKEND and not Path(url.database or "").exists():
        return "", False, False
    engine = create_async_engine(url, poolclass=NullPool, hide_parameters=True)
    try:
        async with engine.connect() as connection:
            return await connection.run_sync(_inspect)
    finally:
        await engine.dispose()


def decide_state(revision: str, *, is_multi_user: bool) -> str:
    """按当前迁移版本判断这次部署要不要迁移。

    Raises:
        GuardError: 数据库版本不在这份代码的迁移脚本里，即数据库比代码新。
    """
    if not revision:
        return STATE_FRESH
    scripts = ScriptDirectory.from_config(Config(str(ALEMBIC_INI_PATH)))
    if revision not in {script.revision for script in scripts.walk_revisions()}:
        raise GuardError(
            f"数据库版本 {revision} 比要部署的代码新，旧代码不能直接用新库；"
            "要回滚请按 docs/deploy.md「回滚」先恢复升级前的备份"
        )
    if revision == scripts.get_current_head():
        return STATE_CURRENT
    return STATE_UPGRADE if is_multi_user else STATE_SINGLE_USER


def check(*, is_node: bool = False) -> None:
    """校验配置与数据库版本，打印 ``deploy.sh`` 需要的事实。

    Args:
        is_node: 是否按自带服务器节点的要求检查。

    Raises:
        GuardError: 配置不合格或数据库不能由这份代码接手；一次列出全部配置问题。
    """
    try:
        settings = Settings()
    except ValidationError as error:
        # include_input=False：取值可能是口令
        details = [
            f"{'.'.join(map(str, item['loc'])).upper() or '配置'}：{item['msg']}"
            for item in error.errors(include_input=False, include_url=False, include_context=False)
        ]
        raise GuardError("配置不合法：\n  - " + "\n  - ".join(details)) from error
    problems = config_problems(settings, is_node=is_node)
    url = make_url(settings.database_url)
    revision, is_multi_user, has_password = asyncio.run(read_database(url))
    is_single_user = bool(revision) and not is_multi_user
    if is_node and is_single_user:
        problems.extend(owner_problems(settings))
    has_owner_config = not is_node or is_single_user
    if has_owner_config and not has_password and not settings.dashboard_password.get_secret_value():
        problems.append("DASHBOARD_PASSWORD 未设置，而库里没有 owner 的口令，上线后谁也登录不了")
    is_postgres = url.get_backend_name() == POSTGRESQL_BACKEND
    if is_postgres and not revision and DEFAULT_SQLITE_PATH.exists():
        problems.append(
            f"DATABASE_URL 指向空的 PostgreSQL，但 {DEFAULT_SQLITE_PATH} 还在；"
            "先按 docs/deploy.md 第 3 节搬数据，确定不要旧数据就把这个文件移走"
        )
    if problems:
        raise GuardError("配置不合格：\n  - " + "\n  - ".join(problems))
    if settings.public_base_url.startswith(HTTPS_PREFIX) and not settings.web_https_only:
        print("db_guard: 警告：PUBLIC_BASE_URL 是 https，但 WEB_HTTPS_ONLY 不是 true", file=sys.stderr)
    print(f"state={decide_state(revision, is_multi_user=is_multi_user)}")
    print(f"revision={revision}")
    print(f"backend={url.get_backend_name()}")
    print(f"is_external={str(is_postgres and url.host != COMPOSE_PG_HOST).lower()}")
    print(f"database={(url.database or '') if is_postgres else ''}")


def _sqlite_path() -> Path:
    """当前配置的 SQLite 文件。

    Raises:
        GuardError: 当前用的不是 SQLite 文件。
    """
    url = make_url(Settings().database_url)
    if url.get_backend_name() != SQLITE_BACKEND or not url.database:
        raise GuardError("当前不是 SQLite 方案")
    return Path(url.database)


def _backup_path(name: str) -> Path:
    """备份文件路径；名字只接受本工具的命名格式，不会指到目录外。

    Raises:
        GuardError: 名字不合格式。
    """
    if not BACKUP_NAME_PATTERN.fullmatch(name):
        raise GuardError("备份文件名不合格式")
    BACKUP_DIR.mkdir(mode=PRIVATE_DIR_MODE, parents=True, exist_ok=True)
    return BACKUP_DIR / name


def _partial(path: Path) -> Path:
    return path.with_name(path.name + PARTIAL_SUFFIX)


def _open_private(path: Path) -> int:
    """新建只有属主可读写的文件，返回描述符；已有同名文件时清空。"""
    return os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, PRIVATE_FILE_MODE)


def _check_integrity(path: Path) -> None:
    """Raises: GuardError: SQLite 文件损坏或读不了。"""
    try:
        with closing(sqlite3.connect(path)) as connection:
            result = connection.execute("PRAGMA integrity_check").fetchone()[0]
    except sqlite3.DatabaseError as error:
        raise GuardError(f"{path.name} 不是可用的 SQLite 数据库") from error
    if result != "ok":
        raise GuardError(f"{path.name} 没有通过完整性检查")


def rotate(directory: Path = BACKUP_DIR, keep: int = KEEP_BACKUPS, protected: Collection[str] = ()) -> list[str]:
    """只留最近 ``keep`` 份自动备份（文件名里是 UTC 时间，按名字排序即按时间），返回删掉的文件名。

    只碰本工具命名的文件，手工放进去的备份不删；``protected`` 里的不删；残缺的 ``.partial`` 一并清掉。
    """
    names = [path.name for path in directory.glob(BACKUP_GLOB)]
    complete = sorted((name for name in names if BACKUP_NAME_PATTERN.fullmatch(name)), reverse=True)
    partial = [name for name in names if BACKUP_NAME_PATTERN.fullmatch(name.removesuffix(PARTIAL_SUFFIX))]
    expired = [name for name in complete[keep:] if name not in protected]
    expired += [name for name in partial if name.endswith(PARTIAL_SUFFIX)]
    for name in expired:
        (directory / name).unlink()
    return expired


def backup_sqlite(name: str, protected: Collection[str] = ()) -> None:
    """备份当前 SQLite 库并清理旧备份，``protected`` 里的不清理。

    Raises:
        GuardError: 库文件不存在，或快照没有通过完整性检查。
    """
    source = _sqlite_path()
    if not source.exists():
        raise GuardError(f"{source} 不存在，没有可备份的数据库")
    target = _backup_path(name)
    partial = _partial(target)
    os.close(_open_private(partial))
    with closing(sqlite3.connect(source)) as origin, closing(sqlite3.connect(partial)) as copy:
        origin.backup(copy)
        # 备份沿用了源库的 WAL 模式；改回单文件，拷走时不会漏掉 -wal
        copy.execute("PRAGMA journal_mode=DELETE")
    _check_integrity(partial)
    os.replace(partial, target)
    rotate(protected=protected)


def restore_sqlite(name: str) -> None:
    """用备份换掉当前库；调用前必须先停应用。先备好新文件再替换，中途失败时当前库不变。

    Raises:
        GuardError: 备份不存在或已损坏。
    """
    target = _sqlite_path()
    source = _backup_path(name)
    if not source.exists():
        raise GuardError(f"备份 {name} 不存在")
    _check_integrity(source)
    incoming = target.with_name(target.name + PARTIAL_SUFFIX)
    shutil.copyfile(source, incoming)
    replaced = BACKUP_DIR / REPLACED_NAME
    for suffix in ("", *SQLITE_SIDE_SUFFIXES):
        # -wal / -shm 必须跟着旧库一起移走，否则会被套用到恢复出来的库上
        Path(f"{replaced}{suffix}").unlink(missing_ok=True)
        current = Path(f"{target}{suffix}")
        if current.exists():
            os.replace(current, f"{replaced}{suffix}")
            Path(f"{replaced}{suffix}").chmod(PRIVATE_FILE_MODE)
    os.replace(incoming, target)


def receive(name: str) -> None:
    """把 stdin 收进 ``<名字>.partial``。"""
    with os.fdopen(_open_private(_partial(_backup_path(name))), "wb") as output:
        shutil.copyfileobj(sys.stdin.buffer, output)


def finalize(name: str, protected: Collection[str] = ()) -> None:
    """``pg_dump`` 成功退出后，把收到的转储改成正式文件名并清理旧备份，``protected`` 里的不清理。

    Raises:
        GuardError: 内容不是 ``pg_dump`` 的自定义格式。
    """
    target = _backup_path(name)
    partial = _partial(target)
    with partial.open("rb") as dump:
        if dump.read(len(PG_DUMP_MAGIC)) != PG_DUMP_MAGIC:
            raise GuardError("收到的内容不是 pg_dump 的自定义格式")
    os.replace(partial, target)
    rotate(protected=protected)


def send(name: str) -> None:
    """把备份写到 stdout。"""
    with _backup_path(name).open("rb") as dump:
        shutil.copyfileobj(dump, sys.stdout.buffer)


ROTATING_COMMANDS: dict[str, Callable[[str, Collection[str]], None]] = {"backup": backup_sqlite, "finalize": finalize}
FILE_COMMANDS: dict[str, Callable[[str], None]] = {"restore": restore_sqlite, "receive": receive, "send": send}


def main(argv: Sequence[str] | None = None) -> int:
    """命令行入口，返回退出码：0 成功；1 备份、恢复或读库失败；3 配置或数据库版本不合格。"""
    parser = argparse.ArgumentParser(prog="db_guard", description="部署时的配置检查与数据库备份")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check").add_argument("--node", action="store_true", help="按自带服务器节点检查")
    for command in ROTATING_COMMANDS:
        rotating = commands.add_parser(command)
        rotating.add_argument("name")
        rotating.add_argument("--keep", action="append", default=[], metavar="名字", help="清理旧备份时不删它")
    for command in FILE_COMMANDS:
        commands.add_parser(command).add_argument("name")
    args = parser.parse_args(argv)
    try:
        if args.command == "check":
            check(is_node=args.node)
        elif args.command in ROTATING_COMMANDS:
            ROTATING_COMMANDS[args.command](args.name, args.keep)
        else:
            FILE_COMMANDS[args.command](args.name)
    except GuardError as error:
        print(f"db_guard: {error}", file=sys.stderr)
        return EXIT_INVALID_CONFIG if args.command == "check" else EXIT_FAILED
    except Exception as error:  # noqa: BLE001 -- 连接错误的原文可能带连接串，只给类型
        print(f"db_guard: {args.command} 失败：{type(error).__name__}", file=sys.stderr)
        return EXIT_FAILED
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
