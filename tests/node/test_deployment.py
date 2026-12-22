"""运行外部命令：输出与时间都有上限；以及对前台状态的查询。"""

import os
import sys
import time
from pathlib import Path

import pytest

from note_cue_node.consts import MAX_COMMAND_OUTPUT_BYTES
from note_cue_node.deployment import AppStatus, SlotCounts, run_command

from .conftest import Machine

TIMEOUT_SECONDS = 20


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
