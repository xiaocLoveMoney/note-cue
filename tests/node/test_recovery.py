"""中断恢复：在每一步被杀掉之后，下次运行都能恢复到一个完整的版本。"""

import os
import signal
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from note_cue_node.consts import EXIT_BUSY, UpdatePolicy
from note_cue_node.files import operation_lock

from .conftest import CRASHED, LOCK_WAIT_SECONDS, Machine, commit_of, make_program, make_tar

STEPS = ("download", "backup", "migrate", "start", "health")
DURABLE_CALLS = ("replace", "fsync")
MAX_KILL_POINTS = 400


def assert_consistent(machine: Machine) -> int:
    """核对状态与实际运行的版本一致，没有半成品，返回当前序号。"""
    state = machine.state
    assert state.pending is None
    assert state.current is not None
    assert machine.running == state.current.commit
    assert not (machine.deploy_dir / "journal").exists()
    database = (machine.deploy_dir / "database").read_text(encoding="utf-8").splitlines()
    assert database[-1] == f"migrated by {state.current.commit}"
    assert not machine.paths.staging_dir.exists()
    assert not machine.paths.replaced_dir.exists()
    assert not machine.paths.bundle_file.exists()
    assert (machine.paths.release_dir(state.current.commit) / "deploy/deploy.sh").is_file()
    assert state.highest_sequence >= state.current.sequence
    program = machine.paths.program.read_bytes()
    assert program == make_program(f"program {state.highest_sequence}")
    assert not machine.paths.program.with_name("note-cue-node.new").exists()
    return state.current.sequence


def kill_at(number: int) -> Callable[[], None]:
    """让子进程在第 ``number`` 次改名或刷盘之前杀掉自己。"""

    def install() -> None:
        remaining = number

        def wrap(original: Callable[..., Any]) -> Callable[..., Any]:
            def call(*args: Any, **kwargs: Any) -> Any:
                nonlocal remaining
                remaining -= 1
                if remaining == 0:
                    os.kill(os.getpid(), signal.SIGKILL)
                return original(*args, **kwargs)

            return call

        for name in DURABLE_CALLS:
            setattr(os, name, wrap(getattr(os, name)))

    return install


def ready_to_update(machine: Machine) -> None:
    machine.set_policy(UpdatePolicy.AUTO)
    machine.hub.recommended = machine.site.publish(6)
    machine.lock_wait_seconds = LOCK_WAIT_SECONDS


@pytest.fixture
def clone(machine: Machine, tmp_path: Path) -> Callable[[], None]:
    """返回一个函数，把机器恢复到调用夹具时的样子。"""
    roots = [
        machine.paths.deploy_dir,
        machine.paths.config_dir,
        machine.paths.state_dir,
        machine.paths.program.parent,
    ]
    backup = tmp_path / "backup"

    def copy(source: Path, destination: Path) -> None:
        subprocess.run(["/bin/rm", "-rf", str(destination)], check=True)  # noqa: S603
        subprocess.run(["/bin/cp", "-Rp", str(source), str(destination)], check=True)  # noqa: S603

    def save() -> None:
        backup.mkdir()
        for root in roots:
            copy(root, backup / root.name)

    def restore() -> None:
        if not backup.exists():
            save()
            return
        for root in roots:
            copy(backup / root.name, root)

    return restore


def test_update_killed_at_every_durable_write(machine: Machine, clone: Callable[[], None]) -> None:
    ready_to_update(machine)
    outcomes = set()
    for number in range(1, MAX_KILL_POINTS):
        clone()
        exit_code = machine.command_in_child("run", before=kill_at(number))
        if exit_code == 0:
            break
        assert exit_code == CRASHED, number
        machine.set_policy(UpdatePolicy.MANUAL)
        assert machine.command("run") == 0, number
        outcomes.add(assert_consistent(machine))
    else:
        pytest.fail("没有走到完整结束")
    assert number > 20
    assert outcomes == {5, 6}
    assert assert_consistent(machine) == 6


def test_same_commit_update_killed_at_every_durable_write(machine: Machine, clone: Callable[[], None]) -> None:
    """新旧版本用同一个目录名，换目录的中途被杀也不能丢掉在用的那份。"""
    ready_to_update(machine)
    machine.hub.recommended = machine.site.publish(6, commit=commit_of(5))
    for number in range(1, MAX_KILL_POINTS):
        clone()
        exit_code = machine.command_in_child("run", before=kill_at(number))
        if exit_code == 0:
            break
        machine.set_policy(UpdatePolicy.MANUAL)
        assert machine.command("run") == 0, number
        assert_consistent(machine)
    else:
        pytest.fail("没有走到完整结束")


def test_rollback_killed_at_every_durable_write(machine: Machine, clone: Callable[[], None]) -> None:
    ready_to_update(machine)
    assert machine.command("run") == 0
    outcomes = set()
    for number in range(1, MAX_KILL_POINTS):
        clone()
        machine.answers = ["v1.5.0"]
        exit_code = machine.command_in_child("rollback", before=kill_at(number))
        if exit_code == 0:
            break
        assert machine.command("run") == 0, number
        outcomes.add(assert_consistent(machine))
    else:
        pytest.fail("没有走到完整结束")
    assert outcomes == {5, 6}


@pytest.mark.parametrize("step", STEPS)
def test_power_loss_during_deploy(machine: Machine, step: str) -> None:
    ready_to_update(machine)
    machine.set_fault("outage", step)
    assert machine.command_in_child("run") == CRASHED
    assert machine.state.pending is not None
    machine.set_policy(UpdatePolicy.MANUAL)
    assert machine.command("run") == 0
    assert assert_consistent(machine) == 5
    last = machine.state.last_update
    assert last is not None
    assert last.error_code == "interrupted"
    assert last.result.value == ("failed" if step == "download" else "rolled_back")
    assert machine.hub.reports[-1]["last_update"]["error_code"] == "interrupted"


@pytest.mark.parametrize("step", STEPS)
def test_only_the_updater_is_killed(machine: Machine, step: str) -> None:
    """部署脚本还在跑时锁仍被占着；它做完之后，下次运行补完记录。"""
    ready_to_update(machine)
    machine.set_fault("orphan", step)
    assert machine.command_in_child("run") == CRASHED
    machine.lock_wait_seconds = 0
    assert machine.command("check") == EXIT_BUSY
    machine.lock_wait_seconds = LOCK_WAIT_SECONDS
    machine.set_policy(UpdatePolicy.MANUAL)
    assert machine.command("run") == 0
    assert assert_consistent(machine) == 6
    last = machine.state.last_update
    assert last is not None and (last.result.value, last.error_code) == ("succeeded", "")


@pytest.mark.parametrize("step", ["start", "health"])
def test_power_loss_during_rollback(machine: Machine, step: str) -> None:
    ready_to_update(machine)
    assert machine.command("run") == 0
    machine.set_fault("outage", step)
    machine.answers = ["v1.5.0"]
    assert machine.command_in_child("rollback") == CRASHED
    assert machine.command("run") == 0
    assert assert_consistent(machine) == 6
    assert machine.state.blocked_sequence == 0


def test_unrecoverable_deploy_is_kept_and_retried(machine: Machine) -> None:
    """恢复脚本也没结论时不能当作完事：保留现场，照常上报，不更新，下次再试。"""
    ready_to_update(machine)
    machine.set_fault("outage", "migrate")
    assert machine.command_in_child("run") == CRASHED
    blocker = machine.deploy_dir / "unrecoverable"
    blocker.touch()
    machine.hub.reports.clear()
    machine.request("set_policy", policy="manual")
    assert machine.command("run") == 1
    state = machine.state
    assert state.pending is not None
    assert state.update_policy is UpdatePolicy.MANUAL
    assert len(machine.hub.reports) == 1
    assert machine.command("update") == 1
    assert machine.command("rollback") == 1
    blocker.unlink()
    assert machine.command("run") == 0
    assert assert_consistent(machine) == 5


def test_failed_restore_is_reported_and_retried(machine: Machine) -> None:
    """旧版本也没恢复：照实上报，保留现场，下次继续恢复，不在坏掉的现场上装别的版本。"""
    ready_to_update(machine)
    machine.set_fault("broken", "health")
    assert machine.command("run") == 1
    state = machine.state
    assert state.pending is not None
    assert (state.blocked_sequence, state.current_sequence) == (6, 5)
    assert machine.hub.reports[-1]["last_update"]["error_code"] == "restore_failed"
    machine.hub.recommended = machine.site.publish(7)
    assert machine.command("run") == 1
    assert machine.state.history[1].sequence == 5
    (machine.deploy_dir / "unrestorable").unlink()
    machine.set_policy(UpdatePolicy.MANUAL)
    assert machine.command("run") == 0
    assert assert_consistent(machine) == 5
    assert machine.hub.reports[-1]["last_update"]["result"] == "rolled_back"


def test_switched_but_unhealthy_after_a_crash_is_checked_again(machine: Machine) -> None:
    """脚本已切换完成、还没写结果就断电，之后网站一时没就绪：不能记成还在旧版本。"""
    script = b"""#!/bin/bash
cd "$NOTE_CUE_DEPLOY_DIR"
if [[ "$2" != --recover ]]; then echo "$2" >running; exit 1; fi
if [[ -f not_ready ]]; then
  echo '{"result": "failed", "error_code": "health_failed"}' >"$NOTE_CUE_RESULT_FILE"
  exit 1
fi
echo '{"result": "succeeded", "error_code": ""}' >"$NOTE_CUE_RESULT_FILE"
"""
    ready_to_update(machine)
    machine.hub.recommended = machine.site.publish(6, members={"deploy/deploy.sh": (script, 0o755)})
    blocker = machine.deploy_dir / "not_ready"
    blocker.touch()
    assert machine.command("run") == 1
    assert machine.state.pending is not None
    blocker.unlink()
    assert machine.command("run") == 0
    assert machine.state.current_sequence == 6


def test_result_of_an_earlier_deploy_is_not_reused(machine: Machine) -> None:
    ready_to_update(machine)
    machine.paths.result_file.write_text('{"result": "succeeded", "error_code": ""}', encoding="utf-8")
    machine.set_fault("outage", "migrate")
    assert machine.command_in_child("run") == CRASHED
    machine.set_policy(UpdatePolicy.MANUAL)
    machine.command("run")
    assert assert_consistent(machine) == 5


@pytest.mark.parametrize(
    "content",
    [
        "",
        "{}",
        '{"result": "succeeded"}',
        '{"result": "done", "error_code": ""}',
        '{"result": "failed", "error_code": "oops"}',
        '{"result": "failed", "error_code": ""} x',
        "x" * 5000,
    ],
)
def test_invalid_result_file_leads_to_recovery(machine: Machine, content: str) -> None:
    script = f"""#!/bin/bash
cd "$NOTE_CUE_DEPLOY_DIR"
if [[ "$2" == --recover ]]; then
  echo '{{"result": "rolled_back", "error_code": ""}}' >"$NOTE_CUE_RESULT_FILE"
  exit 1
fi
printf '%s' '{content}' >"$NOTE_CUE_RESULT_FILE"
"""
    ready_to_update(machine)
    machine.hub.recommended = machine.site.publish(6, members={"deploy/deploy.sh": (script.encode(), 0o755)})
    assert machine.command("run") == 0
    last = machine.state.last_update
    assert last is not None and (last.result.value, last.error_code) == ("rolled_back", "internal")


def test_exit_code_contradicting_the_result_leads_to_recovery(machine: Machine) -> None:
    script = b"""#!/bin/bash
echo '{"result": "succeeded", "error_code": ""}' >"$NOTE_CUE_RESULT_FILE"
if [[ "$2" != --recover ]]; then exit 1; fi
echo "$3" >"$NOTE_CUE_DEPLOY_DIR/running"
"""
    ready_to_update(machine)
    machine.hub.recommended = machine.site.publish(6, members={"deploy/deploy.sh": (script, 0o755)})
    assert machine.command("run") == 0
    assert machine.state.current_sequence == 6


def test_missing_deploy_script_does_not_break_the_node(machine: Machine) -> None:
    ready_to_update(machine)
    machine.hub.recommended = machine.site.publish(6, bundle=make_tar({"compose.yaml": (b"x", 0o644)}))
    assert machine.command("run") == 0
    assert machine.running == commit_of(5)
    last = machine.state.last_update
    assert last is not None and last.error_code == "bundle_invalid"
    machine.hub.recommended = machine.site.publish(7)
    assert machine.command("run") == 0
    assert assert_consistent(machine) == 7


def test_deploy_timeout_stops_the_script(machine: Machine, monkeypatch: pytest.MonkeyPatch) -> None:
    script = b"""#!/bin/bash
restore() { echo '{"result": "rolled_back", "error_code": "start_failed"}' >"$NOTE_CUE_RESULT_FILE"; exit 1; }
trap restore TERM
sleep 60 &
wait
"""
    monkeypatch.setattr("note_cue_node.deployment.DEPLOY_TIMEOUT_SECONDS", 0.5)
    monkeypatch.setattr("note_cue_node.deployment.DEPLOY_POLL_SECONDS", 0.1)
    ready_to_update(machine)
    machine.hub.recommended = machine.site.publish(6, members={"deploy/deploy.sh": (script, 0o755)})
    assert machine.command("run") == 0
    last = machine.state.last_update
    assert last is not None and last.error_code == "start_failed"


def test_lock_is_released_when_everything_exits(machine: Machine) -> None:
    ready_to_update(machine)
    assert machine.command("run") == 0
    with operation_lock(machine.paths.lock_file, 0):
        assert machine.command("check") == EXIT_BUSY
    assert machine.command("check") == 0
