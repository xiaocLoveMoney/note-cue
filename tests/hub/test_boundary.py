"""两个应用互不混合（硬约束 38）：子进程加载管理后台后看 ``sys.modules``，再逐个文件扫描 import 与 Dockerfile。"""

import ast
import os
import re
import secrets
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent.parent
SRC = ROOT / "src"
LOAD_TIMEOUT_SECONDS = 60
SECRET_BYTES = 24
SHARED_MODULES = frozenset(
    {
        "note_cue",
        "note_cue.clock",
        "note_cue.config_base",
        "note_cue.strict_json",
        *(f"note_cue.{name}" for name in ("api", "consts", "dao", "manager", "model", "service")),
        *(
            f"note_cue.api.{name}"
            for name in (
                "account_routes",
                "auth_routes",
                "client_ip",
                "security",
                "web_app",
                "web_common",
                "web_context",
            )
        ),
        *(
            f"note_cue.consts.{name}"
            for name in (
                "auth_consts",
                "egress_consts",
                "notify_consts",
                "setting_consts",
                "time_consts",
                "web_consts",
            )
        ),
        *(
            f"note_cue.dao.{name}"
            for name in (
                "app_setting_dao",
                "audit_dao",
                "auth_token_dao",
                "database",
                "dialect",
                "errors",
                "invite_dao",
                "migration",
                "user_dao",
            )
        ),
        *(
            f"note_cue.manager.{name}"
            for name in ("egress", "legacy_scrypt", "mailer", "password_hasher", "secret_box")
        ),
        "note_cue.model.account_orm",
        *(
            f"note_cue.service.{name}"
            for name in (
                "account_ports",
                "audit_service",
                "auth_service",
                "core_system_settings",
                "errors",
                "invite_service",
                "owner_bootstrap",
                "setting_values",
                "totp_service",
                "user_admin_service",
            )
        ),
    }
)
"""管理后台可以加载的 ``note_cue`` 模块，与 ``CONTRACT-P4.md``「共享代码」一节对应。"""
LOAD_HUB_SCRIPT = """
import sys
from note_cue_hub import main
from note_cue_hub.api.app import create_app
from note_cue_hub.app_context import build_context
from note_cue_hub.config import HubSettings
create_app(build_context(HubSettings(_env_file=None)))
print("\\n".join(name for name in sys.modules if name.split(".")[0].startswith("note_cue")))
"""
FRONT_COPY_PATTERN = re.compile(r"^COPY\s+(src\S*)\s", re.MULTILINE)


def _imports(path: Path) -> set[str]:
    """文件里 import 的全部模块名，含函数体内的；``from a import b`` 同时给出 ``a`` 与 ``a.b``。"""
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, f"{path} 用了相对导入"
            names.add(node.module or "")
            names.update(f"{node.module}.{alias.name}" for alias in node.names)
    return names


def _top_level(name: str) -> str:
    return name.split(".")[0]


def test_hub_process_loads_only_shared_modules(tmp_path: Path) -> None:
    environment = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONPATH": str(SRC),
        "SESSION_SECRET": secrets.token_urlsafe(SECRET_BYTES),
        "HUB_DATABASE_URL": f"sqlite+aiosqlite:///{tmp_path / 'hub.db'}",
    }
    result = subprocess.run(  # noqa: S603 -- 固定的解释器与脚本
        [sys.executable, "-c", LOAD_HUB_SCRIPT],
        capture_output=True,
        text=True,
        timeout=LOAD_TIMEOUT_SECONDS,
        env=environment,
        cwd=tmp_path,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    loaded = set(result.stdout.split())
    assert "note_cue_hub.main" in loaded
    front = {name for name in loaded if _top_level(name) == "note_cue"}
    assert front - SHARED_MODULES == set()
    assert {_top_level(name) for name in loaded} <= {"note_cue", "note_cue_hub", "note_cue_release"}


@pytest.mark.parametrize("path", sorted((SRC / "note_cue_hub").rglob("*.py")), ids=lambda path: path.name)
def test_hub_files_import_only_shared_modules(path: Path) -> None:
    """函数体里的延迟导入不会出现在 ``sys.modules`` 里，所以再扫一遍源码。"""
    for name in _imports(path):
        assert _top_level(name) != "note_cue_node", name
        if _top_level(name) != "note_cue":
            continue
        is_shared = name in SHARED_MODULES or name.rpartition(".")[0] in SHARED_MODULES
        is_module = (SRC / Path(*name.split("."))).with_suffix(".py").exists()
        assert is_shared and (not is_module or name in SHARED_MODULES), name


def test_front_never_imports_other_applications() -> None:
    for path in (SRC / "note_cue").rglob("*.py"):
        assert {_top_level(name) for name in _imports(path)}.isdisjoint({"note_cue_hub", "note_cue_node"}), path


def test_front_image_contains_only_the_front_package() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert FRONT_COPY_PATTERN.findall(dockerfile) == ["src/note_cue"]
    assert "hub_migrations" not in dockerfile
    assert "alembic_hub.ini" not in dockerfile
