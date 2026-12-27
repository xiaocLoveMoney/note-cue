"""运行外部命令：输出与时间都有上限；以及对前台状态的查询。"""

import os
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from note_cue_node.adopt import guarded_signals
from note_cue_node.consts import MAX_COMMAND_OUTPUT_BYTES, RunningStep
from note_cue_node.deployment import AppStatus, Deployment, SlotCounts, run_command
from note_cue_node.errors import InterruptedOperationError

from .conftest import IMAGE_PREFIX, Machine, commit_of

TIMEOUT_SECONDS = 20
EXIT_SECONDS = 0.5
REAL_POPEN = subprocess.Popen


def run(code: str, timeout: int = TIMEOUT_SECONDS) -> bytes | None:
    return run_command([sys.executable, "-c", code], {"PATH": os.defpath}, timeout)


def test_output_is_returned() -> None:
    assert run("import sys; print('ok'); print('hidden', file=sys.stderr)") == b"ok\n"
    assert run(f"print('x' * {MAX_COMMAND_OUTPUT_BYTES - 1})") == b"x" * (MAX_COMMAND_OUTPUT_BYTES - 1) + b"\n"


def test_failure_has_no_output() -> None:
    assert run("print('partial'); raise SystemExit(3)") is None
    assert run_command(["/nonexistent"], {}, TIMEOUT_SECONDS) is None


def test_endless_output_is_cut_off() -> None:
    """命令在前台容器里执行，输出不可信，不能全部读进更新程序的内存。"""
    started = time.monotonic()
    assert run("while True: print('x' * 65536)") is None
    assert time.monotonic() - started < TIMEOUT_SECONDS / 2


@pytest.mark.parametrize("code", ["import time; time.sleep(60)", "import os, time; os.close(1); time.sleep(60)"])
def test_timeout(code: str) -> None:
    started = time.monotonic()
    assert run(code, timeout=1) is None
    assert time.monotonic() - started < TIMEOUT_SECONDS / 2


def test_child_processes_are_stopped_too(tmp_path: Path) -> None:
    mark = tmp_path / "mark"
    child = f"import time, pathlib; time.sleep(2); pathlib.Path({str(mark)!r}).touch()"
    assert run(f"import subprocess, sys; subprocess.run([sys.executable, '-c', {child!r}])", timeout=1) is None
    time.sleep(2)
    assert not mark.exists()


# ---------- 前台状态 ----------

FULL_COUNTS = SlotCounts(total=3, used=1)
COUNTS_ONLY = '{"slots_total": 3, "slots_used": 1}'


def fake_front(machine: Machine, answer: str, *, answers_status: bool = True, is_healthy: bool = True) -> Path:
    """换上回答固定的 ``compose.sh``，返回它记下每次命令的文件。"""
    script = machine.deploy_dir / "deploy/compose.sh"
    script.write_text(
        "#!/bin/bash\n"
        'echo "$*" >>"$NOTE_CUE_DEPLOY_DIR/calls"\n'
        'case "$*" in\n'
        f"  *node_status*) echo '{answer}'; exit {0 if answers_status else 1} ;;\n"
        "esac\n"
        f"exit {0 if is_healthy else 1}\n",
        encoding="utf-8",
    )
    return machine.deploy_dir / "calls"


def test_health_and_slots_take_one_command(machine: Machine) -> None:
    for is_healthy in (True, False):
        answer = f'{{"slots_total": 3, "slots_used": 1, "is_healthy": {str(is_healthy).lower()}}}'
        calls = fake_front(machine, answer)
        assert machine.context().deployment.app_status() == AppStatus(is_healthy, FULL_COUNTS)
        assert calls.read_text(encoding="utf-8").count("exec -T app") == 1
        calls.unlink()


@pytest.mark.parametrize("is_healthy", [True, False])
@pytest.mark.parametrize(
    ("answer", "answers_status", "counts"),
    [
        (COUNTS_ONLY, True, FULL_COUNTS),
        ("", False, SlotCounts()),
        ("not json", True, SlotCounts()),
        ('{"slots_total": 3, "slots_used": 1, "is_healthy": "yes"}', True, SlotCounts()),
        ('{"slots_total": -1, "slots_used": 1, "is_healthy": true}', True, SlotCounts()),
    ],
    ids=["older-front", "no-answer", "garbage", "bad-health", "bad-counts"],
)
def test_missing_health_falls_back_to_the_separate_check(
    machine: Machine, answer: str, answers_status: bool, counts: SlotCounts, is_healthy: bool
) -> None:
    """更新过程中前台可能还是旧版本：没有回答网站是否正常时另外检查，不能当成不正常。"""
    calls = fake_front(machine, answer, answers_status=answers_status, is_healthy=is_healthy)
    assert machine.context().deployment.app_status() == AppStatus(is_healthy, counts)
    assert calls.read_text(encoding="utf-8").count("exec -T app") == 2


# ---------- 停止部署脚本 ----------

DEPLOY_SCRIPT = """\
#!/bin/bash
trap 'sleep 0.3; echo stopped >"$NOTE_CUE_DEPLOY_DIR/stopped"; exit 1' TERM
echo backup >"$NOTE_CUE_STEP_FILE"
for _ in {1..100}; do sleep 0.1; done
echo finished >"$NOTE_CUE_DEPLOY_DIR/finished"
"""
"""收到停止信号要过一会儿才退出，与真的脚本恢复现场时一样；没人停它时自己会结束。"""


@pytest.fixture
def scripts(monkeypatch: pytest.MonkeyPatch) -> Iterator[list["subprocess.Popen[bytes]"]]:
    """测试里启动过的部署脚本；结束时不留下任何一个。"""
    started: list[subprocess.Popen[bytes]] = []
    # 测试会换掉这些函数，收尾要用原来的
    original, wait, kill_group = subprocess.Popen, REAL_POPEN.wait, os.killpg

    def start(*arguments: Any, **options: Any) -> "subprocess.Popen[bytes]":
        process = original(*arguments, **options)
        started.append(process)
        return process

    monkeypatch.setattr(subprocess, "Popen", start)
    yield started
    for process in started:
        if process.poll() is None:
            kill_group(process.pid, signal.SIGKILL)
            wait(process)


def run_deploy_script(machine: Machine, on_step: Any = lambda _: None) -> None:
    commit = commit_of(5)
    script = machine.paths.release_dir(commit) / "deploy/deploy.sh"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(DEPLOY_SCRIPT, encoding="utf-8")
    context = machine.context()
    context.prepare_directories()
    deployment = Deployment(context.paths)
    deployment.clear_outcome()
    lock_descriptor = os.open(os.devnull, os.O_RDONLY)
    try:
        deployment.run_script(
            commit,
            [commit],
            manifest_commit=commit,
            image_prefix=IMAGE_PREFIX,
            lock_descriptor=lock_descriptor,
            on_step=on_step,
        )
    finally:
        os.close(lock_descriptor)


def send_stop(*_: object) -> None:
    os.kill(os.getpid(), signal.SIGTERM)


def assert_stopped(machine: Machine, scripts: list["subprocess.Popen[bytes]"]) -> None:
    """脚本自己收拾完并且已经退出，不是还在后台跑。"""
    [process] = scripts
    assert process.returncode is not None
    assert (machine.deploy_dir / "stopped").exists()
    assert not (machine.deploy_dir / "finished").exists()


def test_stop_signal_while_reporting_a_step(machine: Machine, scripts: list["subprocess.Popen[bytes]"]) -> None:
    """撤回开始之前部署脚本必须已经结束，否则两边同时改动。"""
    with guarded_signals(), pytest.raises(InterruptedOperationError):
        run_deploy_script(machine, send_stop)
    assert_stopped(machine, scripts)


def test_stop_signal_while_reading_the_step(
    machine: Machine, scripts: list["subprocess.Popen[bytes]"], monkeypatch: pytest.MonkeyPatch
) -> None:
    original = Deployment._read_step

    def read_step(self: Deployment) -> RunningStep | None:
        step = original(self)
        if step is not None:
            send_stop()
        return step

    monkeypatch.setattr(Deployment, "_read_step", read_step)
    with guarded_signals(), pytest.raises(InterruptedOperationError):
        run_deploy_script(machine)
    assert_stopped(machine, scripts)


def test_stop_signal_while_waiting(
    machine: Machine, scripts: list["subprocess.Popen[bytes]"], monkeypatch: pytest.MonkeyPatch
) -> None:
    original = REAL_POPEN.wait

    def wait(self: "subprocess.Popen[bytes]", timeout: float | None = None) -> int:
        if machine.paths.step_file.exists() and signal.getsignal(signal.SIGTERM) is not signal.SIG_IGN:
            send_stop()
        return original(self, timeout)

    monkeypatch.setattr(REAL_POPEN, "wait", wait)
    with guarded_signals(), pytest.raises(InterruptedOperationError):
        run_deploy_script(machine)
    assert_stopped(machine, scripts)


@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM])
def test_stop_signal_while_starting_the_script(
    machine: Machine,
    scripts: list["subprocess.Popen[bytes]"],
    monkeypatch: pytest.MonkeyPatch,
    number: signal.Signals,
) -> None:
    """脚本已经启动、更新程序还没开始等它的那一瞬间。"""
    start = subprocess.Popen

    def start_and_stop(*arguments: Any, **options: Any) -> "subprocess.Popen[bytes]":
        process = start(*arguments, **options)
        os.kill(os.getpid(), number)
        return process

    monkeypatch.setattr(subprocess, "Popen", start_and_stop)
    with guarded_signals(), pytest.raises(InterruptedOperationError):
        run_deploy_script(machine)
    [process] = scripts
    assert process.returncode is not None


def test_script_is_stopped_when_the_status_cannot_be_written(
    machine: Machine, scripts: list["subprocess.Popen[bytes]"]
) -> None:
    """硬盘写满时接管同样会撤回；停脚本途中再收到停止信号，也要等它退出。"""

    def fail(_: RunningStep) -> None:
        raise OSError("注入的失败")

    with guarded_signals(), pytest.raises(OSError, match="注入的失败"):
        run_deploy_script(machine, fail)
    assert_stopped(machine, scripts)


def test_second_stop_signal_waits_for_the_script(
    machine: Machine, scripts: list["subprocess.Popen[bytes]"], monkeypatch: pytest.MonkeyPatch
) -> None:
    original = os.killpg

    def kill_group(group: int, number: int) -> None:
        original(group, number)
        send_stop()

    def fail(_: RunningStep) -> None:
        monkeypatch.setattr(os, "killpg", kill_group)
        raise OSError("注入的失败")

    with guarded_signals(), pytest.raises(InterruptedOperationError):
        run_deploy_script(machine, fail)
    monkeypatch.setattr(os, "killpg", original)
    assert_stopped(machine, scripts)


def test_script_that_already_exited(machine: Machine, scripts: list["subprocess.Popen[bytes]"]) -> None:
    """要停它的时候它刚好自己结束了：原来的失败照常报告。"""

    def exit_first(_: RunningStep) -> None:
        os.killpg(scripts[0].pid, signal.SIGKILL)
        time.sleep(EXIT_SECONDS)
        send_stop()

    with guarded_signals(), pytest.raises(InterruptedOperationError):
        run_deploy_script(machine, exit_first)
    assert scripts[0].returncode is not None
