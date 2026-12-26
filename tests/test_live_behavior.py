"""真正执行 js/live.js 与 js/day-strip.js 的行为用例。

用本机的 node 加一个最小 DOM（tests/live/），不引入前端依赖；没有 node 时跳过。
"""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from note_cue.api.deps import STATIC_DIR

CASES_PATH = Path(__file__).parent / "live" / "cases.cjs"
CASE_NAMES = re.findall(r"^  async (\w+)\(\)", CASES_PATH.read_text(encoding="utf-8"), re.M)
NODE = shutil.which("node")
TIMEOUT_SECONDS = 30


@pytest.mark.skipif(NODE is None, reason="没有 node")
@pytest.mark.parametrize("name", CASE_NAMES)
def test_live(name: str) -> None:
    command = [str(NODE), str(CASES_PATH), str(STATIC_DIR / "js"), name]
    result = subprocess.run(  # noqa: S603 -- 列表参数，固定跑仓库里的脚本
        command, capture_output=True, text=True, timeout=TIMEOUT_SECONDS, check=False
    )
    assert result.returncode == 0, result.stderr
