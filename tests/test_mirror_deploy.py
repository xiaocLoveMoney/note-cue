"""发布镜像站的部署文件：compose、仓库配置、systemd 单元、垃圾回收与安装脚本。

脚本以子进程在临时目录里真实运行，``docker``、``systemctl`` 等换成只记录参数的假命令；compose 用真的
``docker compose config`` 展开，它只解析文件，不需要 Docker 守护进程。不访问网络，不改动本机。
"""

import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import time
from configparser import ConfigParser
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import yaml

from note_cue_mirror import consts
from note_cue_mirror.config import load_config

ROOT = Path(__file__).parents[1]
MIRROR_DEPLOY = ROOT / "deploy" / "mirror"
COMPOSE_FILE = MIRROR_DEPLOY / "compose.mirror.yaml"
SCRIPTS = ("collect-garbage.sh", "setup.sh")
UNITS = tuple(f"note-cue-mirror-{name}.{kind}" for name in ("sync", "gc") for kind in ("service", "timer"))
DEPLOY_FILES = ("compose.mirror.yaml", "registry-pinned.yml", "registry-cache.yml")
TIMEOUT_SECONDS = 60
EXIT_USAGE = 2
UNBRACED_VARIABLE = re.compile(r"\$[A-Za-z0-9_]+[^\x00-\x7f]")
BARE_RETURN = re.compile(r"(^|[;{]|then|do)\s*return\s*(;|\}|$)")
CONTAINER = "note-cue-mirror-gc"

# 记录命令行；FAKE_FAIL 匹配到的命令返回 1，FAKE_HANG 匹配到的命令一直不结束
FAKE_COMMAND = r"""#!/usr/bin/env bash
line="$(basename "$0") $*"
echo "$line" >>"$FAKE_LOG"
if [[ -n "$FAKE_HANG" && "$line" =~ $FAKE_HANG ]]; then exec sleep 30; fi
if [[ -n "$FAKE_FAIL" && "$line" =~ $FAKE_FAIL ]]; then exit 1; fi
"""
FAKE_DOCKER = f"""{FAKE_COMMAND}
if [[ "$line" == "docker ps "* ]]; then echo "$FAKE_LEFTOVER"; fi
"""
FAKE_ID = f"""{FAKE_COMMAND}
case "$*" in
  -u) echo "$FAKE_UID" ;;
  "-nG note-cue-mirror") echo "$FAKE_GROUPS" ;;
  "-u note-cue-mirror") [[ -e "$FAKE_LOG.account" ]] ;;
esac
"""
FAKE_USERADD = f'{FAKE_COMMAND}\ntouch "$FAKE_LOG.account"\n'
# 去掉改属主的参数再真的执行，属主由日志核对
FAKE_INSTALL = f"""{FAKE_COMMAND}
arguments=()
while (($# > 0)); do
  case "$1" in
    -o | -g) shift 2 ;;
    *) arguments+=("$1"); shift ;;
  esac
done
exec /usr/bin/install "${{arguments[@]}}"
"""
FAKE_TMPFILES = (
    f'{FAKE_COMMAND}\nmkdir -p "$MIRROR_ROOT/run/note-cue-mirror" && touch "$MIRROR_ROOT/run/note-cue-mirror/lock"\n'
)
FAKE_PYTHON = f'#!/usr/bin/env bash\nexec "{sys.executable}" "$@"\n'

needs_compose = pytest.mark.skipif(shutil.which("docker") is None, reason="需要 docker compose 命令")


@dataclass
class Server:
    """临时目录里的「服务器」。"""

    base: Path

    @property
    def root(self) -> Path:
        """脚本眼里的根目录。"""
        return self.base / "root"

    @property
    def log(self) -> list[str]:
        """依次执行过的外部命令。"""
        path = self.base / "commands.log"
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

    @property
    def marker(self) -> Path:
        """垃圾回收的标记。"""
        return self.root / "var/lib/note-cue-mirror/gc-requested"

    def add_command(self, name: str, content: str = FAKE_COMMAND) -> None:
        path = self.base / "bin" / name
        path.write_text(content, encoding="utf-8")
        path.chmod(0o755)

    def clear_log(self) -> None:
        (self.base / "commands.log").unlink(missing_ok=True)

    def environment(self, **extra: str) -> dict[str, str]:
        return {
            "PATH": f"{self.base / 'bin'}:/usr/bin:/bin",
            "HOME": str(self.base),
            "MIRROR_ROOT": str(self.root),
            "FAKE_LOG": str(self.base / "commands.log"),
            "FAKE_FAIL": "",
            "FAKE_HANG": "",
            "FAKE_LEFTOVER": "",
            "FAKE_UID": "0",
            "FAKE_GROUPS": "note-cue-mirror",
            **extra,
        }

    def run(self, script: str, *arguments: str, **extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # noqa: S603 -- 列表参数，固定跑仓库里的脚本
            ["/bin/bash", str(MIRROR_DEPLOY / script), *arguments],
            env=self.environment(**extra),
            capture_output=True,
            text=True,
            timeout=TIMEOUT_SECONDS,
            check=False,
        )

    def compose_calls(self) -> list[str]:
        """compose 的子命令与参数，去掉开头固定的部分。"""
        prefix = (
            f"docker compose --env-file {self.root}/etc/note-cue-mirror/mirror.env"
            f" -f {self.root}/opt/note-cue-mirror/deploy/compose.mirror.yaml "
        )
        calls = [line for line in self.log if line.startswith("docker compose")]
        assert all(call.startswith(prefix) for call in calls)
        return [call.removeprefix(prefix) for call in calls]


@pytest.fixture
def server(tmp_path: Path) -> Server:
    """管理后台已部署、镜像站还没安装的服务器。"""
    result = Server(tmp_path)
    (tmp_path / "bin").mkdir()
    for name in ("systemctl", "flock", "apt-get", "skopeo", "ssh-keygen"):
        result.add_command(name)
    for name, content in {
        "docker": FAKE_DOCKER,
        "id": FAKE_ID,
        "useradd": FAKE_USERADD,
        "install": FAKE_INSTALL,
        "systemd-tmpfiles": FAKE_TMPFILES,
        "python3": FAKE_PYTHON,
    }.items():
        result.add_command(name, content)
    current = result.root / "opt/note-cue-hub/current"
    (current / "deploy/node").mkdir(parents=True)
    (current / "deploy/node/allowed_signers").write_text("# 占位\n", encoding="utf-8")
    (current / "src").symlink_to(ROOT / "src")
    for name in ("etc/systemd/system", "etc/tmpfiles.d", "opt/note-cue-mirror/releases", "var/lib"):
        (result.root / name).mkdir(parents=True)
    return result


def example_values() -> dict[str, str]:
    lines = (MIRROR_DEPLOY / "mirror.env.example").read_text(encoding="utf-8").splitlines()
    return dict(line.split("=", 1) for line in lines if line and not line.startswith("#"))


def read_unit(name: str) -> ConfigParser:
    parser = ConfigParser(strict=False, interpolation=None, comment_prefixes=("#",), delimiters=("=",))
    parser.optionxform = str  # type: ignore[assignment,method-assign]
    parser.read_string((MIRROR_DEPLOY / name).read_text(encoding="utf-8"))
    return parser


# ---------- 静态检查 ----------


def test_shell_scripts_pass_shellcheck() -> None:
    shellcheck = shutil.which("shellcheck")
    if shellcheck is None:
        pytest.skip("没有安装 shellcheck")
    completed = subprocess.run(  # noqa: S603 -- 列表参数，固定检查仓库里的脚本
        [shellcheck, "-x", *(f"deploy/mirror/{name}" for name in SCRIPTS)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=TIMEOUT_SECONDS,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout


@pytest.mark.parametrize("name", SCRIPTS)
def test_script_conventions(name: str) -> None:
    text = (MIRROR_DEPLOY / name).read_text(encoding="utf-8")
    assert "\nset -euo pipefail\n" in text
    assert UNBRACED_VARIABLE.findall(text) == []
    assert [line for line in text.splitlines() if BARE_RETURN.search(line)] == []
    assert (MIRROR_DEPLOY / name).stat().st_mode & stat.S_IXUSR, "systemd 直接执行它，要有执行权限"


def test_no_dangerous_commands_anywhere() -> None:
    """不全局清理，不停整个项目，不挂 Docker socket，回收不删没有标签的镜像。"""
    for path in MIRROR_DEPLOY.iterdir():
        text = path.read_text(encoding="utf-8")
        for forbidden in ("prune", "compose down", " down ", "docker.sock", "delete-untagged"):
            assert forbidden not in text, f"{path.name}: {forbidden}"


# ---------- compose 与仓库配置 ----------


def expand(tmp_path: Path, **values: str) -> dict[str, Any]:
    env_file = tmp_path / "mirror.env"
    env_file.write_text("".join(f"{name}={value}\n" for name, value in values.items()), encoding="utf-8")
    environment = {name: value for name, value in os.environ.items() if not name.startswith("MIRROR_")}
    result = subprocess.run(  # noqa: S603 -- 固定的命令，参数来自测试
        ["docker", "compose", "--env-file", str(env_file), "-f", str(COMPOSE_FILE), "config", "--format", "json"],  # noqa: S607
        env=environment,
        capture_output=True,
        text=True,
        timeout=TIMEOUT_SECONDS,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@needs_compose
def test_only_the_pinned_registry_is_published_on_loopback(tmp_path: Path) -> None:
    config = expand(tmp_path)
    services = config["services"]
    assert config["name"] == "note-cue-mirror"
    assert set(services) == {"registry-pinned", "registry-cache"}
    ports = services["registry-pinned"]["ports"]
    assert [(port["host_ip"], port["published"], port["target"]) for port in ports] == [("127.0.0.1", "5010", 5000)]
    assert "ports" not in services["registry-cache"]
    address = consts.DEFAULT_PINNED_IMAGE_PREFIX.partition("/")[0]
    assert address == f"{ports[0]['host_ip']}:{ports[0]['published']}"


@needs_compose
def test_registries_share_the_gateway_network(tmp_path: Path) -> None:
    config = expand(tmp_path)
    assert config["networks"]["mirror"]["name"] == "note-cue-mirror"
    assert config["networks"]["mirror"]["external"] is True
    for name, service in config["services"].items():
        assert service["networks"]["mirror"]["aliases"] == [name]
        assert service["restart"] == "unless-stopped"
        assert int(service["mem_limit"]) == 256 * 1024 * 1024
        assert service["logging"]["options"]["max-size"]
        assert service["image"].startswith("registry:3.1.5@sha256:")
        kind = name.removeprefix("registry-")
        assert {volume["target"]: Path(volume["source"]) for volume in service["volumes"]} == {
            "/etc/distribution/config.yml": MIRROR_DEPLOY / f"{name}.yml",
            "/var/lib/registry": MIRROR_DEPLOY.parent / "data" / kind,
        }


@needs_compose
@pytest.mark.parametrize(("values", "expected"), [({}, "24h"), ({"MIRROR_CACHE_TTL": "90m"}, "90m")])
def test_cache_ttl_comes_from_the_configuration(tmp_path: Path, values: dict[str, str], expected: str) -> None:
    services = expand(tmp_path, **values)["services"]
    assert services["registry-cache"]["environment"] == {"REGISTRY_PROXY_TTL": expected}
    assert not services["registry-pinned"].get("environment")


def test_registry_configuration() -> None:
    pinned, cache = (
        yaml.safe_load((MIRROR_DEPLOY / f"registry-{name}.yml").read_text(encoding="utf-8"))
        for name in ("pinned", "cache")
    )
    for config in (pinned, cache):
        assert config["storage"]["delete"] == {"enabled": True}
        assert "cache" not in config["storage"]
        assert config["http"]["addr"] == ":5000"
    assert "proxy" not in pinned
    assert cache["proxy"] == {"remoteurl": "https://ghcr.io", "ttl": "24h", "cachewritetimeout": "10m"}


def test_example_configuration_is_the_default() -> None:
    values = example_values()
    assert load_config(values) == load_config({})
    source = (ROOT / "src/note_cue_mirror/config.py").read_text(encoding="utf-8")
    assert set(values) == set(re.findall(r'"(MIRROR_[A-Z_]+)"', source))


# ---------- systemd 单元 ----------


def test_sync_timer_matches_the_constants() -> None:
    timer = read_unit("note-cue-mirror-sync.timer")["Timer"]
    assert timer["OnUnitInactiveSec"] == f"{consts.SYNC_INTERVAL_MINUTES}min"
    assert timer["RandomizedDelaySec"] == f"{consts.SYNC_JITTER_MINUTES}min"


def test_collection_runs_daily() -> None:
    timer = read_unit("note-cue-mirror-gc.timer")["Timer"]
    assert timer["OnCalendar"] == "*-*-* 04:30:00"
    assert "RandomizedDelaySec" in timer


def test_sync_service_is_unprivileged() -> None:
    text = (MIRROR_DEPLOY / "note-cue-mirror-sync.service").read_text(encoding="utf-8")
    service = read_unit("note-cue-mirror-sync.service")["Service"]
    assert service["User"] == "note-cue-mirror"
    assert "SupplementaryGroups" not in service
    assert service["NoNewPrivileges"] == "yes"
    assert service["ProtectSystem"] == "strict"
    assert service["ReadWritePaths"].split() == [str(consts.RELEASES_DIR), str(consts.STATE_DIR)]
    assert service["ExecStart"] == "/usr/bin/python3 -s -P -m note_cue_mirror sync"
    assert service["EnvironmentFile"] == "/etc/note-cue-mirror/mirror.env"
    assert "Environment=PYTHONPATH=/opt/note-cue-hub/current/src PYTHONDONTWRITEBYTECODE=1\n" in text
    assert service["SuccessExitStatus"] == str(consts.EXIT_BUSY)


def test_collection_service_runs_the_deployed_script() -> None:
    service = read_unit("note-cue-mirror-gc.service")["Service"]
    assert service["ExecStart"] == "/opt/note-cue-hub/current/deploy/mirror/collect-garbage.sh"
    assert "User" not in service
    assert service["KillMode"] == "mixed", "整组一起杀的话，重新启动仓库的命令也会被杀"


def test_lock_is_shared_through_tmpfiles() -> None:
    lines = (MIRROR_DEPLOY / "note-cue-mirror.tmpfiles.conf").read_text(encoding="utf-8").splitlines()
    assert [line.split() for line in lines if not line.startswith("#")] == [
        ["d", str(consts.LOCK_PATH.parent), "0750", "root", "note-cue-mirror", "-"],
        ["f", str(consts.LOCK_PATH), "0660", "root", "note-cue-mirror", "-"],
    ]


# ---------- 垃圾回收 ----------


@pytest.fixture
def installed(server: Server) -> Server:
    """已安装、并且请求过垃圾回收的服务器。"""
    assert server.run("setup.sh").returncode == 0
    server.marker.touch()
    server.clear_log()
    return server


GC_RUN = f"run --rm --no-deps --name {CONTAINER} registry-pinned garbage-collect /etc/distribution/config.yml"


def test_collection_without_marker_touches_nothing(installed: Server) -> None:
    installed.marker.unlink()
    result = installed.run("collect-garbage.sh")
    assert (result.returncode, installed.log) == (0, [])


def test_collection_stops_the_registry_first(installed: Server) -> None:
    result = installed.run("collect-garbage.sh")
    assert result.returncode == 0, result.stderr
    assert installed.compose_calls() == ["stop registry-pinned", GC_RUN, "start registry-pinned"]
    assert installed.log[0].startswith("flock "), "先取锁再动仓库"
    assert not installed.marker.exists()


def test_failed_collection_restarts_the_registry_and_keeps_the_marker(installed: Server) -> None:
    result = installed.run("collect-garbage.sh", FAKE_FAIL="garbage-collect")
    assert result.returncode == 1
    assert installed.compose_calls()[-1] == "start registry-pinned"
    assert installed.marker.exists()


def test_failed_stop_still_starts_the_registry(installed: Server) -> None:
    result = installed.run("collect-garbage.sh", FAKE_FAIL="stop registry-pinned")
    assert result.returncode == 1
    assert installed.compose_calls() == ["stop registry-pinned", "start registry-pinned"]
    assert installed.marker.exists()


def test_failed_restart_is_a_failure(installed: Server) -> None:
    result = installed.run("collect-garbage.sh", FAKE_FAIL="start registry-pinned")
    assert result.returncode == 1
    assert "没能重新启动" in result.stderr


def test_collection_waits_for_the_sync(installed: Server) -> None:
    result = installed.run("collect-garbage.sh", FAKE_FAIL="^flock")
    assert result.returncode == consts.EXIT_BUSY
    assert installed.compose_calls() == []
    assert installed.marker.exists()


def test_leftover_container_is_removed_first(installed: Server) -> None:
    result = installed.run("collect-garbage.sh", FAKE_LEFTOVER="abc")
    assert result.returncode == 0, result.stderr
    removals = [number for number, line in enumerate(installed.log) if line == f"docker rm --force {CONTAINER}"]
    stop = next(number for number, line in enumerate(installed.log) if line.endswith("stop registry-pinned"))
    assert removals[0] < stop


def test_interrupted_collection_restarts_the_registry(installed: Server) -> None:
    """单元超时时 systemd 只给脚本本身发信号；脚本不能等回收结束，要立即清理并重新启动仓库。"""
    process = subprocess.Popen(  # noqa: S603 -- 列表参数，固定跑仓库里的脚本
        ["/bin/bash", str(MIRROR_DEPLOY / "collect-garbage.sh")],
        env=installed.environment(FAKE_HANG="garbage-collect", FAKE_LEFTOVER="abc"),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + TIMEOUT_SECONDS
        while not any("garbage-collect" in line for line in installed.log):
            assert time.monotonic() < deadline
            time.sleep(0.05)
        process.send_signal(signal.SIGTERM)
        assert process.wait(timeout=10) == 1
    finally:
        os.killpg(process.pid, signal.SIGKILL)
    assert installed.log[-2] == f"docker rm --force {CONTAINER}"
    assert installed.compose_calls()[-1] == "start registry-pinned"
    assert installed.marker.exists()


# ---------- 安装脚本 ----------


def snapshot(root: Path) -> dict[str, bytes]:
    return {str(path.relative_to(root)): path.read_bytes() for path in root.rglob("*") if path.is_file()}


def test_setup_installs_everything(server: Server) -> None:
    result = server.run("setup.sh")
    assert result.returncode == 0, result.stderr
    mirror = server.root / "opt/note-cue-mirror"
    for name in DEPLOY_FILES:
        assert (mirror / "deploy" / name).read_bytes() == (MIRROR_DEPLOY / name).read_bytes()
    for name in UNITS:
        assert (server.root / "etc/systemd/system" / name).read_bytes() == (MIRROR_DEPLOY / name).read_bytes()
    for name in ("pinned", "cache"):
        assert (mirror / "data" / name).stat().st_mode & 0o777 == 0o700
    assert (server.root / "var/lib/note-cue-mirror").stat().st_mode & 0o777 == 0o750
    assert f"install -d -o note-cue-mirror -g note-cue-mirror -m 0755 {mirror}/releases" in server.log
    assert (server.root / "etc/note-cue-mirror/mirror.env").read_text(encoding="utf-8") == (
        MIRROR_DEPLOY / "mirror.env.example"
    ).read_text(encoding="utf-8")
    assert server.compose_calls() == ["up --detach --force-recreate --wait --wait-timeout 300"]
    timers = "note-cue-mirror-sync.timer note-cue-mirror-gc.timer"
    assert [line for line in server.log if line.startswith("systemctl")] == [
        "systemctl daemon-reload",
        f"systemctl enable {timers}",
        f"systemctl restart {timers}",
    ]
    (useradd,) = [line for line in server.log if line.startswith("useradd")]
    assert "--system" in useradd
    assert "--shell /usr/sbin/nologin" in useradd
    assert "--groups" not in useradd


def test_second_setup_changes_nothing(server: Server) -> None:
    server.run("setup.sh")
    config = server.root / "etc/note-cue-mirror/mirror.env"
    config.write_text("# 自己改过\nMIRROR_HISTORY_VERSIONS=5\n", encoding="utf-8")
    before = snapshot(server.root)
    server.clear_log()
    result = server.run("setup.sh")
    assert result.returncode == 0, result.stderr
    assert snapshot(server.root) == before
    assert not [line for line in server.log if line.startswith(("useradd", "apt-get"))]


def test_changed_file_is_updated(server: Server) -> None:
    server.run("setup.sh")
    unit = server.root / "etc/systemd/system/note-cue-mirror-sync.timer"
    unit.write_text("旧内容\n", encoding="utf-8")
    assert server.run("setup.sh").returncode == 0
    assert unit.read_bytes() == (MIRROR_DEPLOY / unit.name).read_bytes()


def test_skopeo_is_installed_when_missing(server: Server) -> None:
    if shutil.which("skopeo", path="/usr/bin:/bin"):
        pytest.skip("本机的系统目录里已有 skopeo")
    (server.base / "bin/skopeo").unlink()
    assert server.run("setup.sh").returncode == 0
    assert [line for line in server.log if line.startswith("apt-get")] == [
        "apt-get update",
        "apt-get install --yes --no-install-recommends skopeo",
    ]


@pytest.mark.parametrize(
    ("line", "name"),
    [
        ("MIRROR_CACHE_TTL=24", "MIRROR_CACHE_TTL"),
        ("MIRROR_HISTORY_VERSIONS=21", "MIRROR_HISTORY_VERSIONS"),
        ("MIRROR_PINNED_IMAGE_PREFIX=0.0.0.0:5010/a", "MIRROR_PINNED_IMAGE_PREFIX"),
    ],
)
def test_invalid_configuration_stops_before_starting(server: Server, line: str, name: str) -> None:
    config = server.root / "etc/note-cue-mirror/mirror.env"
    config.parent.mkdir()
    config.write_text(line, encoding="utf-8")
    result = server.run("setup.sh")
    assert result.returncode == 1
    assert name in result.stderr
    assert server.compose_calls() == []


def test_missing_network_points_to_the_other_script(server: Server) -> None:
    result = server.run("setup.sh", FAKE_FAIL="network inspect")
    assert result.returncode == 1
    assert "setup-server.sh" in result.stderr
    assert not (server.root / "etc/note-cue-mirror").exists()


def test_missing_hub_deployment_is_reported(server: Server) -> None:
    (server.root / "opt/note-cue-hub/current/src").unlink()
    result = server.run("setup.sh")
    assert result.returncode == 1
    assert "管理后台" in result.stderr


@pytest.mark.parametrize("group", ["docker", "sudo"])
def test_privileged_account_is_refused(server: Server, group: str) -> None:
    result = server.run("setup.sh", FAKE_GROUPS=f"note-cue-mirror {group}")
    assert result.returncode == 1
    assert server.compose_calls() == []


def test_setup_needs_root_and_no_arguments(server: Server) -> None:
    assert server.run("setup.sh", FAKE_UID="1000").returncode == 1
    assert server.run("setup.sh", "extra").returncode == EXIT_USAGE
    assert not (server.root / "etc/note-cue-mirror").exists()


@pytest.mark.parametrize("command", ["^docker compose.* up ", "^flock", "^systemctl enable", "^systemd-tmpfiles"])
def test_failed_step_fails_the_setup(server: Server, command: str) -> None:
    result = server.run("setup.sh", FAKE_FAIL=command)
    assert result.returncode == 1
    assert "失败：" in result.stderr
    assert "已就绪" not in result.stdout
