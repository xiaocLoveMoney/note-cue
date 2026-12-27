"""部署用的配置检查与数据库备份 ``deploy/db_guard.py``：以子进程按部署时的方式（``python -c``）在临时目录里跑。

固定用临时 SQLite，不受 ``TEST_DATABASE_URL`` 影响；口令全部运行时生成。
"""

import json
import os
import secrets
import sqlite3
import subprocess
import sys
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

import pytest

from note_cue.dao.migration import _upgrade

ROOT = Path(__file__).parents[1]
SCRIPT = (ROOT / "deploy/db_guard.py").read_text(encoding="utf-8")
SINGLE_USER_REVISION = "e6b1c4d8f203"
TAG = "a" * 40
SECRET_BYTES = 24
SETUP_CODE_HASH_BYTES = 32
LEGACY_PASSWORD_STATEMENT = (
    "INSERT INTO app_setting (key, value, gmt_create, gmt_modified) "
    "VALUES ('dashboard_password_hash', 'scrypt$x', 0, 0)"
)
TIMEOUT_SECONDS = 60
EXIT_OK = 0
EXIT_FAILED = 1
EXIT_INVALID_CONFIG = 3
KEEP_BACKUPS = 5
PRIVATE_FILE_MODE = 0o600

Guard = Callable[..., subprocess.CompletedProcess[bytes]]


def _backup_name(day: int, extension: str = "db") -> str:
    return f"auto-202612{day:02d}T000000Z-{TAG}.{extension}"


@pytest.fixture
def app_dir(tmp_path: Path) -> Path:
    """与容器里的 ``/app`` 结构相同的目录。"""
    (tmp_path / "data").mkdir()
    (tmp_path / "alembic.ini").write_bytes((ROOT / "alembic.ini").read_bytes())
    (tmp_path / "migrations").symlink_to(ROOT / "migrations")
    return tmp_path


@pytest.fixture
def environment() -> dict[str, str]:
    """一份合格的部署配置。"""
    return {
        "PATH": os.environ["PATH"],
        "SESSION_SECRET": secrets.token_hex(SECRET_BYTES),
        "DASHBOARD_PASSWORD": secrets.token_hex(SECRET_BYTES),
        "OWNER_USERNAME": "alice",
        "OWNER_EMAIL": "alice@example.com",
        "PUBLIC_BASE_URL": "https://note.example.com",
        "WEB_HTTPS_ONLY": "true",
        "CLIENT_IP_HEADER": "EO-Connecting-IP",
        "TRUSTED_PROXY_CIDRS": "172.29.254.1/32",
    }


@pytest.fixture
def guard(app_dir: Path, environment: dict[str, str]) -> Guard:
    def _run(*arguments: str, stdin: bytes = b"") -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(  # noqa: S603 -- 列表参数，固定跑仓库里的脚本
            [sys.executable, "-c", SCRIPT, *arguments],
            cwd=app_dir,
            env=environment,
            input=stdin,
            capture_output=True,
            timeout=TIMEOUT_SECONDS,
            check=False,
        )

    return _run


def _migrate_to(app_dir: Path, revision: str) -> None:
    from alembic import command
    from alembic.config import Config

    config = Config(str(app_dir / "alembic.ini"))
    config.attributes["database_url"] = f"sqlite+aiosqlite:///{app_dir}/data/note_cue.db"
    config.attributes["configure_logger"] = False
    command.upgrade(config, revision)


def _report(completed: subprocess.CompletedProcess[bytes]) -> dict[str, str]:
    assert completed.returncode == EXIT_OK, completed.stderr.decode()
    return dict(line.split("=", 1) for line in completed.stdout.decode().splitlines())


def _execute(path: Path, *statements: str) -> None:
    with closing(sqlite3.connect(path)) as connection, connection:
        for statement in statements:
            connection.execute(statement)


def _values(path: Path) -> list[int]:
    with closing(sqlite3.connect(path)) as connection:
        return [row[0] for row in connection.execute("SELECT value FROM sample ORDER BY value")]


# ---------- check ----------


def test_fresh_database_is_not_created(app_dir: Path, guard: Guard) -> None:
    report = _report(guard("check"))
    assert report == {"state": "fresh", "revision": "", "backend": "sqlite", "is_external": "false", "database": ""}
    assert not (app_dir / "data/note_cue.db").exists()


def test_single_user_and_current_databases(app_dir: Path, guard: Guard) -> None:
    _migrate_to(app_dir, SINGLE_USER_REVISION)
    report = _report(guard("check"))
    assert (report["state"], report["revision"]) == ("single_user", SINGLE_USER_REVISION)
    _upgrade(f"sqlite+aiosqlite:///{app_dir}/data/note_cue.db", app_dir / "alembic.ini")
    assert _report(guard("check"))["state"] == "current"


def test_database_newer_than_code_is_refused(app_dir: Path, guard: Guard) -> None:
    _migrate_to(app_dir, SINGLE_USER_REVISION)
    _execute(app_dir / "data/note_cue.db", "UPDATE alembic_version SET version_num = 'ffffffffffff'")
    completed = guard("check")
    assert completed.returncode == EXIT_INVALID_CONFIG
    assert "ffffffffffff" in completed.stderr.decode()


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("SESSION_SECRET", "short"),
        ("DASHBOARD_PASSWORD", "short"),
        ("DASHBOARD_PASSWORD", ""),
        ("OWNER_USERNAME", "A b"),
        ("OWNER_EMAIL", "owner@localhost.invalid"),
        ("PUBLIC_BASE_URL", ""),
        ("PUBLIC_BASE_URL", "note.example.com"),
        ("CLIENT_IP_HEADER", ""),
        ("TRUSTED_PROXY_CIDRS", "0.0.0.0/0"),
        ("SLOT_MANIFEST_PATH", "data/llbot-slots/missing.json"),
    ],
)
def test_bad_configuration_is_named_without_secrets(
    guard: Guard, environment: dict[str, str], name: str, value: str
) -> None:
    environment[name] = value
    completed = guard("check")
    message = completed.stderr.decode()
    assert completed.returncode == EXIT_INVALID_CONFIG
    assert name in message
    assert environment["SESSION_SECRET"] not in message or value == "short"


def test_initial_password_is_optional_once_owner_has_one(
    app_dir: Path, guard: Guard, environment: dict[str, str]
) -> None:
    environment["DASHBOARD_PASSWORD"] = ""
    _migrate_to(app_dir, SINGLE_USER_REVISION)
    assert guard("check").returncode == EXIT_INVALID_CONFIG
    _execute(app_dir / "data/note_cue.db", LEGACY_PASSWORD_STATEMENT)
    assert _report(guard("check"))["state"] == "single_user"


@pytest.fixture
def node_environment(environment: dict[str, str]) -> dict[str, str]:
    """合格的节点配置，``OWNER_*`` 与 ``DASHBOARD_PASSWORD`` 齐全。"""
    environment |= {"NODE_MODE": "true", "SETUP_CODE_HASH": secrets.token_hex(SETUP_CODE_HASH_BYTES)}
    return environment


@pytest.mark.parametrize("name", ["OWNER_USERNAME", "OWNER_EMAIL", "DASHBOARD_PASSWORD"])
def test_node_taking_over_single_user_database_needs_owner(
    app_dir: Path, guard: Guard, node_environment: dict[str, str], name: str
) -> None:
    """节点接手单用户库时迁移会建 owner 账号：缺一项就会得到占位账号，或谁也登录不了。"""
    _migrate_to(app_dir, SINGLE_USER_REVISION)
    assert _report(guard("check", "--node"))["state"] == "single_user"
    del node_environment[name]
    completed = guard("check", "--node")
    assert completed.returncode == EXIT_INVALID_CONFIG
    assert name in completed.stderr.decode()


def test_node_accepts_password_already_in_single_user_database(
    app_dir: Path, guard: Guard, node_environment: dict[str, str]
) -> None:
    del node_environment["DASHBOARD_PASSWORD"]
    _migrate_to(app_dir, SINGLE_USER_REVISION)
    _execute(app_dir / "data/note_cue.db", LEGACY_PASSWORD_STATEMENT)
    assert _report(guard("check", "--node"))["state"] == "single_user"


def test_node_with_multi_user_database_does_not_need_owner(
    app_dir: Path, guard: Guard, node_environment: dict[str, str]
) -> None:
    _upgrade(f"sqlite+aiosqlite:///{app_dir}/data/note_cue.db", app_dir / "alembic.ini")
    for name in ("OWNER_USERNAME", "OWNER_EMAIL", "DASHBOARD_PASSWORD"):
        del node_environment[name]
    assert _report(guard("check", "--node"))["state"] == "current"


# ---------- 备份、恢复、轮转 ----------


@pytest.fixture
def database(app_dir: Path) -> Path:
    """WAL 模式、有一行数据的库。"""
    path = app_dir / "data/note_cue.db"
    _execute(path, "PRAGMA journal_mode=WAL", "CREATE TABLE sample (value INTEGER)", "INSERT INTO sample VALUES (1)")
    return path


def test_backup_and_restore_round_trip(database: Path, guard: Guard) -> None:
    name = _backup_name(1)
    assert guard("backup", name).returncode == EXIT_OK
    backup = database.parent / "backups" / name
    assert backup.stat().st_mode & 0o777 == PRIVATE_FILE_MODE
    _execute(database, "INSERT INTO sample VALUES (2)")
    assert guard("restore", name).returncode == EXIT_OK
    assert _values(database) == [1]
    assert _values(database.parent / "backups/replaced.db") == [1, 2]
    assert _values(backup) == [1]


def test_corrupt_backup_does_not_replace_database(database: Path, guard: Guard) -> None:
    name = _backup_name(1)
    (database.parent / "backups").mkdir()
    (database.parent / "backups" / name).write_bytes(b"not a database" * 100)
    assert guard("restore", name).returncode == EXIT_FAILED
    assert _values(database) == [1]


def test_only_recent_automatic_backups_are_kept(database: Path, guard: Guard) -> None:
    directory = database.parent / "backups"
    directory.mkdir()
    for day in range(1, 8):
        (directory / _backup_name(day)).touch()
    (directory / f"{_backup_name(9)}.partial").touch()
    (directory / "manual.db").touch()
    assert guard("backup", _backup_name(10)).returncode == EXIT_OK
    kept = {path.name for path in directory.iterdir()}
    assert kept == {"manual.db", *(_backup_name(day) for day in (4, 5, 6, 7, 10))}
    assert len(kept) == KEEP_BACKUPS + 1


@pytest.mark.parametrize("name", ["../note_cue.db", "manual.db", f"auto-20261201T000000Z-{TAG}.db/x"])
def test_backup_names_cannot_escape(database: Path, guard: Guard, name: str) -> None:
    assert guard("backup", name).returncode == EXIT_FAILED
    assert _values(database) == [1]


def test_postgres_dump_is_only_accepted_after_finalize(app_dir: Path, guard: Guard) -> None:
    name = _backup_name(1, "dump")
    content = b"PGDMP" + json.dumps({"sample": True}).encode()
    assert guard("receive", name, stdin=content).returncode == EXIT_OK
    assert not (app_dir / "data/backups" / name).exists()
    assert guard("finalize", name).returncode == EXIT_OK
    assert guard("send", name).stdout == content


def test_empty_postgres_dump_is_rejected(app_dir: Path, guard: Guard) -> None:
    name = _backup_name(1, "dump")
    assert guard("receive", name).returncode == EXIT_OK
    assert guard("finalize", name).returncode == EXIT_FAILED
    assert not (app_dir / "data/backups" / name).exists()
