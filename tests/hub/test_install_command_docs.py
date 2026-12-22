"""文档里公布的安装命令必须和向导生成的一字不差：新用户靠对照它们识别假命令。"""

import re
from pathlib import Path

import pytest

from note_cue_hub.config import DEFAULT_RELEASE_BASE_URL
from note_cue_hub.model.orm import Release
from note_cue_hub.service.node_service import install_command

ROOT = Path(__file__).resolve().parents[2]
VERSION, CHECKSUM, HUB_HOST = "v1.4.0", "a" * 64, "hub.example.com"
PLACEHOLDERS = {"<版本>": VERSION, "<校验值>": CHECKSUM, "<管理后台网址>": HUB_HOST}
COMMAND_PATTERN = re.compile(r"^curl -fsSL \S+/install\.sh .*?^```$", re.MULTILINE | re.DOTALL)
CONTINUATION = " \\\n  "


@pytest.mark.parametrize("document", ["README.md", "docs/node.md", "docs/release.md"])
def test_documented_command_matches_the_wizard(document: str) -> None:
    release = Release(version=VERSION, install_sha256=CHECKSUM)
    commands = COMMAND_PATTERN.findall((ROOT / document).read_text(encoding="utf-8"))
    assert len(commands) == 1
    command = commands[0].removesuffix("\n```").replace(CONTINUATION, " ")
    for placeholder, value in PLACEHOLDERS.items():
        assert placeholder in command
        command = command.replace(placeholder, value)
    assert command == install_command(release, DEFAULT_RELEASE_BASE_URL, f"https://{HUB_HOST}")
