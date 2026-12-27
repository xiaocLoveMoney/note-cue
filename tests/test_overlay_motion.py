"""写信窗与日程侧栏的动效接线：只经 ``noteCueMotion``，没有它时照常，退场期间不拿 ``hidden`` 当开合状态。

脚本的实际行为在浏览器里验证，这里只看住几条容易改丢的约定。
"""

import re

import pytest

from note_cue.api.deps import STATIC_DIR

COMMENT_PATTERN = re.compile(r"^\s*//.*$", re.M)
SCRIPTS = ("compose.js", "side-panel.js")
# 不带 ?. 的调用必须在判断过 motion 的分支里
UNGUARDED_ENTER_PATTERN = re.compile(r"\bmotion\.enter\(")


def _source(name: str) -> str:
    return COMMENT_PATTERN.sub("", (STATIC_DIR / "js" / name).read_text(encoding="utf-8"))


@pytest.mark.parametrize("name", SCRIPTS)
def test_overlay_uses_the_motion_entry(name: str) -> None:
    source = _source(name)
    assert "const motion = window.noteCueMotion;" in source
    assert "motion?.enter(" in source and "motion?.settle(" in source and "motion.leave(" in source
    assert UNGUARDED_ENTER_PATTERN.search(source) is None
    assert re.search(r"if \(!?motion\)", source), "没有 noteCueMotion 时要直接收尾"
    # setAttribute("style") 与自己写时长都不行：样式被 CSP 拦下，时长只在 motion.js 里读 token
    assert "cssText" not in source and '"style"' not in source and ".animate(" not in source


def test_side_panel_state_is_not_read_from_hidden() -> None:
    source = _source("side-panel.js")
    assert re.findall(r"panel\.hidden(?! = )", source) == []
    assert 'from: "right"' in source


def test_compose_state_is_not_read_from_the_layout_attribute() -> None:
    source = _source("compose.js")
    assert "hasAttribute(MINIMIZED_ATTRIBUTE)" not in source
    assert "window.confirm(DISCARD_TEXT)" in source
