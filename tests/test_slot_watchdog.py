"""宿主机看门狗 ``deploy/slot_watchdog.py``：重启判断、组出的命令行、清单校验。docker 命令全部用假执行器代替。"""

import importlib
import json
import os
import secrets
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

DEPLOY_DIR = Path(__file__).parents[1] / "deploy"
sys.path.insert(0, str(DEPLOY_DIR))
gen_slots = importlib.import_module("gen_slots")
slot_watchdog = importlib.import_module("slot_watchdog")

Action = slot_watchdog.Action
EARLY = "2026-12-22T02:16:23.6Z"
LATE = "2026-12-22T02:16:23.641796677Z"
COMPOSE = ["docker", "compose", "-f", "compose.yaml", "-f", "deploy/compose.slots.yaml"]
RESTART_SLOT1 = [*COMPOSE, "restart", "slot1-llbot"]


def _raw_state(
    started_at: str = EARLY, *, running: bool = True, health: str | None = "healthy", error: str = ""
) -> dict[str, Any]:
    """``docker inspect`` 里 ``State`` 的形状。"""
    state: dict[str, Any] = {"StartedAt": started_at, "Running": running, "Error": error}
    return state if health is None else {**state, "Health": {"Status": health}}


class FakeDocker:
    """按服务名给出容器状态，记录收到的每条命令；``failing`` 里的服务重启时报错。"""

    def __init__(self, states: dict[str, dict[str, Any]], failing: Sequence[str] = ()) -> None:
        self.states = states
        self.failing = failing
        self.commands: list[list[str]] = []

    def __call__(self, command: Sequence[str], cwd: Path, timeout: int) -> str:
        self.commands.append(list(command))
        if "ps" in command:
            return "\n".join(f"id-{name}" for name in command if name in self.states)
        if command[:2] == ["docker", "inspect"]:
            return json.dumps([self._container(container_id.removeprefix("id-")) for container_id in command[2:]])
        if command[-1] in self.failing:
            raise slot_watchdog.WatchdogError("restart failed")
        return ""

    def _container(self, service: str) -> dict[str, Any]:
        return {"Config": {"Labels": {slot_watchdog.SERVICE_LABEL: service}}, "State": self.states[service]}

    @property
    def restarts(self) -> list[list[str]]:
        return [command for command in self.commands if "restart" in command]


@pytest.fixture
def project_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """已生成两个槽位的部署目录。"""
    monkeypatch.chdir(tmp_path)
    assert gen_slots.main(["--count", "2"]) == gen_slots.EXIT_OK
    return tmp_path


def _run(project_dir: Path, docker: FakeDocker, *arguments: str) -> int:
    return slot_watchdog.main(["--project-dir", str(project_dir), *arguments], docker)


@pytest.mark.parametrize(
    ("llbot", "egress", "expected"),
    [
        (_raw_state(EARLY), _raw_state(LATE), Action.RESTART),
        (_raw_state(EARLY), _raw_state(LATE, running=False), Action.RESTART),
        (_raw_state(EARLY), None, Action.RESTART),
        (_raw_state(LATE, running=False, error="cannot join network"), _raw_state(EARLY), Action.RESTART),
        # 防火墙还没就位，这时启动 LLBot 可能直接出网
        (_raw_state(EARLY), _raw_state(LATE, health="starting"), Action.WAIT),
        (_raw_state(EARLY), _raw_state(LATE, health="unhealthy"), Action.WAIT),
        (_raw_state(EARLY), _raw_state(LATE, health=None), Action.WAIT),
        (_raw_state(LATE), _raw_state(EARLY), Action.NONE),
        (_raw_state(EARLY), _raw_state(EARLY), Action.NONE),
        (_raw_state(LATE), _raw_state(EARLY, health="unhealthy"), Action.NONE),
        # 人工停掉的 LLBot 不拉起
        (_raw_state(EARLY, running=False), _raw_state(LATE), Action.NONE),
        (_raw_state(EARLY, running=False), None, Action.NONE),
        (None, _raw_state(LATE), Action.NONE),
        (None, None, Action.NONE),
    ],
)
def test_decide(llbot: dict[str, Any] | None, egress: dict[str, Any] | None, expected: Any) -> None:
    states = [state if state is None else slot_watchdog._parse_state(state) for state in (llbot, egress)]
    assert slot_watchdog.decide(*states) is expected


def test_started_at_compares_trimmed_fractions() -> None:
    ordered = ["2026-12-22T02:16:23Z", "2026-12-22T02:16:23.06Z", EARLY, LATE, "2026-12-22T02:16:24Z"]
    parsed = [slot_watchdog.parse_started_at(raw) for raw in ordered]
    assert parsed == sorted(parsed) and len(set(parsed)) == len(parsed)
    with pytest.raises(slot_watchdog.WatchdogError):
        slot_watchdog.parse_started_at("2026-12-22T02:16:23+08:00")


def test_restarts_only_the_stale_slot(project_dir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    docker = FakeDocker(
        {
            "slot1-llbot": _raw_state(EARLY),
            "slot1-egress": _raw_state(LATE),
            "slot2-llbot": _raw_state(LATE),
            "slot2-egress": _raw_state(EARLY),
        }
    )
    assert _run(project_dir, docker) == slot_watchdog.EXIT_OK
    assert docker.commands[0] == [
        *COMPOSE, "ps", "--all", "--quiet", "slot1-llbot", "slot1-egress", "slot2-llbot", "slot2-egress",
    ]  # fmt: skip
    assert docker.restarts == [RESTART_SLOT1]
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1 and lines[0].endswith(" restarted slot1-llbot")


def test_dry_run_prints_command_without_restarting(project_dir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    docker = FakeDocker({"slot1-llbot": _raw_state(EARLY), "slot1-egress": _raw_state(LATE)})
    arguments = ["--dry-run", "--compose-file", "base file.yaml", "--compose-file", "slots.yaml"]
    assert _run(project_dir, docker, *arguments) == slot_watchdog.EXIT_OK
    assert docker.restarts == []
    # 含空格的文件名仍是一个参数，说明命令是列表而不是拼出来的字符串
    assert docker.commands[0][:6] == ["docker", "compose", "-f", "base file.yaml", "-f", "slots.yaml"]
    assert "docker compose -f 'base file.yaml' -f slots.yaml restart slot1-llbot" in capsys.readouterr().out


def test_one_failure_does_not_stop_other_slots(project_dir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    states = {name: _raw_state(EARLY) for name in ("slot1-llbot", "slot2-llbot")}
    states |= {name: _raw_state(LATE) for name in ("slot1-egress", "slot2-egress")}
    docker = FakeDocker(states, failing=["slot1-llbot"])
    assert _run(project_dir, docker) == slot_watchdog.EXIT_RESTART_FAILED
    assert [command[-1] for command in docker.restarts] == ["slot1-llbot", "slot2-llbot"]
    output = capsys.readouterr().out
    assert "restart-failed slot1-llbot" in output and "restarted slot2-llbot" in output


def test_slots_without_sidecar_are_not_queried(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    gen_slots.main(["--count", "2", "--no-egress"])
    docker = FakeDocker({})
    assert _run(tmp_path, docker) == slot_watchdog.EXIT_OK
    # 不带服务名的 compose ps 会列出整个项目，所以一条命令都不能发
    assert docker.commands == []


def test_duplicate_containers_abort_the_round(project_dir: Path) -> None:
    docker = FakeDocker({"slot1-llbot": _raw_state(EARLY), "slot1-egress": _raw_state(LATE)})

    def _runner(command: Sequence[str], cwd: Path, timeout: int) -> str:
        output = docker(command, cwd, timeout)
        return f"{output}\nid-slot1-egress" if "ps" in command else output

    assert slot_watchdog.main(["--project-dir", str(project_dir)], _runner) == slot_watchdog.EXIT_ERROR
    assert docker.restarts == []


@pytest.mark.parametrize(
    "change",
    [
        {"service": "note-cue-llbot-1"},
        {"service": "llbot"},
        {"service": "slot2-llbot"},
        {"id": 0, "service": "slot0-llbot"},
        {"id": True},
        {"id": gen_slots.MAX_SLOT_ID + 1},
    ],
)
def test_manifest_cannot_name_other_containers(project_dir: Path, change: dict[str, Any]) -> None:
    path = project_dir / gen_slots.DEFAULT_MANIFEST
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest["slots"][0] |= change
    path.write_text(json.dumps(manifest), encoding="utf-8")
    docker = FakeDocker({})
    assert _run(project_dir, docker) == slot_watchdog.EXIT_ERROR
    assert docker.commands == []


def test_repeated_slot_rejects_the_whole_manifest(project_dir: Path) -> None:
    """重复的编号会让同一个容器在一轮里被反复重启。"""
    path = project_dir / gen_slots.DEFAULT_MANIFEST
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest["slots"].append(manifest["slots"][0])
    path.write_text(json.dumps(manifest), encoding="utf-8")
    docker = FakeDocker({"slot1-llbot": _raw_state(EARLY), "slot1-egress": _raw_state(LATE)})
    assert _run(project_dir, docker) == slot_watchdog.EXIT_ERROR
    assert docker.commands == []


def test_too_many_entries_are_refused_before_parsing(project_dir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = project_dir / gen_slots.DEFAULT_MANIFEST
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest["slots"] = [{}] * (gen_slots.MAX_SLOT_ID + 1)
    path.write_text(json.dumps(manifest), encoding="utf-8")
    assert _run(project_dir, FakeDocker({})) == slot_watchdog.EXIT_ERROR
    assert "太多" in capsys.readouterr().err


def test_node_unit_has_a_start_timeout() -> None:
    """oneshot 单元默认没有启动时限，卡住之后定时器不会再触发。"""
    unit = (DEPLOY_DIR / "node" / "note-cue-slot-watchdog.service").read_text(encoding="utf-8")
    assert any(line.startswith("TimeoutStartSec=") for line in unit.splitlines())


@pytest.mark.parametrize("content", [None, "not json", "[]", '{"version": 2, "slots": []}', '{"version": 1}'])
def test_broken_manifest_is_an_error(tmp_path: Path, content: str | None) -> None:
    if content is not None:
        (tmp_path / "slots.json").write_text(content, encoding="utf-8")
    docker = FakeDocker({})
    assert _run(tmp_path, docker, "--manifest", "slots.json") == slot_watchdog.EXIT_ERROR
    assert docker.commands == []


@pytest.mark.parametrize("kind", ["pipe", "link", "large", "nested"])
def test_manifest_replaced_by_the_container(project_dir: Path, kind: str) -> None:
    """清单在容器能写的目录里：不等待管道、不跟随链接、不读进太大的文件。"""
    path = project_dir / gen_slots.DEFAULT_MANIFEST
    content = path.read_bytes()
    path.unlink()
    if kind == "pipe":
        os.mkfifo(path)
    elif kind == "link":
        (project_dir / "copy.json").write_bytes(content)
        path.symlink_to(project_dir / "copy.json")
    elif kind == "large":
        path.write_bytes(content + b" " * gen_slots.MAX_GENERATED_BYTES)
    else:
        path.write_bytes(b"[" * 100_000)
    docker = FakeDocker({})
    assert _run(project_dir, docker) == slot_watchdog.EXIT_ERROR
    assert docker.commands == []


def test_command_failure_does_not_leak_stderr(tmp_path: Path) -> None:
    leaked = secrets.token_hex()
    script = "import os, sys; sys.stderr.write(os.environ['HOME']); sys.exit(3)"
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("HOME", leaked)
        with pytest.raises(slot_watchdog.WatchdogError) as caught:
            slot_watchdog.run_command([sys.executable, "-c", script], tmp_path, slot_watchdog.QUERY_TIMEOUT_SECONDS)
    assert leaked not in str(caught.value) and "3" in str(caught.value)
    with pytest.raises(slot_watchdog.WatchdogError):
        slot_watchdog.run_command([str(tmp_path / "missing")], tmp_path, slot_watchdog.QUERY_TIMEOUT_SECONDS)
