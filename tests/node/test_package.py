"""打包与跨应用的一致性：只用标准库、能打成单文件运行、常量与接口格式同管理后台一致。"""

import ast
import json
import os
import subprocess
import sys
import zipapp
from pathlib import Path

import pytest

import note_cue_node
import note_cue_release
from note_cue_node import consts
from note_cue_release.consts import MAX_MANIFEST_BYTES

from .conftest import Machine

PACKAGES = (Path(note_cue_node.__file__).parent, Path(note_cue_release.__file__).parent)
INTERPRETER = "/usr/bin/env -S python3 -I"
ENTRY_POINT = "import sys\n\nfrom note_cue_node.cli import main\n\nsys.exit(main())\n"
RUN_TIMEOUT_SECONDS = 60
needs_hub = pytest.mark.skipif(sys.version_info < (3, 12), reason="管理后台要求 Python 3.12")


def test_only_the_standard_library_is_imported() -> None:
    allowed = sys.stdlib_module_names | {path.name for path in PACKAGES}
    for path in PACKAGES[0].glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                assert node.level == 0
                names = [str(node.module)]
            assert {name.split(".")[0] for name in names} <= allowed, path.name


def test_nothing_is_imported_inside_functions() -> None:
    """替换自己之后，单文件里的内容已经变了，再导入会读错位置。"""
    for package in PACKAGES:
        for path in package.glob("*.py"):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    inner = [item for item in ast.walk(node) if isinstance(item, (ast.Import, ast.ImportFrom))]
                    assert inner == [], f"{path.name}:{node.name}"


@pytest.fixture
def program(tmp_path: Path) -> Path:
    """按约定的方式打成单文件。"""
    source = tmp_path / "source"
    for package in PACKAGES:
        (source / package.name).mkdir(parents=True)
        for path in package.glob("*.py"):
            (source / package.name / path.name).write_bytes(path.read_bytes())
    # 不用 zipapp 的 main 参数：它生成的入口会丢掉 main 的返回值，退出码总是 0
    (source / "__main__.py").write_text(ENTRY_POINT, encoding="utf-8")
    target = tmp_path / "note-cue-node"
    zipapp.create_archive(source, target, interpreter=INTERPRETER)
    target.chmod(0o755)
    return target


def run_program(program: Path, *arguments: str) -> "subprocess.CompletedProcess[str]":
    environment = {"PATH": f"{Path(sys.executable).parent}:{os.defpath}", "LANG": "C.UTF-8"}
    return subprocess.run(  # noqa: S603
        [str(program), *arguments],
        env=environment,
        capture_output=True,
        text=True,
        timeout=RUN_TIMEOUT_SECONDS,
        check=False,
    )


def test_single_file_program(program: Path) -> None:
    result = run_program(program, "--self-test")
    assert (result.returncode, result.stdout, result.stderr) == (0, "ok\n", "")


def test_single_file_program_returns_exit_codes(program: Path) -> None:
    assert run_program(program, "unknown").returncode == consts.EXIT_USAGE


def test_systemd_timer_uses_the_same_interval() -> None:
    timer = (Path(__file__).parents[2] / "deploy/node/note-cue-node.timer").read_text(encoding="utf-8")
    assert f"OnUnitInactiveSec={consts.CHECK_INTERVAL_MINUTES}min\n" in timer
    assert f"RandomizedDelaySec={consts.CHECK_JITTER_MINUTES}min\n" in timer


# ---------- 与管理后台一致 ----------


@needs_hub
def test_enums_match_the_hub() -> None:
    from note_cue_hub.consts import node_consts

    for name in ("UpdatePolicy", "UpdateResult", "UpdateErrorCode"):
        assert {item.value for item in getattr(consts, name)} == {item.value for item in getattr(node_consts, name)}
    assert consts.MAX_REPORTED_SLOTS == node_consts.MAX_REPORTED_SLOTS
    assert consts.HUB_PROTOCOL == node_consts.NODE_API_PROTOCOL


@needs_hub
def test_reports_are_accepted_by_the_hub(machine: Machine) -> None:
    """用管理后台自己的解析代码核对上报：``last_update`` 只有四个字段，多一个都会被拒绝。"""
    from note_cue_hub.consts.node_consts import NODE_REQUEST_MAX_BYTES
    from note_cue_hub.model.node_schemas import NodeReport, parse_node_request

    machine.hub.recommended = machine.site.publish(6)
    assert machine.command("update") == 0
    machine.hub.recommended = machine.site.publish(7)
    machine.set_fault("fail", "health")
    assert machine.command("update") == 1
    assert len(machine.hub.reports) == 4
    for report in machine.hub.reports:
        raw = json.dumps(report).encode()
        assert len(raw) <= NODE_REQUEST_MAX_BYTES < MAX_MANIFEST_BYTES
        parse_node_request(NodeReport, raw)
        assert set(report["last_update"]) == {"sequence", "result", "error_code", "finished_at"}


@needs_hub
def test_register_request_is_accepted_by_the_hub(machine: Machine) -> None:
    from note_cue_hub.model.node_schemas import RegisterForm, parse_node_request

    parse_node_request(RegisterForm, json.dumps({"token": machine.hub.node_token, "arch": machine.arch}).encode())
