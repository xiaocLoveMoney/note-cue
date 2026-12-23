"""外壳动效：时长与缓动只用 token，菜单、弹窗、导航与主题切换的接线，见 docs/design/motion/CONTRACT.md 第 3、7 节。"""

import re

import pytest

from note_cue.api.deps import STATIC_DIR
from tests.test_web import _login, mail_notifier, web  # noqa: F401 -- web 夹具要用 mail_notifier

CSS_DIR = STATIC_DIR / "css"
SHELL_STYLES = ("shell.css", "ui.css", "components.css", "keys.css")
COMMENT_PATTERN = re.compile(r"/\*.*?\*/", re.S)
MOTION_VALUE_PATTERN = re.compile(r"\b(?:transition|animation)(?:-[a-z-]+)?\s*:([^;}]+)")
TOKEN_PATTERN = re.compile(r"var\(--[a-z0-9-]+\)")
# 0s 表示立刻，不算写死的时长
HARD_CODED_PATTERN = re.compile(
    r"(?<![\w-])(?!0s\b)[\d.]+m?s\b|cubic-bezier|(?<![\w-])(?:ease(?:-in|-out|-in-out)?|linear)(?![\w-])"
)
THEME_CHOICE_PATTERN = re.compile(r'<button[^>]*data-theme-choice="([a-z]+)"[^>]*>(.*?)</button>', re.S)


def _css(name: str) -> str:
    return COMMENT_PATTERN.sub("", (CSS_DIR / name).read_text(encoding="utf-8"))


@pytest.mark.parametrize("name", SHELL_STYLES)
def test_shell_motion_uses_tokens_only(name: str) -> None:
    values = [TOKEN_PATTERN.sub("", value) for value in MOTION_VALUE_PATTERN.findall(_css(name))]
    assert [value.strip() for value in values if HARD_CODED_PATTERN.search(value)] == []


def test_layers_scale_in() -> None:
    controls, shell = _css("ui.css"), _css("shell.css")
    assert "@keyframes pk-zoom-in" in controls and "@keyframes pk-fade-in" in controls
    for selector in ("dialog[open]", "[popover]:popover-open"):
        assert re.search(re.escape(selector) + r"[^{}]*\{ animation: pk-zoom-in ", controls), selector
        assert f"{selector}::backdrop" in controls, selector
    # 延后菜单由 css/snooze.css 自己定
    assert re.search(r"details\[data-menu\]:not\(\.snooze\)\[open\] > summary \+ \* \{\s*animation: pk-zoom-in ", shell)


def test_buttons_shrink_when_pressed() -> None:
    for name, selector in (("ui.css", ".pk-btn:active"), ("shell.css", ".icon-btn:active")):
        rules = re.findall(r"([^{}]+)\{([^{}]*)\}", _css(name))
        assert any(selector in selectors and "scale(0.98)" in body for selectors, body in rules), selector


def test_scripts_do_not_depend_on_motion() -> None:
    source = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    calls = source.count("window.noteCueMotion.")
    assert calls == source.count("if (window.noteCueMotion)") == 1


async def test_theme_choices_carry_their_icon(web) -> None:  # noqa: F811 -- 夹具按名字注入
    client, _, _ = web
    await _login(client)
    page = (await client.get("/inbox")).text
    icons = {
        theme: re.findall(r'class="icon icon-([a-z]+)[ "]', body) for theme, body in THEME_CHOICE_PATTERN.findall(page)
    }
    assert icons == {"light": ["sun"], "dark": ["moon"], "system": []}
