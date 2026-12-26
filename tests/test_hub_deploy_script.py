"""管理后台的部署脚本 ``deploy/hub/deploy.sh``、``compose.sh`` 与 ``hub_db.py``。

在临时目录里跑真实脚本；``docker`` 换成记录参数的假命令，它会真的执行 ``hub_db.py`` 并模拟启动时的数据库迁移。
不访问网络与 Docker。
"""

import importlib.util
import os
import re
import secrets
import shutil
import sqlite3
import stat
import subprocess
import sys
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType

import pytest

from note_cue_hub.model.orm import HUB_VERSION_TABLE

ROOT = Path(__file__).resolve().parents[1]
HUB_DEPLOY = ROOT / "deploy" / "hub"
SHELL_SCRIPTS = ("compose.sh", "deploy-entry.sh", "deploy.sh", "runner-job-guard.sh", "setup-server.sh")
NEW = "a" * 40
OLD = "b" * 40
OLD_REVISION = "rev_old"
NEW_REVISION = "rev_new"
SECRET_BYTES = 32
TIMEOUT_SECONDS = 60
EXIT_USAGE = 2
SECRET_MODE = 0o600
UNBRACED_VARIABLE = re.compile(r"\$[A-Za-z0-9_]+[^\x00-\x7f]")
BARE_RETURN = re.compile(r"(^|[;{]|then|do)\s*return\s*(;|\}|$)")
GLOBAL_CLEANUP = re.compile(r"\b(prune|down)\b")
SQLITE_URL = "sqlite+aiosqlite:///data/hub.db"

FAKE_DOCKER = r"""#!{python}
import importlib.util, os, re, sqlite3, sys
from pathlib import Path

root = Path(os.environ["FAKE_ROOT"])
arguments = sys.argv[1:]
tag = os.environ.get("HUB_TAG", "")
shown = ["<script>" if "\n" in argument else argument for argument in arguments]
line = f"[{tag[:1]}] docker " + " ".join(shown)
with (root / "docker.log").open("a", encoding="utf-8") as log:
    log.write(line + "\n")
if arguments[0] == "build":
    print("COMMAND OUTPUT")
failure = os.environ.get("FAKE_FAIL", "")
if failure and re.search(failure, line):
    sys.exit("docker: FAKE ERROR")

hub_database = root / "note-cue-hub/data/hub/app/hub.db"
postgres = root / "postgres-revision"


def set_revision(revision):
    if os.environ["FAKE_DATABASE"] == "postgresql":
        postgres.write_text(revision, encoding="utf-8")
        return
    connection = sqlite3.connect(hub_database)
    connection.execute("CREATE TABLE IF NOT EXISTS hub_alembic_version (version_num VARCHAR(32) NOT NULL)")
    connection.execute("CREATE TABLE IF NOT EXISTS written_by (tag TEXT)")
    connection.execute("DELETE FROM hub_alembic_version")
    connection.execute("INSERT INTO hub_alembic_version VALUES (?)", (revision,))
    connection.execute("INSERT INTO written_by VALUES (?)", (tag,))
    connection.commit()
    connection.close()


if arguments[0] == "ps":
    print(os.environ.get("FAKE_CADDY", ""), end="")
elif arguments[0] == "run":
    script = next(value.split(":")[0] for value in arguments if value.endswith("/hub_db.py:ro"))
    spec = importlib.util.spec_from_file_location("hub_db", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    sys.exit(module.main(arguments[arguments.index("/hub_db.py") + 1 :], hub_database.parent))
elif "up" in arguments and "--no-recreate" not in arguments:
    migration = os.environ.get("FAKE_MIGRATION", "")
    if migration and tag == "{new}":
        set_revision(migration)
    if re.fullmatch(os.environ.get("FAKE_BROKEN_START", "-"), tag):
        sys.exit("container unhealthy")
elif "exec" in arguments and "hub" in arguments:
    sys.exit(1 if re.fullmatch(os.environ.get("FAKE_UNHEALTHY", "-"), tag) else 0)
elif "exec" in arguments:
    text = " ".join(arguments)
    if "to_regclass" in text:
        print("hub_alembic_version" if postgres.exists() else "")
    elif "SELECT version_num" in text:
        print(postgres.read_text(encoding="utf-8"))
    elif "DROP SCHEMA" in text:
        postgres.write_text(sys.stdin.read().removeprefix("DUMP:"), encoding="utf-8")
    elif "pg_restore --list" in text:
        sys.exit(0 if sys.stdin.read().startswith("DUMP:") else "not an archive")
    elif "pg_dump" in text:
        print(os.environ.get("FAKE_DUMP", "DUMP:" + (postgres.read_text() if postgres.exists() else "")), end="")
elif "logs" in arguments:
    print("APPLICATION LOG")
""".replace("{python}", sys.executable).replace("{new}", NEW)
FAKE_ID = "#!/bin/sh\necho 0\n"
FAKE_CHOWN = '#!/bin/sh\necho "chown $*" >>"$FAKE_ROOT/chown.log"\n'


@dataclass
class HubServer:
    """临时目录里的「服务器」。"""

    base: Path
    variables: dict[str, str]
    gateway_variables: dict[str, str]
    fakes: dict[str, str] = field(default_factory=lambda: {"FAKE_DATABASE": "sqlite"})

    @property
    def root(self) -> Path:
        return self.base / "note-cue-hub"

    @property
    def state(self) -> Path:
        return self.base / "state"

    @property
    def database(self) -> Path:
        return self.root / "data/hub/app/hub.db"

    @property
    def log(self) -> list[str]:
        path = self.base / "docker.log"
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

    @property
    def backups(self) -> list[Path]:
        return sorted((self.root / "backups").iterdir())

    @property
    def steps(self) -> list[str]:
        """3 号描述符收到的内容。"""
        return (self.base / "steps").read_text(encoding="utf-8").splitlines()

    def write_env(self) -> None:
        for name, values in ((".env.hub", self.variables), (".env.gateway", self.gateway_variables)):
            path = self.root / name
            path.write_text("".join(f"{key}={value}\n" for key, value in values.items()), encoding="utf-8")
            path.chmod(SECRET_MODE)

    def add_release(self, commit: str) -> Path:
        release = self.root / "releases" / commit
        (release / "deploy").mkdir(parents=True)
        shutil.copytree(HUB_DEPLOY, release / "deploy/hub", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copy(ROOT / "deploy/lib.sh", release / "deploy/lib.sh")
        return release

    def set_deployed(self, commit: str = OLD) -> None:
        """旧版本已上线：部署目录里是它的文件，状态目录记着它。"""
        self.state.mkdir(exist_ok=True)
        (self.state / "deployed-commit").write_text(f"{commit}\n", encoding="utf-8")
        (self.state / "deployed.env").write_text(f"HUB_TAG={commit}\n", encoding="utf-8")
        shutil.copytree(self.root / f"releases/{commit}/deploy/hub", self.root / "deploy/hub", dirs_exist_ok=True)
        (self.root / "current").symlink_to(f"releases/{commit}")

    def write_database(self, revision: str = OLD_REVISION) -> None:
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute(f"CREATE TABLE {HUB_VERSION_TABLE} (version_num VARCHAR(32) NOT NULL)")
            connection.execute(f"INSERT INTO {HUB_VERSION_TABLE} VALUES (?)", (revision,))  # noqa: S608 -- 常量表名
            connection.commit()

    def revision(self) -> str:
        with closing(sqlite3.connect(self.database)) as connection:
            return connection.execute(f"SELECT version_num FROM {HUB_VERSION_TABLE}").fetchone()[0]  # noqa: S608

    def tables(self) -> set[str]:
        with closing(sqlite3.connect(self.database)) as connection:
            return {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}

    def use_postgres(self, revision: str | None = OLD_REVISION, host: str = "postgres") -> None:
        value = secrets.token_hex(SECRET_BYTES)
        self.variables["POSTGRES_PASSWORD"] = value
        self.variables["HUB_DATABASE_URL"] = f"postgresql+asyncpg://note_cue_hub:{value}@{host}:5432/note_cue_hub"
        self.fakes["FAKE_DATABASE"] = "postgresql"
        if revision is not None:
            (self.base / "postgres-revision").write_text(revision, encoding="utf-8")

    @property
    def postgres_revision(self) -> str:
        return (self.base / "postgres-revision").read_text(encoding="utf-8")

    def run(self, script: Path, *arguments: str, **extra: str) -> subprocess.CompletedProcess[str]:
        """像部署入口那样运行：3 号描述符另外接走。"""
        environment = {
            "PATH": f"{self.base}/bin:/usr/bin:/bin",
            "HOME": str(self.base),
            "HUB_DEPLOY_DIR": str(self.root),
            "HUB_STATE_DIR": str(self.state),
            "HEALTH_TIMEOUT_SECONDS": "0",
            "HEALTH_POLL_SECONDS": "0",
            "FAKE_ROOT": str(self.base),
            **self.fakes,
            **extra,
        }
        return subprocess.run(  # noqa: S603 -- 固定跑仓库里的脚本
            ["/bin/bash", "-c", 'exec 3>"$1"; shift; exec /bin/bash "$@"', "bash", str(self.base / "steps")]
            + [str(script), *arguments],
            env=environment,
            capture_output=True,
            text=True,
            timeout=TIMEOUT_SECONDS,
            check=False,
        )

    def deploy(self, *arguments: str, **extra: str) -> subprocess.CompletedProcess[str]:
        self.write_env()
        script = self.root / f"releases/{NEW}/deploy/hub/deploy.sh"
        return self.run(script, *(arguments or (NEW,)), **extra)

    def index(self, needle: str) -> int:
        matches = [number for number, line in enumerate(self.log) if needle in line]
        assert matches, f"没有执行 {needle!r}：\n" + "\n".join(self.log)
        return matches[0]

    def state_text(self, name: str) -> str:
        return (self.state / name).read_text(encoding="utf-8")


@pytest.fixture
def server(tmp_path: Path) -> HubServer:
    """旧版本在运行、新版本源码已导出、配置齐全、用 SQLite。"""
    variables = {
        "SESSION_SECRET": secrets.token_hex(SECRET_BYTES),
        "DASHBOARD_PASSWORD": secrets.token_hex(SECRET_BYTES),
        "PUBLIC_BASE_URL": "https://notice.example.test",
        "OWNER_USERNAME": "alice",
        "OWNER_EMAIL": "alice@example.com",
        "HUB_DATABASE_URL": SQLITE_URL,
    }
    gateway = {"GATEWAY_DOMAIN": "notice.example.test", "GATEWAY_ORIGIN_SECRET": secrets.token_hex(SECRET_BYTES)}
    result = HubServer(tmp_path, variables, gateway)
    result.database.parent.mkdir(parents=True)
    (result.root / "backups").mkdir()
    result.state.mkdir()
    binaries = tmp_path / "bin"
    binaries.mkdir()
    for name, content in {"docker": FAKE_DOCKER, "id": FAKE_ID, "chown": FAKE_CHOWN}.items():
        (binaries / name).write_text(content, encoding="utf-8")
        (binaries / name).chmod(0o755)
    result.add_release(OLD)
    result.add_release(NEW)
    result.set_deployed()
    result.write_database()
    return result


@pytest.fixture
def first_server(server: HubServer) -> HubServer:
    """还没有部署过。"""
    shutil.rmtree(server.root / "deploy")
    shutil.rmtree(server.root / "releases" / OLD)
    (server.root / "current").unlink()
    for path in server.state.iterdir():
        path.unlink()
    server.database.unlink()
    return server


def _assert_on_old_version(server: HubServer) -> None:
    assert server.state_text("deployed-commit").strip() == OLD
    assert server.state_text("deployed.env") == f"HUB_TAG={OLD}\n"
    assert os.readlink(server.root / "current") == f"releases/{OLD}"
    starts = [line for line in server.log if " up " in line and "--no-recreate" not in line]
    assert starts[-1].startswith("[b]")
    assert server.steps[-1].endswith(f"已恢复旧版本 {OLD}")


# ---------- 静态检查 ----------


def test_shell_scripts_pass_shellcheck() -> None:
    shellcheck = shutil.which("shellcheck")
    if shellcheck is None:
        pytest.skip("没有安装 shellcheck")
    completed = subprocess.run(  # noqa: S603 -- 固定检查仓库里的脚本
        [shellcheck, "-x", *(f"deploy/hub/{name}" for name in SHELL_SCRIPTS)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=TIMEOUT_SECONDS,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout


@pytest.mark.parametrize("name", SHELL_SCRIPTS)
def test_shell_conventions(name: str) -> None:
    """变量后面紧跟中文要加花括号；``return`` 要带状态值（在 EXIT 陷阱里不带值会返回进入陷阱前的状态）。"""
    text = (HUB_DEPLOY / name).read_text(encoding="utf-8")
    assert "set -euo pipefail" in text
    assert UNBRACED_VARIABLE.findall(text) == []
    assert [line for line in text.splitlines() if BARE_RETURN.search(line)] == []
    assert (HUB_DEPLOY / name).stat().st_mode & stat.S_IXUSR


@pytest.mark.parametrize("name", SHELL_SCRIPTS)
def test_no_global_cleanup_commands(name: str) -> None:
    code = [line for line in (HUB_DEPLOY / name).read_text(encoding="utf-8").splitlines() if line.lstrip()[:1] != "#"]
    assert [line for line in code if GLOBAL_CLEANUP.search(line)] == []


# ---------- 检查 ----------


def test_dry_run_only_prints_the_plan(server: HubServer) -> None:
    completed = server.deploy("--dry-run", NEW)
    assert completed.returncode == 0, completed.stderr
    assert server.log == []
    plan = dict(line.split("=", 1) for line in completed.stdout.splitlines())
    release = f"{server.root}/releases/{NEW}/deploy/hub"
    assert (plan["commit"], plan["previous"], plan["database"]) == (NEW, OLD, "sqlite")
    assert plan["compose"] == (
        f"docker compose --env-file {server.root}/.env.hub --env-file {server.root}/.env.gateway "
        f"--env-file {server.state}/deployed.env --project-directory {server.root}/deploy/hub "
        f"-f {release}/compose.hub.yaml -f {release}/compose.gateway.yaml"
    )
    assert server.variables["SESSION_SECRET"] not in completed.stdout + completed.stderr


def test_postgres_profile_follows_the_database_url(server: HubServer) -> None:
    server.use_postgres()
    assert server.deploy("--dry-run", NEW).stdout.rstrip().endswith("--profile pg")


def test_first_deployment_has_no_version_file(first_server: HubServer) -> None:
    assert "deployed.env" not in first_server.deploy("--dry-run", NEW).stdout


@pytest.mark.parametrize("arguments", [("latest",), ("a" * 39,), ("--force", NEW), (NEW, OLD), ("--dry-run",)])
def test_bad_arguments(server: HubServer, arguments: tuple[str, ...]) -> None:
    assert server.deploy(*arguments).returncode == EXIT_USAGE
    assert server.log == []


def test_missing_settings_are_listed_together(first_server: HubServer) -> None:
    del first_server.variables["SESSION_SECRET"]
    del first_server.variables["DASHBOARD_PASSWORD"]
    first_server.gateway_variables["GATEWAY_ORIGIN_SECRET"] = ""
    assert first_server.deploy().returncode == 1
    for name in ("SESSION_SECRET", "DASHBOARD_PASSWORD", "GATEWAY_ORIGIN_SECRET"):
        assert name in first_server.steps[-1]
    assert first_server.log == []


def test_initial_password_may_be_removed_later(server: HubServer) -> None:
    del server.variables["DASHBOARD_PASSWORD"]
    assert server.deploy("--dry-run", NEW).returncode == 0


@pytest.mark.parametrize("name", [".env.hub", ".env.gateway"])
def test_env_files_must_be_private(server: HubServer, name: str) -> None:
    server.write_env()
    (server.root / name).chmod(0o644)
    script = server.root / f"releases/{NEW}/deploy/hub/deploy.sh"
    assert server.run(script, NEW).returncode == 1
    assert f"{name} 的权限必须是 0600" in server.steps[-1]
    (server.root / name).unlink()
    assert server.run(script, NEW).returncode == 1
    assert server.log == []


@pytest.mark.parametrize("url", ["sqlite+aiosqlite:////tmp/other.db", "mysql://db/hub"])
def test_databases_it_cannot_back_up_are_refused(server: HubServer, url: str) -> None:
    server.variables["HUB_DATABASE_URL"] = url
    assert server.deploy().returncode == 1
    assert "不会备份" in server.steps[-1]
    assert server.log == []


def test_external_postgres_is_refused(server: HubServer) -> None:
    server.use_postgres(host="db.example.com")
    completed = server.deploy()
    assert completed.returncode == 1
    assert "不会备份" in server.steps[-1]
    assert server.variables["POSTGRES_PASSWORD"] not in completed.stdout + completed.stderr


def test_must_be_root(server: HubServer) -> None:
    (server.base / "bin/id").write_text("#!/bin/sh\necho 1000\n", encoding="utf-8")
    assert server.deploy().returncode == 1
    assert server.log == []


@pytest.mark.parametrize("extra", [{"FAKE_CADDY": "container-id"}, {"FAKE_FAIL": "docker ps"}])
def test_bundled_caddy_must_be_off(server: HubServer, extra: dict[str, str]) -> None:
    assert server.deploy(**extra).returncode == 1
    assert len(server.log) == 1


# ---------- 正常部署 ----------


def test_order_of_a_deployment(server: HubServer) -> None:
    completed = server.deploy(FAKE_MIGRATION=NEW_REVISION)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    order = [
        server.index(f"docker build -f {server.root}/releases/{NEW}/deploy/hub/Dockerfile -t note-cue-hub:{NEW}"),
        server.index("pull --policy missing gateway"),
        server.index("stop hub"),
        server.index("/hub_db.py revision"),
        server.index("/hub_db.py backup"),
        server.index("up -d --no-build --wait --wait-timeout"),
        server.index("exec -T hub python"),
    ]
    assert order == sorted(order)
    assert all(line.startswith("[a]") for line in server.log)
    assert server.revision() == NEW_REVISION
    assert server.state_text("deployed-commit") == f"{NEW}\n"
    assert server.state_text("deployed.env") == f"HUB_TAG={NEW}\n"
    assert os.readlink(server.root / "current") == f"releases/{NEW}"
    assert server.steps[-1] == f"{NEW} 已上线"


def test_caller_only_sees_the_steps(server: HubServer) -> None:
    completed = server.deploy(FAKE_BROKEN_START=NEW)
    assert "COMMAND OUTPUT" in completed.stdout
    assert "APPLICATION LOG" in completed.stdout
    seen = "\n".join(server.steps)
    assert "COMMAND OUTPUT" not in seen
    assert "APPLICATION LOG" not in seen
    assert "container unhealthy" not in seen


def test_steps_are_printed_when_run_by_hand(server: HubServer) -> None:
    server.write_env()
    script = server.root / f"releases/{NEW}/deploy/hub/deploy.sh"
    wrapper = server.base / "by-hand.sh"
    wrapper.write_text(f"exec 3>&-\nexec /bin/bash {script} {NEW}\n", encoding="utf-8")
    completed = server.run(wrapper)
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.splitlines().count(f"{NEW} 已上线") == 1


def test_disconnected_caller_does_not_stop_the_deployment(server: HubServer) -> None:
    """runner 断开后 3 号描述符是没有读者的管道，写它会收到 SIGPIPE。"""
    server.write_env()
    script = server.root / f"releases/{NEW}/deploy/hub/deploy.sh"
    wrapper = server.base / "broken-pipe.sh"
    wrapper.write_text(
        f'exec 3> >(exec true)\nsleep 0.5\n/bin/bash {script} {NEW}\necho "status=$?"\n', encoding="utf-8"
    )
    completed = server.run(wrapper)
    assert "status=0" in completed.stdout, completed.stdout + completed.stderr


def test_env_files_are_never_changed(server: HubServer) -> None:
    server.write_env()
    names = (".env.hub", ".env.gateway")
    before = [(server.root / name).read_bytes() for name in names]
    server.deploy()
    server.deploy(FAKE_FAIL="up -d")
    assert [(server.root / name).read_bytes() for name in names] == before


def test_backup_is_private_and_complete(server: HubServer) -> None:
    assert server.deploy(FAKE_MIGRATION=NEW_REVISION).returncode == 0
    (backup,) = server.backups
    assert re.fullmatch(rf"hub-\d{{8}}T\d{{6}}Z-{OLD}\.db", backup.name)
    assert stat.S_IMODE(backup.stat().st_mode) == SECRET_MODE
    with closing(sqlite3.connect(backup)) as connection:
        assert connection.execute(f"SELECT version_num FROM {HUB_VERSION_TABLE}").fetchone() == (  # noqa: S608
            OLD_REVISION,
        )
    # 数据目录里不留副本
    assert [path.name for path in server.database.parent.iterdir()] == ["hub.db"]


def test_first_deployment(first_server: HubServer) -> None:
    completed = first_server.deploy(FAKE_MIGRATION=NEW_REVISION)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert first_server.backups == []
    assert first_server.state_text("deployed-commit").strip() == NEW


def test_running_version_is_not_deployed_again(server: HubServer) -> None:
    shutil.rmtree(server.root / "deploy")
    (server.root / "current").unlink()
    server.set_deployed(NEW)
    assert server.deploy().returncode == 0
    assert "不重复部署" in server.steps[-1]
    assert [line for line in server.log if " stop " in line or " build " in line] == []


def test_unhealthy_running_version_is_deployed_again(server: HubServer) -> None:
    (server.root / "current").unlink()
    server.set_deployed(NEW)
    assert server.deploy(FAKE_UNHEALTHY=NEW).returncode == 1
    server.index("docker build")


def test_gateway_restarts_only_when_its_config_changed(server: HubServer) -> None:
    assert server.deploy().returncode == 0
    assert [line for line in server.log if " restart " in line] == []


def test_changed_gateway_config_restarts_the_gateway(server: HubServer) -> None:
    (server.root / "deploy/hub/gateway.Caddyfile").write_text("# old\n", encoding="utf-8")
    assert server.deploy().returncode == 0
    restart = server.index("restart gateway")
    assert " up " in server.log[restart - 1]
    # 重启之后再等一次就绪
    assert " up " in server.log[restart + 1]
    installed = server.root / "deploy/hub/gateway.Caddyfile"
    assert installed.read_bytes() == (HUB_DEPLOY / "gateway.Caddyfile").read_bytes()


# ---------- 失败与恢复 ----------


@pytest.mark.parametrize("pattern", ["docker build", "pull --policy"])
def test_failure_before_the_switch_leaves_the_old_version_alone(server: HubServer, pattern: str) -> None:
    assert server.deploy(FAKE_FAIL=pattern).returncode == 1
    assert [line for line in server.log if " stop " in line or " up " in line] == []
    assert server.steps[-1].endswith("旧版本没有受影响")
    assert server.state_text("deployed-commit").strip() == OLD


@pytest.mark.parametrize("pattern", ["hub_db.py backup", "hub_db.py revision"])
def test_failed_backup_never_starts_the_new_version(server: HubServer, pattern: str) -> None:
    assert server.deploy(FAKE_FAIL=pattern).returncode == 1
    starts = [line for line in server.log if " up " in line]
    assert starts
    assert all(line.startswith("[b]") for line in starts)
    assert server.revision() == OLD_REVISION
    _assert_on_old_version(server)


@pytest.mark.parametrize("failure", ["FAKE_BROKEN_START", "FAKE_UNHEALTHY"])
def test_broken_version_without_migration_keeps_the_data(server: HubServer, failure: str) -> None:
    (server.root / f"releases/{OLD}/deploy/hub/gateway.Caddyfile").write_text("# old\n", encoding="utf-8")
    inode = server.database.stat().st_ino
    assert server.deploy(**{failure: NEW}).returncode == 1
    assert server.database.stat().st_ino == inode, "版本没变，不能换掉数据库文件"
    assert len(server.backups) == 1
    assert (server.root / "deploy/hub/gateway.Caddyfile").read_text(encoding="utf-8") == "# old\n"
    _assert_on_old_version(server)


@pytest.mark.parametrize("failure", ["FAKE_BROKEN_START", "FAKE_UNHEALTHY"])
def test_broken_version_with_migration_restores_the_backup(server: HubServer, failure: str) -> None:
    assert server.deploy(**{failure: NEW, "FAKE_MIGRATION": NEW_REVISION}).returncode == 1
    assert server.revision() == OLD_REVISION
    assert "written_by" not in server.tables()
    chown = (server.base / "chown.log").read_text(encoding="utf-8")
    assert "chown 1000:1000 " in chown
    # 停下新版本之后才动数据库
    stops = [number for number, line in enumerate(server.log) if " stop hub" in line]
    revisions = [number for number, line in enumerate(server.log) if "hub_db.py revision" in line]
    assert len(stops) == len(revisions) == 2
    assert stops[1] < revisions[1]
    _assert_on_old_version(server)


def test_hub_stays_down_when_it_cannot_be_stopped_or_read(server: HubServer) -> None:
    completed = server.deploy(FAKE_FAIL="stop hub")
    assert completed.returncode == 1
    assert "没有动数据库" in server.steps[-1]
    assert [line for line in server.log if " up " in line] == []


def test_old_version_that_does_not_recover_is_reported(server: HubServer) -> None:
    assert server.deploy(FAKE_UNHEALTHY=".*").returncode == 1
    assert "没有恢复正常" in server.steps[-1]


def test_failed_first_deployment_stays_stopped(first_server: HubServer) -> None:
    assert first_server.deploy(FAKE_BROKEN_START=NEW, FAKE_MIGRATION=NEW_REVISION).returncode == 1
    assert first_server.steps[-1].endswith("没有旧版本可以恢复，hub 保持停止")
    assert " stop hub" in [line for line in first_server.log if " up " in line or " stop " in line][-1]
    assert list(first_server.state.iterdir()) == []
    assert not (first_server.root / "current").is_symlink()


def test_interrupted_deployment_is_rolled_back(server: HubServer) -> None:
    """启动新版本时收到 TERM。"""
    docker = server.base / "bin/docker"
    text = docker.read_text(encoding="utf-8")
    marker = 'if arguments[0] == "ps":'
    killer = f'if " up " in line and tag == "{NEW}":\n    import signal\n    os.kill(os.getppid(), signal.SIGTERM)\n'
    docker.write_text(text.replace(marker, killer + marker), encoding="utf-8")
    assert server.deploy().returncode == 1
    assert "部署被中断" in server.steps[-1]
    _assert_on_old_version(server)


# ---------- PostgreSQL ----------


def test_postgres_deployment(server: HubServer) -> None:
    server.use_postgres()
    assert server.deploy(FAKE_MIGRATION=NEW_REVISION).returncode == 0
    order = [
        server.index("docker build"),
        server.index("pull --policy missing gateway postgres"),
        server.index("--no-recreate"),
        server.index("stop hub"),
        server.index("pg_dump"),
        server.index("pg_restore --list"),
        server.index("up -d --no-build --wait"),
    ]
    assert order == sorted(order)
    (backup,) = server.backups
    assert backup.name.endswith(f"-{OLD}.dump")
    assert stat.S_IMODE(backup.stat().st_mode) == SECRET_MODE
    assert backup.read_text(encoding="utf-8") == f"DUMP:{OLD_REVISION}"
    assert [line for line in server.log if "docker run" in line] == []


def test_broken_dump_is_not_a_backup(server: HubServer) -> None:
    server.use_postgres()
    assert server.deploy(FAKE_DUMP="truncated").returncode == 1
    assert [line for line in server.log if line.startswith("[a]") and " up " in line and "recreate" not in line] == []
    _assert_on_old_version(server)


@pytest.mark.parametrize(("migration", "is_restored"), [("", False), (NEW_REVISION, True)])
def test_postgres_is_restored_only_after_a_migration(server: HubServer, migration: str, is_restored: bool) -> None:
    server.use_postgres()
    assert server.deploy(FAKE_BROKEN_START=NEW, FAKE_MIGRATION=migration).returncode == 1
    assert server.postgres_revision == OLD_REVISION
    restores = [line for line in server.log if "postgres sh -c <script>" in line]
    assert len(restores) == int(is_restored)
    _assert_on_old_version(server)


def test_first_postgres_deployment(first_server: HubServer) -> None:
    first_server.use_postgres(revision=None)
    assert first_server.deploy(FAKE_MIGRATION=NEW_REVISION).returncode == 0
    assert first_server.postgres_revision == NEW_REVISION


# ---------- 清理 ----------


def test_cleanup_uses_exact_names(server: HubServer) -> None:
    for number, digit in enumerate("cdef", start=1):
        path = server.root / "releases" / (digit * 40)
        path.mkdir()
        os.utime(path, (number, number))
    # 上一个成功版本即使最旧也不能删
    os.utime(server.root / "releases" / OLD, (0, 0))
    (server.root / "releases/notes").mkdir()
    kept = ["hub-20260101T000000Z-manual.db", "other.db"]
    old_backups = [f"hub-2026010{day}T000000Z-{OLD}.db" for day in range(1, 8)]
    for name in [*kept, *old_backups]:
        (server.root / "backups" / name).touch()
    assert server.deploy().returncode == 0
    assert {path.name for path in (server.root / "releases").iterdir()} == {NEW, OLD, "f" * 40, "e" * 40, "notes"}
    removed = [line.split(" docker ")[1] for line in server.log if "image rm" in line]
    assert removed == [f"image rm note-cue-hub:{digit * 40}" for digit in "dc"]
    names = [path.name for path in server.backups]
    assert set(kept) <= set(names)
    assert [name for name in names if name in old_backups] == old_backups[-4:]
    assert [line for line in server.log if GLOBAL_CLEANUP.search(line)] == []


def test_failed_cleanup_only_warns(server: HubServer) -> None:
    for number, digit in enumerate("cdef", start=1):
        path = server.root / "releases" / (digit * 40)
        path.mkdir()
        os.utime(path, (number, number))
    completed = server.deploy(FAKE_FAIL="image rm")
    assert completed.returncode == 0
    assert "没有清理干净" in completed.stderr
    assert (server.root / "releases" / ("c" * 40)).is_dir()


# ---------- compose.sh ----------


def test_manual_compose_uses_the_deployed_version(server: HubServer) -> None:
    server.write_env()
    script = server.root / "current/deploy/hub/compose.sh"
    completed = server.run(script, "ps", COMPOSE_FILE="other.yaml")
    assert completed.returncode == 0, completed.stderr
    installed = f"{server.root}/deploy/hub"
    assert server.log == [
        f"[] docker compose --env-file {server.root}/.env.hub --env-file {server.root}/.env.gateway "
        f"--env-file {server.state}/deployed.env --project-directory {installed} "
        f"-f {installed}/compose.hub.yaml -f {installed}/compose.gateway.yaml ps"
    ]


def test_manual_compose_needs_a_deployment(first_server: HubServer) -> None:
    first_server.write_env()
    script = first_server.root / f"releases/{NEW}/deploy/hub/compose.sh"
    assert first_server.run(script, "ps").returncode == 1
    assert first_server.log == []


def test_real_compose_accepts_the_arguments(server: HubServer) -> None:
    """用真的 ``docker compose config`` 展开：版本号取自 deployed.env，相对路径落在部署目录。"""
    docker = shutil.which("docker")
    if docker is None:
        pytest.skip("没有安装 docker")
    plan = server.deploy("--dry-run", NEW).stdout.splitlines()
    command = next(line for line in plan if line.startswith("compose=")).removeprefix("compose=").split()
    results = {}
    for name, extra in {"file": {}, "environment": {"HUB_TAG": NEW}}.items():
        completed = subprocess.run(  # noqa: S603 -- 由部署脚本自己组出
            [docker, *command[1:], "config"],
            env={"PATH": os.environ["PATH"], "HOME": os.environ["HOME"], **extra},
            capture_output=True,
            text=True,
            timeout=TIMEOUT_SECONDS,
            check=False,
        )
        assert completed.returncode == 0, completed.stderr
        results[name] = completed.stdout
    assert f"image: note-cue-hub:{OLD}" in results["file"]
    assert f"image: note-cue-hub:{NEW}" in results["environment"]
    assert f"source: {server.root}/data/hub/app" in results["file"]


# ---------- hub_db.py ----------


@pytest.fixture(scope="module")
def hub_db() -> ModuleType:
    spec = importlib.util.spec_from_file_location("hub_db", HUB_DEPLOY / "hub_db.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_version_table_name_matches_the_hub(hub_db: ModuleType) -> None:
    assert hub_db.VERSION_TABLE == HUB_VERSION_TABLE
    assert HUB_VERSION_TABLE in hub_db.REVISION_SQL
    assert f'VERSION_TABLE="{HUB_VERSION_TABLE}"' in (HUB_DEPLOY / "deploy.sh").read_text(encoding="utf-8")


def test_revision(hub_db: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert hub_db.main(["revision"], tmp_path) == 1
    assert not (tmp_path / "hub.db").exists(), "读版本不能顺手建一个空库"
    with closing(sqlite3.connect(tmp_path / "hub.db")) as connection:
        connection.execute("CREATE TABLE other (id INTEGER)")
        assert hub_db.main(["revision"], tmp_path) == 0
        connection.execute(f"CREATE TABLE {HUB_VERSION_TABLE} (version_num VARCHAR(32) NOT NULL)")
        assert hub_db.main(["revision"], tmp_path) == 0
        connection.execute(f"INSERT INTO {HUB_VERSION_TABLE} VALUES ('r1')")  # noqa: S608 -- 常量表名
        connection.commit()
        assert hub_db.main(["revision"], tmp_path) == 0
        assert capsys.readouterr().out == "\n\nr1\n"
        connection.execute(f"INSERT INTO {HUB_VERSION_TABLE} VALUES ('r2')")  # noqa: S608 -- 常量表名
        connection.commit()
    assert hub_db.main(["revision"], tmp_path) == 1


def test_backup_includes_the_wal(hub_db: ModuleType, tmp_path: Path) -> None:
    with closing(sqlite3.connect(tmp_path / "hub.db")) as connection:
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("CREATE TABLE note (body TEXT)")
        connection.execute("INSERT INTO note VALUES ('latest')")
        connection.commit()
        assert (tmp_path / "hub.db-wal").stat().st_size > 0
        assert hub_db.main(["backup", "copy.db"], tmp_path) == 0
    with closing(sqlite3.connect(tmp_path / "copy.db")) as copy:
        assert copy.execute("SELECT body FROM note").fetchall() == [("latest",)]
    assert stat.S_IMODE((tmp_path / "copy.db").stat().st_mode) == SECRET_MODE


def test_backup_of_a_damaged_database_fails(hub_db: ModuleType, tmp_path: Path) -> None:
    (tmp_path / "hub.db").write_bytes(b"not a database" * 100)
    assert hub_db.main(["backup", "copy.db"], tmp_path) == 1
    assert not (tmp_path / "copy.db").exists()


def test_backup_never_overwrites(hub_db: ModuleType, tmp_path: Path) -> None:
    sqlite3.connect(tmp_path / "hub.db").close()
    (tmp_path / "copy.db").write_text("previous", encoding="utf-8")
    assert hub_db.main(["backup", "copy.db"], tmp_path) == 1
    assert (tmp_path / "copy.db").read_text(encoding="utf-8") == "previous"


@pytest.mark.parametrize("name", ["../copy.db", "/data/copy.db", "hub.db", "copy", "", "-x.db"])
def test_backup_name_is_checked(hub_db: ModuleType, tmp_path: Path, name: str) -> None:
    with pytest.raises(SystemExit) as error:
        hub_db.main(["backup", name], tmp_path)
    assert error.value.code == EXIT_USAGE
