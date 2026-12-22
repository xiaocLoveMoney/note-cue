"""运行外部命令：输出与时间都有上限。"""

import os
import sys
import time
from pathlib import Path

import pytest

from note_cue_node.consts import MAX_COMMAND_OUTPUT_BYTES
from note_cue_node.deployment import run_command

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
