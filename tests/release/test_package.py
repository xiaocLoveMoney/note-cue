"""``note_cue_release`` 只依赖标准库。"""

import ast
import sys
from pathlib import Path

import note_cue_release

PACKAGE_NAME = "note_cue_release"
PACKAGE_DIR = Path(note_cue_release.__file__).parent


def _imported_modules(path: Path) -> set[str]:
    modules: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            modules.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            modules.add(PACKAGE_NAME if node.level else str(node.module).split(".")[0])
    return modules


def test_package_imports_only_the_standard_library() -> None:
    sources = sorted(PACKAGE_DIR.rglob("*.py"))
    assert {path.stem for path in sources} >= {"__init__", "consts", "errors", "manifest", "signature"}
    allowed = sys.stdlib_module_names | {PACKAGE_NAME}
    offenders = {path.name: extra for path in sources if (extra := _imported_modules(path) - allowed)}
    assert offenders == {}
