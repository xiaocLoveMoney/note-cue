"""动效资源：GSAP 只经 ``js/motion.js`` 使用、只在登录后加载，许可与版本随文件一起放着。"""

import re
from pathlib import Path

from note_cue.api.deps import STATIC_DIR, TEMPLATE_DIR
from tests.test_web import _login, mail_notifier, web  # noqa: F401 -- web 夹具要用 mail_notifier

GSAP_DIR = STATIC_DIR / "vendor" / "gsap"
MOTION_SCRIPT = STATIC_DIR / "js" / "motion.js"
GSAP_USE_PATTERN = re.compile(r"\b(?:gsap|Flip)\.")
ROOT = Path(__file__).resolve().parents[1]
ORDERED_SCRIPTS = (
    "/static/vendor/gsap/gsap.min.js",
    "/static/vendor/gsap/Flip.min.js",
    "/static/js/motion.js",
    "/static/js/live.js",
)
MOTION_TOKENS = (
    "--duration-fast",
    "--duration-base",
    "--duration-reveal",
    "--stagger-base",
    "--ease-power2-out",
    "--ease-power3-out",
    "--ease-power2-in",
    "--ease-power2-in-out",
    "--ease-back-out",
)
METHODS = ("flip", "enter", "leave", "playIcon", "settle")


def test_only_motion_script_touches_gsap() -> None:
    offenders = [
        path.relative_to(STATIC_DIR).as_posix()
        for path in STATIC_DIR.rglob("*.js")
        if path != MOTION_SCRIPT
        and STATIC_DIR / "vendor" not in path.parents
        and GSAP_USE_PATTERN.search(path.read_text(encoding="utf-8"))
    ]
    assert offenders == []
    assert GSAP_USE_PATTERN.search(MOTION_SCRIPT.read_text(encoding="utf-8"))


def test_motion_script_exposes_the_contract() -> None:
    source = MOTION_SCRIPT.read_text(encoding="utf-8")
    assert source.count("(prefers-reduced-motion: reduce)") == 1
    exported = source[source.index("window.noteCueMotion = {") :]
    for method in METHODS:
        assert f"{method}: {method}," in exported, method
    assert exported[: exported.index("};")].count(":") == len(METHODS)
    # nested 模式会用 setAttribute("style", …) 还原样式，被 CSP 拦下
    assert "nested:" not in source and "cssText" not in source


def test_motion_script_marks_availability_first() -> None:
    source = MOTION_SCRIPT.read_text(encoding="utf-8")
    assert 'const MOTION_ATTRIBUTE = "data-motion";' in source
    assert "toggleAttribute(MOTION_ATTRIBUTE, Boolean(gsap) && !reducedMotion.matches)" in source
    # 先写标记再做别的初始化；偏好变化时再写一次
    assert source.index("  markMotion();") < source.index("getComputedStyle(document.documentElement)")
    listener = source[source.index('reducedMotion.addEventListener("change"') :]
    assert "markMotion();" in listener[: listener.index("});")]


def test_flip_accepts_extra_members() -> None:
    source = MOTION_SCRIPT.read_text(encoding="utf-8")
    assert 'const FLIP_ATTRIBUTE = "data-flip";' in source
    selector = source[source.index("const MEMBER_SELECTOR") :].split("\n", 1)[0]
    # 空的 data-flip 是延后菜单「朝上开」的标记，不能当成员
    assert "ITEM_ATTRIBUTE" in selector and "FLIP_ATTRIBUTE" in selector and ":not([" in selector
    assert "scope.querySelectorAll(MEMBER_SELECTOR)" in source
    # 键带属性名，两种键不会互相认错
    assert 'attribute + ":" + element.getAttribute(attribute)' in source


def test_playing_icons_always_stop() -> None:
    source = MOTION_SCRIPT.read_text(encoding="utf-8")
    play = source[source.index("function playIcon(svg)") : source.index('document.addEventListener("visibilitychange"')]
    # 容器中途被藏起来时没有 animationend / animationcancel，只听事件会把 is-playing 留在图标上
    assert "Promise.allSettled(" in play and ".finished" in play
    assert 'addEventListener("animation' not in source
    # 兜底的超时从 token 读，不写死
    assert 'readSeconds("--duration-reveal")' in source
    assert "DURATION_REVEAL * MILLIS_PER_SECOND + FINISH_GRACE_MILLIS" in play
    settle = source[source.index("function settle(scope)") :].split("\n  }\n", 1)[0]
    assert "stopIcon(svg)" in settle


def test_motion_tokens_exist() -> None:
    tokens = (STATIC_DIR / "css" / "tokens.css").read_text(encoding="utf-8")
    assert [token for token in MOTION_TOKENS if f"{token}:" not in tokens] == []
    assert "view-transition" not in tokens


def test_vendored_files_keep_version_and_license() -> None:
    version = (GSAP_DIR / "VERSION").read_text(encoding="utf-8").strip()
    assert re.fullmatch(r"\d+\.\d+\.\d+", version)
    for name in ("gsap.min.js", "Flip.min.js"):
        header = (GSAP_DIR / name).read_text(encoding="utf-8")[:400]
        assert version in header and "@license" in header, name
    assert "Webflow" in (GSAP_DIR / "GSAP-LICENSE.txt").read_text(encoding="utf-8")
    lucide = (STATIC_DIR / "vendor" / "LUCIDE-LICENSE.txt").read_text(encoding="utf-8")
    assert "ISC License" in lucide and "The MIT License (MIT)" in lucide and "Cole Bemis" in lucide


def test_material_symbols_are_gone() -> None:
    assert not (STATIC_DIR / "fonts" / "MATERIAL-SYMBOLS-LICENSE.txt").exists()
    leftovers = [
        path.relative_to(ROOT).as_posix()
        for path in (ROOT / "src").rglob("*")
        if path.suffix in {".html", ".css", ".js", ".svg", ".txt"}
        and re.search(r"0 -960 960 960|material.symbols", path.read_text(encoding="utf-8"), re.I)
    ]
    assert leftovers == []


def test_scripts_load_in_order_only_after_login() -> None:
    source = (TEMPLATE_DIR / "base.html").read_text(encoding="utf-8")
    positions = [source.index(f'<script src="{path}" defer></script>') for path in ORDERED_SCRIPTS]
    assert positions == sorted(positions)
    guard = source.rindex("{% if is_logged_in %}", 0, positions[0])
    assert "{% endif %}" not in source[guard : positions[-1]]


async def test_signed_out_page_does_not_load_gsap(web) -> None:  # noqa: F811 -- 夹具按名字注入
    client, _, _ = web
    page = await client.get("/login")
    assert page.status_code == 200
    assert "vendor/gsap" not in page.text and "js/motion.js" not in page.text
    assert '<link rel="stylesheet" href="/static/css/icons-motion.css">' in page.text
    await _login(client)
    page = await client.get("/inbox")
    assert [page.text.count(path) for path in ORDERED_SCRIPTS] == [1] * len(ORDERED_SCRIPTS)
