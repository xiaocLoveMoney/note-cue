"""依赖范围与命令入口。"""

import ast
import os
import subprocess
import sys
from pathlib import Path

import note_cue_mirror
from note_cue_mirror.consts import EXIT_USAGE

PACKAGE_DIR = Path(note_cue_mirror.__file__).parent
ALLOWED_PACKAGES = {"note_cue_mirror", "note_cue_release"}
RUN_TIMEOUT_SECONDS = 60
SOURCES = sorted(PACKAGE_DIR.glob("*.py"))


def _imported_modules(tree: ast.AST) -> set[str]:
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0
            modules.add(str(node.module).split(".")[0])
    return modules


def test_only_the_standard_library_and_the_release_package_are_imported() -> None:
    assert {path.stem for path in SOURCES} >= {"__main__", "cli", "config", "images", "plan", "store", "sync"}
    allowed = sys.stdlib_module_names | ALLOWED_PACKAGES
    for path in SOURCES:
        assert _imported_modules(ast.parse(path.read_text(encoding="utf-8"))) <= allowed, path.name


def test_nothing_is_imported_inside_functions() -> None:
    """代码目录是符号链接，运行途中可能换成另一个版本，之后再导入会混用两个版本。"""
    for path in SOURCES:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                assert _imported_modules(node) == set(), f"{path.name}:{node.name}"


def test_package_runs_as_a_module() -> None:
    environment = {"PYTHONPATH": str(PACKAGE_DIR.parent), "PATH": os.defpath, "PYTHONIOENCODING": "utf-8"}
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-s", "-m", "note_cue_mirror", "unknown"],
        env=environment,
        capture_output=True,
        timeout=RUN_TIMEOUT_SECONDS,
        check=False,
    )
    assert result.returncode == EXIT_USAGE
