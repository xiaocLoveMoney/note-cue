"""``deploy.sh --node``：按清单拉取镜像、部署、回滚、中断恢复，以及写给更新程序的步骤与结果文件。

以子进程在临时目录里跑真实脚本；``docker`` 换成有状态的假命令（``fakes_node_docker.py``），不访问网络与 Docker。
"""

import copy
import json
import os
import secrets
import shutil
import signal
import sqlite3
import subprocess
import sys
from contextlib import closing
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from typing import Any

import pytest

from note_cue_release.consts import ARCHITECTURES, IMAGE_NAMES
from tests.test_deploy_script import UNBRACED_VARIABLE

ROOT = Path(__file__).parents[1]
DEPLOY_DIR = ROOT / "deploy"
FAKE_DOCKER = Path(__file__).with_name("fakes_node_docker.py")
NEW, OLD = "a" * 40, "b" * 40
OLD_SCHEMA, NEW_SCHEMA = "s1", "s2"
PREFIX = "registry.example.com/notecue"
SECRET_BYTES = 24
TIMEOUT_SECONDS = 60
EXIT_USAGE = 2
SLOTS_FILE = "deploy/compose.slots.yaml"
LLBOT_IMAGE = "note-cue/llbot-slot:9.0.13-p1"
CADDY_IMAGE = "note-cue/caddy:node"
OLD_ROWS = "row-1\n"
DEPLOY_STEPS = ["stop app", "<script> backup", "alembic upgrade", "tag .*llbot-slot", " up -d", "exec -T app"]
ROLLBACK_STEPS = ["stop app", "<script> backup", "<script> restore", "tag .*llbot-slot", " up -d", "exec -T app"]


def _digest(name: str, commit: str) -> str:
    return "sha256:" + sha256(f"{name} {commit}".encode()).hexdigest()


@dataclass
class Node:
    """临时目录里的节点：部署目录、状态目录、假命令与运行方法。"""

    base: Path
    variables: dict[str, str]
    digests: dict[str, dict[str, str]] = field(default_factory=dict)

    @property
    def root(self) -> Path:
        """部署目录。"""
        return self.base / "note-cue"

    @property
    def log(self) -> list[str]:
        """假 docker 收到的命令。"""
        path = self.base / "fake/log"
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

    @property
    def result(self) -> tuple[str, str] | None:
        """结果文件里的结果与错误码；没写时为空值。"""
        path = self.base / "result.json"
        if not path.exists():
            return None
        document = json.loads(path.read_text(encoding="utf-8"))
        assert set(document) == {"result", "error_code"}
        return document["result"], document["error_code"]

    @property
    def app(self) -> str:
        """正在运行的版本；没有时为空串。"""
        path = self.base / "fake/app"
        return path.read_text(encoding="utf-8").removeprefix("note-cue:") if path.exists() else ""

    @property
    def database(self) -> str:
        """数据库文件的内容：第一行是结构，其余是数据。"""
        return (self.root / "data/note_cue.db").read_text(encoding="utf-8")

    @property
    def images(self) -> dict[str, str]:
        """本机的镜像名与镜像 ID。"""
        return json.loads((self.base / "fake/images.json").read_text(encoding="utf-8"))

    def add_release(self, commit: str) -> None:
        """放好某个版本的部署文件与清单。"""
        release = self.root / "releases" / commit
        release.mkdir(parents=True)
        shutil.copy(ROOT / "compose.yaml", release)
        shutil.copytree(DEPLOY_DIR, release / "deploy", ignore=shutil.ignore_patterns("__pycache__"))
        with (release / "deploy/Caddyfile").open("a", encoding="utf-8") as caddyfile:
            caddyfile.write(f"# {commit}\n")
        self.digests[commit] = {name: _digest(name, commit) for name in IMAGE_NAMES}
        self.write_manifest(commit)

    def write_manifest(self, commit: str, /, **changes: Any) -> None:
        """写清单；``changes`` 覆盖顶层字段。"""
        images = {name: dict.fromkeys(ARCHITECTURES, digest) for name, digest in self.digests[commit].items()}
        path = self.root / "releases" / commit / "manifest.json"
        path.write_text(json.dumps({"commit": commit, "images": images, **changes}), encoding="utf-8")

    def run(self, script_commit: str, *arguments: str, **extra: str) -> subprocess.CompletedProcess[str]:
        """按更新程序的方式调用脚本：新会话、环境变量从头构造。"""
        lines = [f"{name}={value}" for name, value in self.variables.items()]
        (self.root / ".env").write_text("\n".join(lines) + "\n", encoding="utf-8")
        for name in ("result.json", "step", "fake/log"):
            (self.base / name).unlink(missing_ok=True)
        release = self.root / "releases" / script_commit
        environment = {
            "PATH": f"{self.base}/bin:/usr/bin:/bin",
            "NOTE_CUE_DEPLOY_DIR": str(self.root),
            "NOTE_CUE_NODE_STATE_DIR": str(self.base / "state"),
            "NOTE_CUE_MANIFEST": str(release / "manifest.json"),
            "NOTE_CUE_IMAGE_PREFIX": PREFIX,
            "NOTE_CUE_STEP_FILE": str(self.base / "step"),
            "NOTE_CUE_RESULT_FILE": str(self.base / "result.json"),
            "HEALTH_TIMEOUT_SECONDS": "0",
            "HEALTH_POLL_SECONDS": "0",
            "PULL_RETRY_SECONDS": "0",
            "FAKE_STATE": str(self.base / "fake"),
            **extra,
        }
        return subprocess.run(  # noqa: S603 -- 列表参数，固定跑仓库里的脚本
            ["/bin/bash", str(release / "deploy/deploy.sh"), "--node", *arguments],
            env=environment,
            capture_output=True,
            text=True,
            timeout=TIMEOUT_SECONDS,
            check=False,
            start_new_session=True,
        )

    def write_rows(self, rows: str) -> None:
        """前台写了一些数据。"""
        with (self.root / "data/note_cue.db").open("a", encoding="utf-8") as database:
            database.write(rows)

    def assert_clean(self) -> None:
        """没有留下现场。"""
        assert not (self.root / ".deploy-journal").exists()
        assert not (self.root / ".deploy-previous").exists()

    def assert_running(self, commit: str, schema: str) -> None:
        """正在运行的版本、部署文件、槽位镜像与数据库结构都属于 ``commit``。"""
        assert self.app == commit
        assert self.database.startswith(schema + "\n")
        assert (self.root / "deploy/Caddyfile").read_text(encoding="utf-8").endswith(f"# {commit}\n")
        assert self.images[LLBOT_IMAGE] == self.digests[commit]["llbot-slot"]
        if self.variables.get("DEPLOY_PUBLIC") == "true":
            assert self.images[CADDY_IMAGE] == self.digests[commit]["caddy"]
        else:
            assert CADDY_IMAGE not in self.images


def _prepare(tmp_path: Path) -> Node:
    for name in ("bin", "fake", "state/public", "state/requests", "note-cue/deploy", "note-cue/data"):
        (tmp_path / name).mkdir(parents=True)
    docker = tmp_path / "bin/docker"
    docker.write_text(f'#!/bin/sh\nexec "{sys.executable}" -I -S "{FAKE_DOCKER}" "$@"\n', encoding="utf-8")
    sudo = tmp_path / "bin/sudo"
    sudo.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    for path in (docker, sudo):
        path.chmod(0o755)
    (tmp_path / "bin/python3").symlink_to(sys.executable)
    schemas = json.dumps({OLD: OLD_SCHEMA, NEW: NEW_SCHEMA})
    (tmp_path / "fake/schemas.json").write_text(schemas, encoding="utf-8")
    node = Node(
        tmp_path,
        {
            "NODE_MODE": "true",
            "DEPLOY_PUBLIC": "true",
            "SESSION_SECRET": secrets.token_hex(SECRET_BYTES),
            "SETUP_CODE_HASH": sha256(secrets.token_bytes(SECRET_BYTES)).hexdigest(),
            "PUBLIC_BASE_URL": "https://note.example.com",
            "NOTE_CUE_DOMAIN": "note.example.com",
            "SLOT_MANIFEST_PATH": "data/llbot-slots/slots.json",
        },
    )
    shutil.copy(DEPLOY_DIR / "compose.slots.example.yaml", node.root / SLOTS_FILE)
    node.add_release(OLD)
    node.add_release(NEW)
    return node


def _copy(template: Node, target: Path) -> Node:
    shutil.copytree(template.base, target / "server", symlinks=True)
    return Node(target / "server", dict(template.variables), copy.deepcopy(template.digests))


@pytest.fixture(scope="module")
def fresh_template(tmp_path_factory: pytest.TempPathFactory) -> Node:
    return _prepare(tmp_path_factory.mktemp("fresh"))


@pytest.fixture(scope="module")
def node_template(fresh_template: Node, tmp_path_factory: pytest.TempPathFactory) -> Node:
    node = _copy(fresh_template, tmp_path_factory.mktemp("installed"))
    completed = node.run(OLD, OLD)
    assert completed.returncode == 0, completed.stderr
    (node.root / "data/note_cue.db").write_text(f"{OLD_SCHEMA}\n{OLD_ROWS}", encoding="utf-8")
    return node


@pytest.fixture(scope="module")
def updated_template(node_template: Node, tmp_path_factory: pytest.TempPathFactory) -> Node:
    node = _copy(node_template, tmp_path_factory.mktemp("updated"))
    completed = node.run(NEW, NEW)
    assert completed.returncode == 0, completed.stderr
    node.write_rows("row-2\n")
    return node


@pytest.fixture
def fresh_node(fresh_template: Node, tmp_path: Path) -> Node:
    """安装脚本跑完、还没有部署过的节点。"""
    return _copy(fresh_template, tmp_path)


@pytest.fixture
def node(node_template: Node, tmp_path: Path) -> Node:
    """旧版本已经装好、有一行数据的节点。"""
    return _copy(node_template, tmp_path)


@pytest.fixture
def updated_node(updated_template: Node, tmp_path: Path) -> Node:
    """从旧版本更新到新版本（做过迁移），之后又写了一行数据。"""
    return _copy(updated_template, tmp_path)


# ---------- 参数与配置 ----------


def test_steps_script_is_clean() -> None:
    text = (DEPLOY_DIR / "node/steps.sh").read_text(encoding="utf-8")
    assert UNBRACED_VARIABLE.findall(text) == [], "中文前面的变量要写成 ${名字}，原因见 test_deploy_script.py"
    shellcheck = shutil.which("shellcheck")
    if shellcheck is None:
        pytest.skip("没有安装 shellcheck")
    completed = subprocess.run(  # noqa: S603 -- 列表参数，固定检查仓库里的脚本
        [shellcheck, "-x", "deploy/node/steps.sh"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=TIMEOUT_SECONDS,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout


@pytest.mark.parametrize("arguments", [("--rollback", "--recover", NEW), ("--rollback", NEW), ("latest",), ()])
def test_bad_arguments(node: Node, arguments: tuple[str, ...]) -> None:
    assert node.run(NEW, *arguments).returncode == EXIT_USAGE
    assert node.log == []


def test_node_actions_require_node_option(node: Node) -> None:
    completed = subprocess.run(  # noqa: S603 -- 列表参数，固定跑仓库里的脚本
        ["/bin/bash", str(DEPLOY_DIR / "deploy.sh"), "--rollback"],
        env={"PATH": "/usr/bin:/bin", "HOME": str(node.base)},
        capture_output=True,
        timeout=TIMEOUT_SECONDS,
        check=False,
    )
    assert completed.returncode == EXIT_USAGE


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("NODE_MODE", "false"),
        ("DEPLOY_PUBLIC", "false"),
        ("SETUP_CODE_HASH", ""),
        ("SETUP_CODE_HASH", "abc"),
        ("SESSION_SECRET", ""),
        ("NOTE_CUE_DOMAIN", ""),
        ("LLBOT_SLOT_IMAGE", "example.com/other:1"),
    ],
)
def test_bad_configuration_changes_nothing(node: Node, name: str, value: str) -> None:
    node.variables[name] = value
    completed = node.run(NEW, NEW)
    assert completed.returncode == 1
    assert name in completed.stderr
    assert node.result == ("failed", "internal")
    assert node.log == []


def test_owner_settings_are_not_required(node: Node) -> None:
    assert not {"OWNER_USERNAME", "OWNER_EMAIL", "DASHBOARD_PASSWORD"} & set(node.variables)
    assert node.run(NEW, "--dry-run", NEW).returncode == 0
    assert node.result is None, "dry-run 不写结果文件"


def test_missing_exchange_directory_fails_before_docker(node: Node) -> None:
    (node.base / "state/requests").rmdir()
    assert node.run(NEW, NEW).returncode == 1
    assert node.result == ("failed", "internal")
    assert node.log == []


@pytest.mark.parametrize("name", ["llbot-slots", "llbot-slots/2", "proxy-slots/1", "postgres", "caddy", "caddy/data"])
def test_links_in_the_data_directory_stop_the_deploy(node: Node, name: str) -> None:
    """``data`` 归前台容器所有；docker 会跟随链接，把别的目录挂进容器。"""
    path = node.root / "data" / name
    if path.is_dir():
        shutil.rmtree(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.symlink_to("/etc")
    completed = node.run(NEW, NEW)
    assert completed.returncode == 1
    assert f"data/{name} 是符号链接" in completed.stderr
    assert node.result == ("failed", "internal")
    assert node.log == []


# ---------- compose 文件 ----------


@pytest.mark.parametrize("has_pg", [False, True], ids=["sqlite", "postgres"])
def test_real_compose_expands(node: Node, has_pg: bool) -> None:
    """用真的 ``docker compose config`` 解析：没有 0 号槽位，镜像都用本地标签，不构建也不拉取。"""
    docker = shutil.which("docker")
    if docker is None:
        pytest.skip("没有安装 docker")
    if has_pg:
        node.variables |= {"DEPLOY_PG": "true", "POSTGRES_PASSWORD": secrets.token_hex(SECRET_BYTES)}
        node.variables["DATABASE_URL"] = "postgresql+asyncpg://note_cue@postgres:5432/note_cue"
    plan = node.run(NEW, "--dry-run", NEW)
    compose = next(line for line in plan.stdout.splitlines() if line.startswith("compose="))
    completed = subprocess.run(  # noqa: S603 -- 列表参数，由部署脚本自己组出
        [docker, *compose.removeprefix("compose=").split()[1:], "config", "--format", "json"],
        cwd=node.root,
        env={"PATH": os.environ["PATH"], "HOME": os.environ["HOME"], "NOTE_CUE_TAG": NEW},
        capture_output=True,
        text=True,
        timeout=TIMEOUT_SECONDS,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    services = json.loads(completed.stdout)["services"]
    slots = {"slot1-llbot", "slot1-egress", "slot2-llbot", "slot2-egress"}
    assert set(services) == {"app", "caddy"} | slots | ({"postgres"} if has_pg else set())
    app = services["app"]
    assert app["image"] == f"note-cue:{NEW}"
    assert "build" not in app
    assert "ports" not in app
    assert app["environment"]["NODE_MODE"] == "true"
    assert app["environment"]["CLIENT_IP_HEADER"] == "X-Real-IP"
    mounts = {volume["target"]: volume for volume in app["volumes"]}
    assert mounts["/app/node/public"]["source"] == "/var/lib/note-cue-node/public"
    assert mounts["/app/node/public"]["read_only"] is True
    assert "read_only" not in mounts["/app/node/requests"]
    assert services["caddy"]["image"] == CADDY_IMAGE
    assert {services[name].get("pull_policy") for name in {"app", "caddy", "postgres"} & set(services)} == {"never"}


def test_compose_wrapper_uses_node_file(node: Node) -> None:
    assert not (node.root / "deploy/compose.deploy.yaml").exists()
    completed = subprocess.run(  # noqa: S603 -- 列表参数，固定跑仓库里的脚本
        ["/bin/bash", str(node.root / "deploy/compose.sh"), "restart", "app"],
        env={"PATH": f"{node.base}/bin:/usr/bin:/bin", "FAKE_STATE": str(node.base / "fake")},
        capture_output=True,
        text=True,
        timeout=TIMEOUT_SECONDS,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert node.log[-1] == (
        "[b] compose --project-directory . -f ./compose.yaml -f ./deploy/compose.public.yaml "
        f"-f ./deploy/compose.node.yaml -f {SLOTS_FILE} --profile llbot restart app"
    )


# ---------- 部署 ----------


def test_first_install(fresh_node: Node) -> None:
    completed = fresh_node.run(OLD, OLD)
    assert completed.returncode == 0, completed.stderr
    assert fresh_node.result == ("succeeded", "")
    assert fresh_node.app == OLD
    pulled = [line for line in fresh_node.log if " pull " in line]
    assert sorted(line.split()[-1] for line in pulled) == sorted(
        f"{PREFIX}/{name}@{fresh_node.digests[OLD][name]}" for name in IMAGE_NAMES if name != "postgres"
    )
    assert not any(" build" in line and "--no-build" not in line for line in fresh_node.log)
    fresh_node.assert_clean()


@pytest.mark.parametrize(
    ("extra", "code"), [({"FAKE_FAIL": " up -d"}, "start_failed"), ({"FAKE_UNHEALTHY": OLD}, "health_failed")]
)
def test_failed_first_install_can_be_repeated(fresh_node: Node, extra: dict[str, str], code: str) -> None:
    assert fresh_node.run(OLD, OLD, **extra).returncode == 1
    assert fresh_node.result == ("failed", code)
    assert fresh_node.app == ""
    fresh_node.assert_clean()
    assert fresh_node.run(OLD, OLD).returncode == 0


def test_update_backs_up_and_migrates(node: Node) -> None:
    completed = node.run(NEW, NEW)
    assert completed.returncode == 0, completed.stderr
    assert node.result == ("succeeded", "")
    assert (node.base / "step").read_text(encoding="utf-8") == "health\n"
    node.assert_running(NEW, NEW_SCHEMA)
    assert OLD_ROWS in node.database
    node.assert_clean()


def test_unchanged_slot_image_is_not_retagged(node: Node) -> None:
    """标签一动，compose 就会重建槽位容器，用户的 QQ 掉线。"""
    node.digests[NEW]["llbot-slot"] = node.digests[OLD]["llbot-slot"]
    node.write_manifest(NEW)
    assert node.run(NEW, NEW).returncode == 0
    assert not any(" tag " in line and "llbot-slot" in line for line in node.log)
    assert any(" tag " in line and "proxy-slot" in line for line in node.log)


@pytest.mark.parametrize(
    ("pattern", "code"),
    [
        (" pull ", "pull_failed"),
        ("<script> check", "internal"),
    ],
)
def test_failure_before_switch_keeps_old_version(node: Node, pattern: str, code: str) -> None:
    assert node.run(NEW, NEW, FAKE_FAIL=pattern).returncode == 1
    assert node.result == ("failed", code)
    assert not any("stop app" in line or " up " in line for line in node.log)
    node.assert_running(OLD, OLD_SCHEMA)
    node.assert_clean()


@pytest.mark.parametrize(
    ("changes", "code"),
    [({"commit": OLD}, "manifest_invalid"), ({"images": {}}, "manifest_invalid")],
)
def test_unusable_manifest(node: Node, changes: dict[str, Any], code: str) -> None:
    node.write_manifest(NEW, **changes)
    assert node.run(NEW, NEW).returncode == 1
    assert node.result == ("failed", code)


def test_missing_architecture(node: Node) -> None:
    node.write_manifest(NEW, images={name: {"riscv64": digest} for name, digest in node.digests[NEW].items()})
    assert node.run(NEW, NEW).returncode == 1
    assert node.result == ("failed", "arch_unsupported")


@pytest.mark.parametrize("prefix", ["Example.com/x", "example.com/x --help", "", "/x"])
def test_bad_image_prefix(node: Node, prefix: str) -> None:
    completed = node.run(NEW, NEW, NOTE_CUE_IMAGE_PREFIX=prefix)
    if prefix:
        assert node.result == ("failed", "manifest_invalid")
    else:
        assert completed.returncode == 0
        assert any(" pull --quiet ghcr.io/xiaoclovemoney/note-cue@" in line for line in node.log)


@pytest.mark.parametrize(
    ("extra", "code"),
    [
        ({"FAKE_FAIL": "<script> backup"}, "backup_failed"),
        ({"FAKE_FAIL": "alembic"}, "migrate_failed"),
        ({"FAKE_FAIL": r"^\[a\] .* up -d"}, "start_failed"),
        ({"FAKE_UNHEALTHY": NEW}, "health_failed"),
    ],
)
def test_failed_update_is_rolled_back(node: Node, extra: dict[str, str], code: str) -> None:
    before = node.database
    assert node.run(NEW, NEW, **extra).returncode == 1
    assert node.result == ("rolled_back", code)
    node.assert_running(OLD, OLD_SCHEMA)
    assert node.database == before
    node.assert_clean()


def test_failed_restore_is_reported_and_can_be_retried(node: Node) -> None:
    assert node.run(NEW, NEW, FAKE_FAIL="alembic|<script> restore").returncode == 1
    assert node.result == ("failed", "restore_failed")
    assert node.run(NEW, NEW).returncode == 1
    assert node.result == ("failed", "interrupted"), "现场没收拾之前不能再部署"
    assert node.run(NEW, "--recover", NEW).returncode == 1
    assert node.result == ("rolled_back", "interrupted")
    node.assert_running(OLD, OLD_SCHEMA)


def test_stop_request_rolls_back(node: Node) -> None:
    """更新程序让脚本停下时，先恢复旧版本再退出。"""
    docker = node.base / "bin/docker"
    text = docker.read_text(encoding="utf-8")
    trigger = 'case "$*" in *"alembic upgrade"*) kill -TERM "$PPID";; esac\n'
    docker.write_text(text.replace("#!/bin/sh\n", f"#!/bin/sh\n{trigger}"), encoding="utf-8")
    assert node.run(NEW, NEW).returncode == 1
    assert node.result == ("rolled_back", "interrupted")
    node.assert_running(OLD, OLD_SCHEMA)


def test_old_releases_and_images_are_cleaned_except_rollback_target(node: Node) -> None:
    for number in range(4):
        release = node.root / "releases" / (f"{number}" * 40)
        release.mkdir()
        shared = f"caddy {PREFIX}/caddy@{node.digests[OLD]['caddy']}"
        (release / ".images").write_text(f"{shared}\nproxy-slot {PREFIX}/proxy-slot@{number}\n", encoding="utf-8")
        node_images = node.images | {f"{PREFIX}/proxy-slot@{number}": "x"}
        (node.base / "fake/images.json").write_text(json.dumps(node_images), encoding="utf-8")
    os.utime(node.root / "releases" / OLD, (0, 0))
    assert node.run(NEW, NEW).returncode == 0
    remaining = {path.name for path in (node.root / "releases").iterdir()}
    assert {NEW, OLD} <= remaining
    assert len(remaining) == 4
    kept = {f"{PREFIX}/proxy-slot@{name[0]}" for name in remaining - {NEW, OLD}}
    assert {name for name in node.images if name.startswith(f"{PREFIX}/proxy-slot@") and len(name) < 60} == kept
    assert f"{PREFIX}/caddy@{node.digests[OLD]['caddy']}" in node.images


# ---------- 回滚 ----------


def test_rollback_restores_database_and_version(updated_node: Node) -> None:
    completed = updated_node.run(NEW, "--rollback")
    assert completed.returncode == 0, completed.stderr
    assert updated_node.result == ("succeeded", "")
    updated_node.assert_running(OLD, OLD_SCHEMA)
    assert updated_node.database == f"{OLD_SCHEMA}\n{OLD_ROWS}"
    updated_node.assert_clean()
    assert updated_node.run(OLD, "--rollback").returncode == 1, "只能回一版"
    assert updated_node.result == ("failed", "internal")


def test_rollback_without_migration_keeps_data(node: Node) -> None:
    (node.base / "fake/schemas.json").write_text(json.dumps({OLD: OLD_SCHEMA, NEW: OLD_SCHEMA}), encoding="utf-8")
    assert node.run(NEW, NEW).returncode == 0
    node.write_rows("row-2\n")
    assert node.run(NEW, "--rollback").returncode == 0
    node.assert_running(OLD, OLD_SCHEMA)
    assert "row-2" in node.database


def test_failed_rollback_returns_to_the_newer_version(updated_node: Node) -> None:
    before = updated_node.database
    assert updated_node.run(NEW, "--rollback", FAKE_UNHEALTHY=OLD).returncode == 1
    assert updated_node.result == ("rolled_back", "health_failed")
    updated_node.assert_running(NEW, NEW_SCHEMA)
    assert updated_node.database == before
    assert updated_node.run(NEW, "--rollback").returncode == 0, "失败之后还能再试"


def test_rollback_refuses_when_backup_is_gone(updated_node: Node) -> None:
    for backup in (updated_node.root / "data/backups").iterdir():
        backup.unlink()
    assert updated_node.run(NEW, "--rollback").returncode == 1
    assert updated_node.result == ("failed", "internal")
    assert not any("stop app" in line for line in updated_node.log)
    updated_node.assert_running(NEW, NEW_SCHEMA)


def test_rollback_backup_is_protected_from_cleaning(updated_node: Node) -> None:
    target = next(path.name for path in (updated_node.root / "data/backups").iterdir())
    assert updated_node.run(NEW, "--rollback").returncode == 0
    assert any(line.endswith(f"--keep {target}") and " backup " in line for line in updated_node.log)


# ---------- 中断恢复 ----------


@pytest.mark.parametrize("is_after", ["false", "true"], ids=["before", "after"])
@pytest.mark.parametrize("step", DEPLOY_STEPS)
def test_killed_update_recovers(node: Node, step: str, is_after: str) -> None:
    killed = node.run(NEW, NEW, FAKE_KILL=rf"^\[a\] .*{step}", FAKE_KILL_AFTER=is_after)
    assert killed.returncode == -signal.SIGKILL
    assert node.result is None
    completed = node.run(NEW, "--recover", NEW)
    if node.app == NEW:
        assert (completed.returncode, node.result) == (0, ("succeeded", ""))
        node.assert_running(NEW, NEW_SCHEMA)
    else:
        assert (completed.returncode, node.result) == (1, ("rolled_back", "interrupted"))
        node.assert_running(OLD, OLD_SCHEMA)
    assert OLD_ROWS in node.database
    node.assert_clean()


@pytest.mark.parametrize("is_after", ["false", "true"], ids=["before", "after"])
@pytest.mark.parametrize("step", ROLLBACK_STEPS)
def test_killed_rollback_recovers(updated_node: Node, step: str, is_after: str) -> None:
    killed = updated_node.run(NEW, "--rollback", FAKE_KILL=step, FAKE_KILL_AFTER=is_after)
    assert killed.returncode == -signal.SIGKILL
    completed = updated_node.run(NEW, "--recover", OLD)
    if updated_node.app == OLD:
        assert (completed.returncode, updated_node.result) == (0, ("succeeded", ""))
        updated_node.assert_running(OLD, OLD_SCHEMA)
    else:
        assert (completed.returncode, updated_node.result) == (1, ("rolled_back", "interrupted"))
        updated_node.assert_running(NEW, NEW_SCHEMA)
        assert "row-2" in updated_node.database
    updated_node.assert_clean()


@pytest.mark.parametrize("step", ["stop app", "<script> restore", r"^\[b\] .* up -d", r"^\[b\] .*exec -T app"])
def test_killed_recovery_can_be_repeated(node: Node, step: str) -> None:
    assert node.run(NEW, NEW, FAKE_KILL="alembic", FAKE_KILL_AFTER="true").returncode == -signal.SIGKILL
    assert node.run(NEW, "--recover", NEW, FAKE_KILL=step, FAKE_KILL_AFTER="true").returncode == -signal.SIGKILL
    assert node.run(NEW, "--recover", NEW).returncode == 1
    assert node.result == ("rolled_back", "interrupted")
    node.assert_running(OLD, OLD_SCHEMA)
    assert OLD_ROWS in node.database


def test_data_written_after_recovery_is_kept(node: Node) -> None:
    """旧版本已经起来、写了新数据之后恢复再次中断：不能用备份再盖一遍。"""
    node.run(NEW, NEW, FAKE_KILL="alembic", FAKE_KILL_AFTER="true")
    node.run(NEW, "--recover", NEW, FAKE_KILL=r"^\[b\] .* up -d", FAKE_KILL_AFTER="true")
    node.write_rows("row-3\n")
    node.run(NEW, "--recover", NEW)
    assert node.result == ("rolled_back", "interrupted")
    assert "row-3" in node.database


def test_recover_before_any_change(node: Node) -> None:
    node.run(NEW, NEW, FAKE_KILL=" pull ")
    assert node.run(NEW, "--recover", NEW).returncode == 1
    assert node.result == ("failed", "")
    node.assert_running(OLD, OLD_SCHEMA)
    assert node.run(NEW, NEW).returncode == 0


def test_recover_after_completion(updated_node: Node) -> None:
    for _ in range(2):
        assert updated_node.run(NEW, "--recover", NEW).returncode == 0
        assert updated_node.result == ("succeeded", "")
    assert "row-2" in updated_node.database


def test_unhealthy_new_version_is_rolled_back_on_recovery(node: Node) -> None:
    node.run(NEW, NEW, FAKE_KILL="exec -T app")
    assert node.run(NEW, "--recover", NEW, FAKE_UNHEALTHY=NEW).returncode == 1
    assert node.result == ("rolled_back", "health_failed")
    node.assert_running(OLD, OLD_SCHEMA)


def test_killed_first_install_can_be_repeated(fresh_node: Node) -> None:
    fresh_node.run(OLD, OLD, FAKE_KILL=" up -d")
    fresh_node.run(OLD, "--recover", OLD)
    assert fresh_node.result == ("failed", "interrupted")
    assert fresh_node.run(OLD, OLD).returncode == 0


# ---------- db_guard.py 的节点选项 ----------


def _guard(app_dir: Path, environment: dict[str, str], *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 -- 列表参数，固定跑仓库里的脚本
        [sys.executable, "-c", (DEPLOY_DIR / "db_guard.py").read_text(encoding="utf-8"), *arguments],
        cwd=app_dir,
        env=environment,
        capture_output=True,
        text=True,
        timeout=TIMEOUT_SECONDS,
        check=False,
    )


@pytest.fixture
def guard_environment() -> dict[str, str]:
    """容器里节点模式的环境变量；没有 ``OWNER_*`` 与 ``DASHBOARD_PASSWORD``。"""
    return {
        "PATH": os.environ["PATH"],
        "NODE_MODE": "true",
        "SESSION_SECRET": secrets.token_hex(SECRET_BYTES),
        "SETUP_CODE_HASH": sha256(secrets.token_bytes(SECRET_BYTES)).hexdigest(),
        "PUBLIC_BASE_URL": "https://note.example.com",
        "WEB_HTTPS_ONLY": "true",
        "CLIENT_IP_HEADER": "X-Real-IP",
        "TRUSTED_PROXY_CIDRS": "172.30.250.2/32",
    }


def test_guard_accepts_node_without_owner(tmp_path: Path, guard_environment: dict[str, str]) -> None:
    completed = _guard(tmp_path, guard_environment, "check", "--node")
    assert completed.returncode == 0, completed.stderr
    without_option = _guard(tmp_path, guard_environment, "check")
    assert "OWNER_EMAIL" in without_option.stderr
    assert "DASHBOARD_PASSWORD" in without_option.stderr


@pytest.mark.parametrize(
    ("name", "value"), [("SETUP_CODE_HASH", ""), ("SETUP_CODE_HASH", "A" * 64), ("NODE_MODE", "false")]
)
def test_guard_rejects_incomplete_node(
    tmp_path: Path, guard_environment: dict[str, str], name: str, value: str
) -> None:
    completed = _guard(tmp_path, guard_environment | {name: value}, "check", "--node")
    assert completed.returncode == 3
    assert name in completed.stderr


def test_guard_keeps_protected_backup(tmp_path: Path, guard_environment: dict[str, str]) -> None:
    backups = tmp_path / "data/backups"
    backups.mkdir(parents=True)
    names = [f"auto-202612{day:02d}T000000Z-{OLD}.db" for day in range(1, 8)]
    for name in names:
        (backups / name).touch()
    with closing(sqlite3.connect(tmp_path / "data/note_cue.db")) as connection, connection:
        connection.execute("CREATE TABLE sample (value INTEGER)")
    latest = f"auto-20261220T000000Z-{NEW}.db"
    completed = _guard(tmp_path, guard_environment, "backup", latest, "--keep", names[0])
    assert completed.returncode == 0, completed.stderr
    assert {path.name for path in backups.iterdir()} == {names[0], *names[3:], latest}
