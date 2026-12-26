"""图标管线 ``tools/icons``：产物与入库文件一致、每个图标都能渲染、动画只播一次且能关掉。"""

import json
import re
import sys
from pathlib import Path

import pytest
from jinja2 import DictLoader, Environment

from note_cue.api.deps import STATIC_DIR, TEMPLATE_DIR

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "icons"))

import build_icons  # noqa: E402 -- 要先把 tools/icons 放进搜索路径

ICON_FILE = TEMPLATE_DIR / "_icons.html"
MOTION_FILE = STATIC_DIR / "css" / "icons-motion.css"
ICON_MAP = json.loads((ROOT / "tools" / "icons" / "icon_map.json").read_text(encoding="utf-8"))
LOOP_ICONS = {"loader"}
ORIGINAL_ICONS = (
    "sun",
    "calendar",
    "layers",
    "archive",
    "search",
    "chevron-left",
    "chevron-right",
    "clock",
    "map-pin",
    "flag",
    "message",
    "arrow-right",
    "inbox",
    "users",
    "settings",
    "qr",
    "refresh",
    "eye",
    "zap",
    "bell",
    "mail",
    "log-out",
    "arrow-left",
    "check",
    "x",
    "send",
    "alert",
    "moon",
    "user",
    "shield",
    "megaphone",
    "menu",
    "star",
    "star-filled",
    "snooze",
    "mark-read",
    "mark-unread",
    "edit",
    "more",
    "help",
    "chevron-down",
    "minimize",
    "expand",
    "block",
    "calendar-month",
    "timer",
    "trash",
    "plus",
    "lock",
    "tune",
)
"""换图标之前就有的名字，页面都按它们引用，一个都不能少。"""
COMMENT_PATTERN = re.compile(r"/\*.*?\*/", re.S)
REDUCED_PATTERN = re.compile(r"@media \(prefers-reduced-motion: reduce\) \{(.*?)\n\}", re.S)
RULE_PATTERN = re.compile(r"([^{}@]+)\{([^{}]*)\}")
ANIMATION_PATTERN = re.compile(r"(?<![\w-])animation: ([^;]+);")
RATIO_PATTERN = re.compile(r"calc\(var\(--duration-reveal\) \* ([\d.]+)\)|var\(--duration-reveal\)")
ROUNDING = 0.002


@pytest.fixture(scope="module")
def artifacts() -> build_icons.Artifacts:
    return build_icons.build()


@pytest.fixture(scope="module")
def render():
    environment = Environment(
        loader=DictLoader({"_icons.html": ICON_FILE.read_text(encoding="utf-8")}), autoescape=True
    )
    environment.filters.update(badge_variant=str, label=str)
    return environment.get_template("_icons.html").module.icon


def _split_selectors(raw: str) -> set[str]:
    """按最外层的逗号拆选择器：``:is(a, button)`` 里的不拆。"""
    return {" ".join(part.split()) for part in re.split(r",(?![^(]*\))", raw) if part.strip()}


def _ratios(value: str) -> list[float]:
    return [float(match.group(1) or 1) for match in RATIO_PATTERN.finditer(value)]


def test_committed_files_match_the_generator(artifacts: build_icons.Artifacts) -> None:
    assert artifacts.template == ICON_FILE.read_text(encoding="utf-8")
    assert artifacts.stylesheet == MOTION_FILE.read_text(encoding="utf-8")
    assert build_icons.build() == artifacts


def test_every_original_icon_name_is_kept() -> None:
    assert len(ORIGINAL_ICONS) == 50
    assert set(ORIGINAL_ICONS) | {"loader"} <= set(ICON_MAP)


@pytest.mark.parametrize("name", ICON_MAP)
def test_icon_renders_as_lucide_outline(render, name: str) -> None:
    svg = str(render(name, "when-on"))
    opening = svg[: svg.index(">") + 1]
    assert re.match(rf'<svg class="icon icon-{name}( [a-z-]+)* when-on" ', opening), opening
    for attribute in (
        'viewBox="0 0 24 24"',
        'fill="none"',
        'stroke="currentColor"',
        'stroke-linecap="round"',
        'stroke-linejoin="round"',
        'aria-hidden="true"',
    ):
        assert attribute in opening, attribute
    shapes = re.findall(r"<(?!/|svg)\w+ [^>]*>", svg)
    assert shapes
    for position, shape in enumerate(shapes, start=1):
        assert f' class="e{position}" pathLength="1"' in shape


def test_icon_variants(render) -> None:
    assert str(render("sun")).startswith('<svg class="icon icon-sun" ')
    assert 'class="icon icon-star-filled icon-filled"' in str(render("star-filled"))
    assert 'class="icon icon-loader icon-loop"' in str(render("loader"))
    # 时钟的形状与动画不是同一个来源：第 2 个子元素得是指针，动画转的就是它
    assert 'class="e2" pathLength="1" d="M12 6v6h4"' in str(render("clock"))
    assert ".icon-clock.is-playing .e2" in MOTION_FILE.read_text(encoding="utf-8")


def test_template_has_no_inline_styles() -> None:
    source = ICON_FILE.read_text(encoding="utf-8")
    assert "<style" not in source and "style=" not in source


def test_only_loading_icons_loop() -> None:
    css = COMMENT_PATTERN.sub("", MOTION_FILE.read_text(encoding="utf-8"))
    looping = {
        match.group(1)
        for selectors, body in RULE_PATTERN.findall(css)
        if "infinite" in body
        for match in re.finditer(r"\.icon-([a-z-]+)\.icon-loop", selectors)
    }
    assert looping == LOOP_ICONS == {name for name, entry in ICON_MAP.items() if entry.get("loop")}
    assert css.count("infinite") == len(LOOP_ICONS)


@pytest.mark.parametrize("name", [name for name in ICON_MAP if name not in LOOP_ICONS])
def test_icon_plays_once_within_the_reveal_duration(name: str) -> None:
    css = COMMENT_PATTERN.sub("", MOTION_FILE.read_text(encoding="utf-8"))
    css = REDUCED_PATTERN.sub("", css)
    hover = f":is(a, button, summary, label):is(:hover, :focus-visible) > .icon-{name} "
    rules = [(sel, body) for sel, body in RULE_PATTERN.findall(css) if f".icon-{name}.is-playing " in sel]
    assert any("animation:" in body for _, body in rules)
    delays = [0.0]
    durations = []
    for selectors, body in rules:
        assert hover in selectors
        for value in ANIMATION_PATTERN.findall(body):
            for one in re.split(r",(?![^(]*\))", value):
                keyframes = one.split()[0]
                assert keyframes.startswith(f"icon-{name}-") and f"@keyframes {keyframes} {{" in css
                duration, *delay = _ratios(one)
                durations.append(duration + sum(delay))
        delays += [ratio for value in re.findall(r"animation-delay: ([^;]+);", body) for ratio in _ratios(value)]
    assert max(durations) + max(delays) <= 1 + ROUNDING


def test_every_animated_selector_is_switched_off() -> None:
    """``test_reduced_motion`` 按逗号硬拆，``:is()`` 会被拆碎；这里按完整的选择器再核对一遍。"""
    css = COMMENT_PATTERN.sub("", MOTION_FILE.read_text(encoding="utf-8"))
    (reduced,) = REDUCED_PATTERN.findall(css)
    animated = {
        selector
        for selectors, body in RULE_PATTERN.findall(REDUCED_PATTERN.sub("", css))
        if ANIMATION_PATTERN.search(body)
        for selector in _split_selectors(selectors)
    }
    switched_off = {
        selector
        for selectors, body in RULE_PATTERN.findall(reduced)
        if "animation: none" in body
        for selector in _split_selectors(selectors)
    }
    assert animated == switched_off


def test_extract_keeps_only_what_the_platform_uses(tmp_path: Path) -> None:
    source = {
        "ver": "9.9.9",
        "icons": {entry["shape"]: ['<path d="M0 0"/>'] for entry in ICON_MAP.values()} | {"unused": ["<path/>"]},
        "hand": [
            ["clock", "说明", "@ .e1{animation:%a 1s linear infinite}@keyframes %a{0%{opacity:0}100%{opacity:1}}"]
        ],
        "spec": [
            [entry.get("motion", entry["shape"]), "hop", 0, "", ""]
            for entry in ICON_MAP.values()
            if entry.get("motion") != "clock"
        ],
    }
    data = tmp_path / "data.json"
    data.write_text(json.dumps(source), encoding="utf-8")
    subset = build_icons.extract(data)
    assert subset["version"] == "9.9.9"
    assert "unused" not in subset["shapes"] and "说明" not in json.dumps(subset, ensure_ascii=False)
    del source["icons"]["sun"]
    data.write_text(json.dumps(source), encoding="utf-8")
    with pytest.raises(build_icons.IconBuildError, match="sun"):
        build_icons.extract(data)


def _lucide_package(directory: Path, version: str, svg: str) -> Path:
    """仿 ``lucide-static`` 的目录：``package.json`` 与 ``icons/server.svg``。"""
    (directory / "icons").mkdir(parents=True)
    (directory / "package.json").write_text(json.dumps({"version": version}), encoding="utf-8")
    (directory / "icons" / "server.svg").write_text(svg, encoding="utf-8")
    return directory


def test_add_shapes_only_fills_in_what_is_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    committed = json.loads(build_icons.SUBSET_FILE.read_text(encoding="utf-8"))
    stored = committed["shapes"].pop("server")
    subset_file = tmp_path / "subset.json"
    subset_file.write_text(json.dumps(committed), encoding="utf-8")
    monkeypatch.setattr(build_icons, "SUBSET_FILE", subset_file)
    svg = '<!-- @license -->\n<svg\n  fill="none"\n>\n' + "\n".join(f"  {one[:-2]} />" for one in stored) + "\n</svg>"

    subset = build_icons.add_shapes(_lucide_package(tmp_path / "same", committed["version"], svg))
    assert subset["shapes"] == committed["shapes"] | {"server": stored}
    assert subset["motions"] == committed["motions"]

    for name, version, source, message in (
        ("other", "0.0.1", svg, "版本不同"),
        ("active", committed["version"], '<svg><path onclick="x" /></svg>', "不认识"),
        ("empty", committed["version"], "<svg></svg>", "没有形状"),
    ):
        with pytest.raises(build_icons.IconBuildError, match=message):
            build_icons.add_shapes(_lucide_package(tmp_path / name, version, source))


def test_generator_rejects_shapes_with_active_content() -> None:
    for shape in ('<path onclick="x"/>', '<path style="fill:red"/>', "<script/>", '<path d="M0 0">'):
        with pytest.raises(build_icons.IconBuildError):
            build_icons.check_shape("sun", shape)
