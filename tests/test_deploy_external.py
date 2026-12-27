"""外部入口（``DEPLOY_EXTERNAL_PROXY``）：节点前面用本机已有的反向代理，不用自带的 Caddy。

以子进程跑真实的部署脚本，``docker`` 与 ``curl`` 换成假命令，做法与 ``test_deploy_node.py`` 相同；compose 文件另用真的
``docker compose config`` 解析。
"""

import json
import os
import shutil
import signal
import subprocess
from pathlib import Path
from typing import Any

import pytest

from tests.test_deploy_node import (
    DEPLOY_DIR,
    NEW,
    NEW_SCHEMA,
    OLD,
    OLD_ROWS,
    OLD_SCHEMA,
    ROOT,
    SLOTS_FILE,
    TIMEOUT_SECONDS,
    Node,
    _copy,
    _prepare,
)

EXTERNAL_FILE = "deploy/compose.external.yaml"
NODE_FILE = "deploy/compose.node.yaml"
SERVER_FILE = "deploy/compose.deploy.yaml"
SLOT_SERVICES = {"slot1-llbot", "slot1-egress", "slot2-llbot", "slot2-egress"}
PROXY_VARIABLES = ("CLIENT_IP_HEADER", "TRUSTED_PROXY_CIDRS")
HOST_URL = "http://127.0.0.1:8000/login"
KILL_STEPS = ["stop app", "alembic upgrade", " up -d", "exec -T app"]
FAKE_CURL = '#!/bin/sh\nfor url; do :; done\necho "$url" >>"$FAKE_STATE/curl"\nprintf 200\n'


def _use_external(node: Node) -> None:
    node.variables |= {"DEPLOY_PUBLIC": "false", "DEPLOY_EXTERNAL_PROXY": "true", "WEB_HTTPS_ONLY": "true"}


@pytest.fixture(scope="module")
def fresh_template(tmp_path_factory: pytest.TempPathFactory) -> Node:
    node = _prepare(tmp_path_factory.mktemp("fresh"))
    curl = node.base / "bin/curl"
    curl.write_text(FAKE_CURL, encoding="utf-8")
    curl.chmod(0o755)
    _use_external(node)
    return node


@pytest.fixture(scope="module")
def node_template(fresh_template: Node, tmp_path_factory: pytest.TempPathFactory) -> Node:
    node = _copy(fresh_template, tmp_path_factory.mktemp("installed"))
    completed = node.run(OLD, OLD)
    assert completed.returncode == 0, completed.stderr
    (node.root / "data/note_cue.db").write_text(f"{OLD_SCHEMA}\n{OLD_ROWS}", encoding="utf-8")
    return node


@pytest.fixture
def fresh_node(fresh_template: Node, tmp_path: Path) -> Node:
    """用外部入口、还没有部署过的节点。"""
    return _copy(fresh_template, tmp_path)


@pytest.fixture
def node(node_template: Node, tmp_path: Path) -> Node:
    """用外部入口、旧版本已经装好的节点。"""
    return _copy(node_template, tmp_path)


def _tree(root: Path) -> dict[str, bytes | None]:
    """目录里的全部路径与文件内容。"""
    return {str(path.relative_to(root)): path.read_bytes() if path.is_file() else None for path in root.rglob("*")}


def _compose_files(node: Node) -> list[str]:
    plan = node.run(NEW, "--dry-run", NEW)
    assert plan.returncode == 0, plan.stderr
    assert "external=true" in plan.stdout.splitlines()
    compose = next(line for line in plan.stdout.splitlines() if line.startswith("compose="))
    return compose.removeprefix("compose=").split()[1:]


def _expand(directory: Path, arguments: list[str]) -> dict[str, Any]:
    """用真的 ``docker compose config`` 解析。"""
    docker = shutil.which("docker")
    if docker is None:
        pytest.skip("没有安装 docker")
    completed = subprocess.run(  # noqa: S603 -- 列表参数，由部署脚本或测试自己组出
        [docker, *arguments, "config", "--format", "json"],
        cwd=directory,
        env={"PATH": os.environ["PATH"], "HOME": os.environ["HOME"], "NOTE_CUE_TAG": NEW},
        capture_output=True,
        text=True,
        timeout=TIMEOUT_SECONDS,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout)


# ---------- compose 文件 ----------


def test_real_compose_expands(node: Node) -> None:
    """启用的只有 app 与槽位；端口只绑本机；来源地址与网段和服务器部署的一致。"""
    document = _expand(node.root, _compose_files(node))
    assert set(document["services"]) == {"app"} | SLOT_SERVICES
    app = document["services"]["app"]
    (port,) = app["ports"]
    assert (port["host_ip"], port["published"], port["target"]) == ("127.0.0.1", "8000", 8000)
    assert app["environment"]["WEB_HTTPS_ONLY"] == "true"
    assert app["environment"]["NODE_MODE"] == "true"
    assert app["environment"]["CLIENT_IP_HEADER"] == "EO-Connecting-IP"
    assert app["environment"]["TRUSTED_PROXY_CIDRS"] == "172.29.254.1/32"
    (network,) = document["networks"]["default"]["ipam"]["config"]
    assert network == {"subnet": "172.29.254.0/24", "gateway": "172.29.254.1"}

    release = f"releases/{NEW}"
    server_files = ["-f", f"{release}/compose.yaml", "-f", f"{release}/{SERVER_FILE}"]
    server = _expand(node.root, ["compose", "--project-directory", ".", *server_files, "--profile", "llbot"])
    server_app = server["services"]["app"]
    assert {name: app["environment"][name] for name in PROXY_VARIABLES} == {
        name: server_app["environment"][name] for name in PROXY_VARIABLES
    }
    assert app["ports"] == server_app["ports"]
    assert document["networks"]["default"]["ipam"] == server["networks"]["default"]["ipam"]


def test_external_file_comes_after_node_file(node: Node) -> None:
    files = [argument for argument in _compose_files(node) if argument.endswith(".yaml")]
    release = f"releases/{NEW}"
    assert files == [f"{release}/compose.yaml", f"{release}/{NODE_FILE}", f"{release}/{EXTERNAL_FILE}", SLOTS_FILE]


def _run_compose_wrapper(node: Node) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 -- 列表参数，固定跑仓库里的脚本
        ["/bin/bash", str(node.root / "deploy/compose.sh"), "ps"],
        env={"PATH": f"{node.base}/bin:/usr/bin:/bin", "FAKE_STATE": str(node.base / "fake")},
        capture_output=True,
        text=True,
        timeout=TIMEOUT_SECONDS,
        check=False,
    )


def test_compose_wrapper_uses_external_file(node: Node) -> None:
    completed = _run_compose_wrapper(node)
    assert completed.returncode == 0, completed.stderr
    assert f"-f ./{NODE_FILE} -f ./{EXTERNAL_FILE} -f {SLOTS_FILE}" in node.log[-1]
    (node.root / EXTERNAL_FILE).unlink()
    completed = _run_compose_wrapper(node)
    assert completed.returncode == 1
    assert EXTERNAL_FILE in completed.stderr
    assert not node.log[-1].endswith(" ps")


def test_compose_wrapper_refuses_two_entrances(node: Node) -> None:
    """两个都开时 Caddy 被停用、应用端口也不发布，手工运行 ``compose.sh`` 同样要拒绝。"""
    with (node.root / ".env").open("a", encoding="utf-8") as env_file:
        env_file.write("DEPLOY_PUBLIC=true\n")
    before = [line for line in node.log if " compose " in line]
    completed = _run_compose_wrapper(node)
    assert completed.returncode == 1
    assert "DEPLOY_PUBLIC 与 DEPLOY_EXTERNAL_PROXY 只能开一个" in completed.stderr
    assert [line for line in node.log if " compose " in line] == before


# ---------- 配置 ----------


@pytest.mark.parametrize(
    ("public", "external", "message"),
    [
        ("true", "false", ""),
        ("false", "true", ""),
        ("false", "false", "DEPLOY_PUBLIC=true"),
        ("true", "true", "DEPLOY_PUBLIC 与 DEPLOY_EXTERNAL_PROXY 只能开一个"),
        ("false", "yes", "DEPLOY_EXTERNAL_PROXY 只能是 true 或 false"),
    ],
)
def test_exactly_one_entrance(node: Node, public: str, external: str, message: str) -> None:
    node.variables |= {"DEPLOY_PUBLIC": public, "DEPLOY_EXTERNAL_PROXY": external}
    completed = node.run(NEW, "--dry-run", NEW)
    assert completed.returncode == (1 if message else 0), completed.stderr
    assert message in completed.stderr
    if not message:
        assert f"public={public}\nexternal={external}\n" in completed.stdout


@pytest.mark.parametrize("name", ["NOTE_CUE_DOMAIN", "WEB_HTTPS_ONLY"])
def test_required_variables(node: Node, name: str) -> None:
    del node.variables[name]
    completed = node.run(NEW, NEW)
    assert completed.returncode == 1
    assert f"缺少：{name}。" in completed.stderr
    assert node.log == []


def test_server_mode_refuses_external_entrance(node: Node) -> None:
    (node.root / ".env").write_text("DEPLOY_EXTERNAL_PROXY=true\n", encoding="utf-8")
    shutil.copy(ROOT / "Dockerfile", node.root / "releases" / NEW)
    completed = subprocess.run(  # noqa: S603 -- 列表参数，固定跑仓库里的脚本
        ["/bin/bash", str(DEPLOY_DIR / "deploy.sh"), "--dry-run", NEW],
        env={"PATH": "/usr/bin:/bin", "DEPLOY_DIR": str(node.root)},
        capture_output=True,
        text=True,
        timeout=TIMEOUT_SECONDS,
        check=False,
    )
    assert completed.returncode == 1
    assert "DEPLOY_EXTERNAL_PROXY 只用于节点" in completed.stderr


def test_missing_external_file_is_not_skipped(node: Node) -> None:
    (node.root / "releases" / NEW / EXTERNAL_FILE).unlink()
    completed = node.run(NEW, NEW)
    assert completed.returncode == 1
    assert EXTERNAL_FILE in completed.stderr
    assert node.result == ("failed", "internal")
    assert not any(" compose " in line or " pull " in line for line in node.log)
    node.assert_running(OLD, OLD_SCHEMA)


# ---------- 部署、回退、中断恢复 ----------


def test_install_does_not_pull_caddy(fresh_node: Node) -> None:
    completed = fresh_node.run(OLD, OLD)
    assert completed.returncode == 0, completed.stderr
    pulled = {line.split()[-1].rpartition("/")[2].partition("@")[0] for line in fresh_node.log if " pull " in line}
    assert pulled == {"note-cue", "llbot-slot", "proxy-slot"}
    assert (fresh_node.base / "fake/curl").read_text(encoding="utf-8").splitlines() == [HOST_URL]
    assert (fresh_node.root / EXTERNAL_FILE).exists()


@pytest.mark.parametrize(
    ("extra", "code"),
    [
        ({"FAKE_FAIL": "alembic"}, "migrate_failed"),
        ({"FAKE_FAIL": r"^\[a\] .* up -d"}, "start_failed"),
        ({"FAKE_UNHEALTHY": NEW}, "health_failed"),
    ],
)
def test_failed_update_returns_to_previous_external_version(node: Node, extra: dict[str, str], code: str) -> None:
    before = node.database
    with (node.root / EXTERNAL_FILE).open("a", encoding="utf-8") as external:
        external.write(f"# {OLD}\n")
    assert node.run(NEW, NEW, **extra).returncode == 1
    assert node.result == ("rolled_back", code)
    node.assert_running(OLD, OLD_SCHEMA)
    assert node.database == before
    assert (node.root / EXTERNAL_FILE).read_text(encoding="utf-8").endswith(f"# {OLD}\n")
    started = [line for line in node.log if " up -d" in line]
    assert started[-1].startswith("[b]")
    assert EXTERNAL_FILE in started[-1]
    node.assert_clean()


@pytest.mark.parametrize("is_after", ["false", "true"], ids=["before", "after"])
@pytest.mark.parametrize("step", KILL_STEPS)
def test_killed_update_recovers(node: Node, step: str, is_after: str) -> None:
    killed = node.run(NEW, NEW, FAKE_KILL=rf"^\[a\] .*{step}", FAKE_KILL_AFTER=is_after)
    assert killed.returncode == -signal.SIGKILL
    completed = node.run(NEW, "--recover", NEW)
    has_new_container = step == "exec -T app" or (step == " up -d" and is_after == "true")
    if has_new_container:
        assert (completed.returncode, node.result) == (0, ("succeeded", ""))
        node.assert_running(NEW, NEW_SCHEMA)
    else:
        assert (completed.returncode, node.result) == (1, ("rolled_back", "interrupted"))
        node.assert_running(OLD, OLD_SCHEMA)
    assert OLD_ROWS in node.database
    node.assert_clean()


def test_rollback_to_version_without_external_file_keeps_current(node: Node) -> None:
    """启动时才发现缺文件，也要走完回退并写结果，不能中途退出。"""
    assert node.run(NEW, NEW).returncode == 0
    (node.root / "releases" / OLD / EXTERNAL_FILE).unlink()
    assert node.run(NEW, "--rollback").returncode == 1
    assert node.result == ("rolled_back", "start_failed")
    node.assert_running(NEW, NEW_SCHEMA)


# ---------- 不是节点方式部署的旧版本 ----------


def _make_legacy(node: Node, services: str) -> None:
    """换成单用户版在服务器上的样子：有 ``compose.deploy.yaml``，没有节点文件，容器还在。"""
    release = ROOT / "deploy"
    shutil.rmtree(node.root / "deploy")
    (node.root / "deploy").mkdir()
    shutil.copy(release / "compose.deploy.yaml", node.root / SERVER_FILE)
    shutil.copy(ROOT / "compose.yaml", node.root)
    (node.root / "data/note_cue.db").write_text(f"{OLD_SCHEMA}\n{OLD_ROWS}", encoding="utf-8")
    node.variables.pop("SLOT_MANIFEST_PATH")
    (node.root / ".env").write_text("", encoding="utf-8")
    names = services.split()
    if "app" in names:
        (node.base / "fake/app").write_text(f"note-cue:{OLD}", encoding="utf-8")
    others = [name for name in names if name != "app"]
    (node.base / "fake/services").write_text("\n".join(others), encoding="utf-8")


@pytest.mark.parametrize("is_external", [True, False], ids=["external", "caddy"])
@pytest.mark.parametrize("services", ["app llbot", "app", "llbot"])
def test_legacy_deployment_is_refused_untouched(fresh_node: Node, services: str, is_external: bool) -> None:
    """直接覆盖旧部署的话，新版本起不来时回不去：回退会删掉节点文件，compose 报错，网站停住。"""
    if not is_external:
        fresh_node.variables |= {"DEPLOY_PUBLIC": "true", "DEPLOY_EXTERNAL_PROXY": "false"}
    _make_legacy(fresh_node, services)
    before = _tree(fresh_node.root)
    completed = fresh_node.run(NEW, NEW, FAKE_UNHEALTHY=NEW)
    assert completed.returncode == 1
    assert "这台服务器上有不是节点方式部署的 note-cue，请用 note-cue-node adopt 接管" in completed.stderr
    assert fresh_node.result == ("failed", "internal")
    (listing,) = fresh_node.log
    assert " ps --all " in listing
    assert "label=com.docker.compose.project=note-cue " in listing
    assert "label=com.docker.compose.oneoff=False" in listing
    assert fresh_node.app == (OLD if "app" in services.split() else "")
    # .env 由测试在每次运行前重写
    assert _tree(fresh_node.root) | {".env": b""} == before


def test_unreadable_container_list_stops_the_deploy(fresh_node: Node) -> None:
    assert fresh_node.run(NEW, NEW, FAKE_FAIL=r"\] ps ").returncode == 1
    assert fresh_node.result == ("failed", "internal")
    assert len(fresh_node.log) == 1
