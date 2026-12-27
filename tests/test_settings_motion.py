"""设置、QQ 接入、管理、登录与管理后台的动效：样式只用 token、都能关掉，模板与样式之间靠约定对上。

约定见 docs/design/motion/CONTRACT.md 第 3、7 节，实际效果在浏览器里看。
"""

import re
from pathlib import Path

import pytest

import note_cue_hub
from note_cue.api.deps import STATIC_DIR, TEMPLATE_DIR
from tests.test_reduced_motion import test_motion_respects_reduced_motion as check_reduced_motion
from tests.test_shell_motion import HARD_CODED_PATTERN, MOTION_VALUE_PATTERN, TOKEN_PATTERN
from tests.test_web import _login, mail_notifier, web  # noqa: F401 -- web 夹具要用 mail_notifier

HUB_DIR = Path(note_cue_hub.__file__).parent
CSS_DIR = STATIC_DIR / "css"
HUB_CSS_DIR = HUB_DIR / "static" / "css"
COMMENT_PATTERN = re.compile(r"/\*.*?\*/", re.S)
PAGE_STYLES = tuple(
    CSS_DIR / f"{name}.css" for name in ("settings", "qq-board", "qq-device", "qq-wizard", "admin", "auth")
)
HUB_STYLES = tuple(sorted(HUB_CSS_DIR.glob("*.css")))
# 契约第 7 节保留的等待圆点，时长自成一套
KEPT_ANIMATION = "node-pulse 1.4s ease-in-out infinite"
# 位移上限，单位像素
MAX_SHAKE_PIXELS = 4
BUSY_ICON = "icon('loader', 'auth-busy')"
AUTH_FORM_TEMPLATES = (
    TEMPLATE_DIR / "login.html",
    TEMPLATE_DIR / "auth" / "forgot.html",
    TEMPLATE_DIR / "auth" / "register.html",
    TEMPLATE_DIR / "auth" / "reset.html",
    TEMPLATE_DIR / "auth" / "setup.html",
    TEMPLATE_DIR / "auth" / "totp.html",
    HUB_DIR / "templates" / "auth" / "register.html",
)
SUBMIT_PATTERN = re.compile(r'<button type="submit"[^>]*>.*?</button>', re.S)


def _css(path: Path) -> str:
    return COMMENT_PATTERN.sub("", path.read_text(encoding="utf-8"))


def _template(name: str) -> str:
    return (TEMPLATE_DIR / name).read_text(encoding="utf-8")


@pytest.mark.parametrize("path", PAGE_STYLES + HUB_STYLES, ids=lambda path: path.name)
def test_page_motion_uses_tokens_only(path: Path) -> None:
    css = _css(path).replace(KEPT_ANIMATION, "")
    values = [TOKEN_PATTERN.sub("", value) for value in MOTION_VALUE_PATTERN.findall(css)]
    assert [value.strip() for value in values if HARD_CODED_PATTERN.search(value)] == []


@pytest.mark.parametrize("path", HUB_STYLES, ids=lambda path: path.name)
def test_hub_motion_respects_reduced_motion(path: Path) -> None:
    check_reduced_motion(path)


def test_invalid_field_shakes_once_within_limit() -> None:
    css = _css(CSS_DIR / "auth.css")
    keyframes = re.search(r"@keyframes auth-shake \{(.*?\})\s*\}", css, re.S)
    assert keyframes
    shifts = [abs(float(value)) for value in re.findall(r"translateX\((-?[\d.]+)px\)", keyframes[1])]
    assert shifts and max(shifts) <= MAX_SHAKE_PIXELS
    rule = re.search(r'\.auth-input:has\(> \.pk-input\[aria-invalid="true"\]\):not\(\[data-shaken\]\) \{([^}]*)\}', css)
    assert rule and "auth-shake" in rule[1] and "infinite" not in rule[1]
    # 收起再展开那一栏时不重播，靠脚本记下已经播过
    assert '"data-shaken"' in (STATIC_DIR / "js" / "auth.js").read_text(encoding="utf-8")


@pytest.mark.parametrize("path", AUTH_FORM_TEMPLATES, ids=lambda path: "/".join(path.parts[-4:]))
def test_auth_submit_buttons_carry_the_loader(path: Path) -> None:
    source = path.read_text(encoding="utf-8")
    buttons = SUBMIT_PATTERN.findall(source)
    assert buttons and [button for button in buttons if BUSY_ICON not in button] == []
    assert "/static/js/auth.js" in source


def test_loader_only_shows_while_submitting() -> None:
    css = _css(CSS_DIR / "auth.css")
    assert re.search(r"\.auth-busy \{ display: none; \}", css)
    assert '[aria-busy="true"] > .auth-busy' in css


def test_polling_places_show_the_loader() -> None:
    for name in ("qq.html", "_qq_slot.html", "_qq_list.html", "_qq_password_login.html", "admin/update.html"):
        assert "icon('loader')" in _template(name), name


async def test_saved_notice_plays_the_check(web) -> None:  # noqa: F811 -- 夹具按名字注入
    client, _, _ = web
    await _login(client)
    saved = (await client.get("/settings?tab=appearance&notice=saved")).text
    assert '<svg class="icon icon-check is-playing"' in saved
    failed = (await client.get("/settings?tab=llm&notice=llm_test_failed")).text
    assert "is-playing" not in failed
    assert '<svg class="icon icon-alert' in failed
