#!/usr/bin/env python3
"""图标生成工具：从「Icons in motion」的数据里取出平台用到的图标，生成模板宏与动画样式。

只用标准库，不访问网络；开发期运行，产物入库，页面只引用产物。同样的输入总得到同样的字节。子命令：

- ``extract <data.json>``：按 ``icon_map.json`` 从完整数据（约 1MB，不入库）取出形状与动画，写 ``lucide-subset.json``。
- ``add-shapes <lucide-static 包目录>``：手上没有完整数据时补图标：只把 ``icon_map.json`` 里缺的形状从官方 SVG 加进
  ``lucide-subset.json``，已有的不动；包的版本要与 ``lucide-subset.json`` 相同。新图标的 ``motion`` 借用已有的、
  作用于整枚图标的动画。
- ``build``：只读 ``lucide-subset.json`` 与 ``icon_map.json``，生成 ``templates/_icons.html`` 与
  ``static/css/icons-motion.css``。

``icon_map.json`` 的键是平台里的图标名，值的字段：``shape`` 是 Lucide 名；``motion`` 是动画的名字，缺省与形状同名；
``class`` 是图标自带的类；``loop`` 为真时只生成 ``.icon-loop`` 循环动画，不响应悬停。

原动画是一直循环的，两次之间留着停顿。生成时改成只播一次：去掉首尾的停顿，再按比例压到 ``--duration-reveal`` 以内。
"""

import argparse
import json
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

TOOL_DIR = Path(__file__).resolve().parent
API_DIR = TOOL_DIR.parents[1] / "src" / "note_cue" / "api"
MAP_FILE = TOOL_DIR / "icon_map.json"
SUBSET_FILE = TOOL_DIR / "lucide-subset.json"
TEMPLATE_SOURCE_FILE = TOOL_DIR / "_icons.template.html"
TEMPLATE_FILE = API_DIR / "templates" / "_icons.html"
STYLESHEET_FILE = API_DIR / "static" / "css" / "icons-motion.css"

EXIT_OK = 0
EXIT_FAILED = 1

HOVER_SCOPE = ":is(a, button, summary, label):is(:hover, :focus-visible) > .icon-{name}"
PLAYING_SCOPE = ".icon-{name}.is-playing"
LOOP_SCOPE = ".icon-{name}.icon-loop"
REVEAL = "var(--duration-reveal)"
SCOPE_MARK = "@"
PREFIX_MARK = "%"
FULL_PERCENT = 100.0
RATIO_DIGITS = 3
PERCENT_DIGITS = 2
SECONDS_DIGITS = 4

SHAPE_ATTRIBUTES = "d|cx|cy|r|rx|ry|x|y|x1|x2|y1|y2|width|height|points"
SHAPE_PATTERN = re.compile(
    rf'<(?:path|circle|rect|line|polyline|polygon|ellipse)(?: (?:{SHAPE_ATTRIBUTES})="[^"<>&]*")+/>'
)
"""只认形状标签与几何属性：数据来自外部，不能带进样式、脚本或事件属性。"""
NAME_PATTERN = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
SVG_ELEMENT_PATTERN = re.compile(r"<(?!/|!|svg\b)[^>]+>")
SELF_CLOSING_PATTERN = re.compile(r"\s*/>$")
RULE_PATTERN = re.compile(r"(@keyframes [^{]+)\{((?:[^{}]*\{[^{}]*\})*)\}|([^{}]+)\{([^{}]*)\}")
STOP_PATTERN = re.compile(r"([^{}]+)\{([^{}]*)\}")
TIME_PATTERN = re.compile(r"\d*\.?\d+s")
TOP_COMMA_PATTERN = re.compile(r",(?![^(]*\))")
TOP_SPACE_PATTERN = re.compile(r"\s+(?![^(]*\))")
UNSAFE_CSS_PATTERN = re.compile(r"url\(|@import|expression|[<>]\s*/|\\", re.I)

Declarations = dict[str, str]
Stops = dict[float, Declarations]


class IconBuildError(Exception):
    """输入数据缺图标、缺动画，或含有不认识的内容。"""


@dataclass(frozen=True)
class Artifacts:
    """``build`` 的两份产物：模板与样式表的全文。"""

    template: str
    stylesheet: str


@dataclass(frozen=True)
class Motion:
    """一个图标的动画：``rules`` 是（选择器后半截，声明），``keyframes`` 是关键帧名到各停靠点的声明。"""

    rules: list[tuple[str, Declarations]]
    keyframes: dict[str, Stops]


# ---------------------------------------------------------------- 按原型生成动画


def _number(value: float) -> str:
    """与 JS 的数字转字符串一致地去掉多余的零：``3.0`` → ``3``。"""
    return f"{value:.{SECONDS_DIGITS}f}".rstrip("0").rstrip(".") if value else "0"


def _origin(targets: Sequence[int], bbox: Sequence[float]) -> str:
    """变形原点：整枚图标用画布中心；只动几个子元素时用 ``bbox``（中心 x、中心 y、上、下），没有就用元素自己的中心。"""
    if not targets:
        return "transform-origin:12px 12px;"
    if not bbox:
        return "transform-box:fill-box;transform-origin:center;"
    center_x, center_y, *_ = bbox
    return f"transform-origin:{_number(center_x)}px {_number(center_y)}px;"


def render_prototype(spec: Mapping[str, Any], element_count: int) -> str:
    """把按原型描述的动画展开成带占位符的 CSS；移植自「Icons in motion」页面的 ``genAnim``，只含平台用到的原型。

    Raises:
        IconBuildError: 用到了还没有移植的原型。
    """
    targets: list[int] = spec["targets"]
    selector = f"@ :is({','.join(f'.e{index}' for index in targets)})" if targets else "@>*"
    center = _origin(targets, spec["bbox"])
    dx, dy = spec["direction"] or (0, -1)

    def move(x: float, y: float) -> str:
        return f"transform:translate({_number(x)}px,{_number(y)}px)"

    def stagger(step: float) -> str:
        order = targets or range(1, element_count + 1)
        return "".join(
            f"@ .e{element}{{animation-delay:{_number(index * step)}s}}" for index, element in enumerate(order) if index
        )

    match spec["verb"]:
        case "sketch":
            return (
                f"{selector}{{stroke-dasharray:1 2;animation:%d 2.6s ease-in-out infinite both}}{stagger(0.1)}"
                "@keyframes %d{0%{stroke-dashoffset:1.02}55%,100%{stroke-dashoffset:0}}"
            )
        case "pop":
            return (
                f"{selector}{{{center}animation:%p 2s cubic-bezier(.3,1.4,.5,1) infinite both}}{stagger(0.1)}"
                "@keyframes %p{0%{transform:scale(0);opacity:0}30%{transform:scale(1.12);opacity:1}"
                "42%,100%{transform:scale(1);opacity:1}}"
            )
        case "nudge":
            return (
                f"{selector}{{animation:%n 1.6s ease-in-out infinite}}"
                f"@keyframes %n{{0%,70%,100%{{{move(0, 0)}}}30%{{{move(dx * 3, dy * 3)}}}"
                f"45%{{{move(-dx * 0.8, -dy * 0.8)}}}58%{{{move(dx * 0.4, dy * 0.4)}}}}}"
            )
        case "shoot":
            return (
                f"{selector}{{animation:%s 1.8s ease-in-out infinite}}"
                f"@keyframes %s{{0%,15%{{{move(0, 0)};opacity:1}}45%{{{move(dx * 8, dy * 8)};opacity:0}}"
                f"46%{{{move(-dx * 7, -dy * 7)};opacity:0}}75%,100%{{{move(0, 0)};opacity:1}}}}"
            )
        case "bars":
            return (
                f"{selector}{{transform-box:fill-box;transform-origin:50% 100%;"
                f"animation:%b 2.2s cubic-bezier(.3,1.3,.5,1) infinite both}}{stagger(0.12)}"
                "@keyframes %b{0%{transform:scaleY(0)}35%,100%{transform:scaleY(1)}}"
            )
        case "hop":
            return (
                f"{selector}{{animation:%h 1.6s ease-in-out infinite}}"
                "@keyframes %h{0%,30%,60%,100%{transform:translateY(0)}15%,45%{transform:translateY(-2.5px)}}"
            )
        case "bounce":
            return (
                f"{selector}{{transform-origin:12px 22px;animation:%b 2s ease-in infinite both}}"
                "@keyframes %b{0%{transform:translateY(-5px) scale(1,1);opacity:0}"
                "30%{transform:translateY(0) scale(1,1);opacity:1}38%{transform:translateY(0) scale(1.06,.94)}"
                "48%,100%{transform:translateY(0) scale(1,1);opacity:1}}"
            )
        case "drop":
            return (
                f"{selector}{{animation:%d 2s ease-out infinite both}}"
                "@keyframes %d{0%{transform:translateY(-5px);opacity:0}30%{transform:translateY(0);opacity:1}"
                "38%{transform:translateY(.8px)}46%,100%{transform:translateY(0);opacity:1}}"
            )
        case "lift":
            return (
                f"{selector}{{transform-origin:12px 20px;animation:%l 2s ease-in-out infinite}}"
                "@keyframes %l{0%,70%,100%{transform:translateY(0) rotate(0)}"
                "30%{transform:translateY(-1.5px) rotate(-4deg)}55%{transform:translateY(0) rotate(1deg)}}"
            )
        case "wobble":
            return (
                f"{selector}{{{center}animation:%w 1.8s ease-in-out infinite}}"
                "@keyframes %w{0%,60%,100%{transform:rotate(0)}10%{transform:rotate(-10deg)}"
                "20%{transform:rotate(10deg)}30%{transform:rotate(-8deg)}40%{transform:rotate(6deg)}50%{transform:rotate(-3deg)}}"
            )
        case verb:
            raise IconBuildError(f"原型 {verb} 还没有移植，请照「Icons in motion」页面的 genAnim 补上")


# ---------------------------------------------------------------- 解析与压缩成播一次


def _parse_declarations(body: str) -> Declarations:
    pairs = (part.partition(":") for part in body.split(";") if part.strip())
    return {name.strip(): value.strip() for name, _, value in pairs}


def _parse_motion(source: str) -> Motion:
    """把带占位符的 CSS 拆成规则与关键帧。

    Raises:
        IconBuildError: 有拆不出来的内容。
    """
    if UNSAFE_CSS_PATTERN.search(source) or RULE_PATTERN.sub("", source).strip():
        raise IconBuildError(f"动画里有不认识的内容：{source}")
    rules: list[tuple[str, Declarations]] = []
    keyframes: dict[str, Stops] = {}
    for header, stop_text, selector, body in RULE_PATTERN.findall(source):
        if not header:
            if not selector.startswith(SCOPE_MARK):
                raise IconBuildError(f"选择器没有作用域：{selector}")
            rules.append((selector.removeprefix(SCOPE_MARK), _parse_declarations(body)))
            continue
        stops: Stops = {}
        for percents, stop_body in STOP_PATTERN.findall(stop_text):
            for percent in percents.split(","):
                stops.setdefault(float(percent.strip().removesuffix("%")), {}).update(_parse_declarations(stop_body))
        keyframes[header.split()[1].removeprefix(PREFIX_MARK)] = dict(sorted(stops.items()))
    return Motion(rules, keyframes)


def _active_window(stops: Stops) -> tuple[float, float]:
    """关键帧里真正在动的一段：每个属性开头与结尾保持不变的部分不算。"""
    starts, ends = [], []
    for name in {name for declarations in stops.values() for name in declarations}:
        points = [(percent, declarations[name]) for percent, declarations in stops.items() if name in declarations]
        changed = [index for index in range(1, len(points)) if points[index][1] != points[index - 1][1]]
        if changed:
            starts.append(points[changed[0] - 1][0])
            ends.append(points[changed[-1]][0])
    return min(starts), max(ends)


def _trim(stops: Stops, start: float, end: float) -> Stops:
    """只留 ``start`` 到 ``end`` 之间的停靠点，重新铺满 0%–100%；两端用原来首尾的声明。"""
    percents = list(stops)
    trimmed: Stops = {0.0: stops[percents[0]]}
    for percent, declarations in stops.items():
        if start < percent < end:
            trimmed[round((percent - start) / (end - start) * FULL_PERCENT, PERCENT_DIGITS)] = declarations
    trimmed[FULL_PERCENT] = stops[percents[-1]]
    return trimmed


def _seconds(text: str) -> float:
    return float(text.removesuffix("s"))


def _split_animation(value: str) -> list[tuple[str, float, float, str]]:
    """拆 ``animation`` 简写：每一段的关键帧名、时长、延迟，与其余部分（缓动、填充；去掉 ``infinite``）。"""
    parts = []
    for one in TOP_COMMA_PATTERN.split(value):
        name, *words = TOP_SPACE_PATTERN.split(one.strip())
        duration, *delay = [_seconds(word) for word in words if TIME_PATTERN.fullmatch(word)]
        rest = [word for word in words if not TIME_PATTERN.fullmatch(word) and word != "infinite"]
        parts.append((name.removeprefix(PREFIX_MARK), duration, delay[0] if delay else 0.0, " ".join(rest)))
    return parts


def _reveal(share: float) -> str:
    """占单次总时长的比例，写成 token 的倍数。"""
    ratio = round(share, RATIO_DIGITS)
    return REVEAL if ratio == 1 else f"calc({REVEAL} * {_number(ratio)})"


def _animated_values(motion: Motion) -> list[str]:
    return [declarations["animation"] for _, declarations in motion.rules if "animation" in declarations]


def _play_once(motion: Motion) -> Motion:
    """改成播一次，首尾停顿去掉，连同延迟一起压到 ``--duration-reveal`` 以内。

    Raises:
        IconBuildError: 同一个图标里几段动画时长不一，去停顿会错拍。
    """
    parts = [part for value in _animated_values(motion) for part in _split_animation(value)]
    durations = {duration for _, duration, _, _ in parts}
    if len(durations) != 1:
        raise IconBuildError(f"同一个图标里的动画时长不一致：{sorted(durations)}")
    windows = [_active_window(stops) for stops in motion.keyframes.values()]
    start, end = min(low for low, _ in windows), max(high for _, high in windows)
    active = durations.pop() * (end - start) / FULL_PERCENT
    own_delays = [_seconds(rule["animation-delay"]) for _, rule in motion.rules if "animation-delay" in rule]
    total = active + max([delay for _, _, delay, _ in parts] + own_delays)

    def rewrite(declarations: Declarations) -> Declarations:
        changed = dict(declarations)
        if "animation" in changed:
            changed["animation"] = ", ".join(
                " ".join(
                    [PREFIX_MARK + name, _reveal(active / total), *([_reveal(delay / total)] if delay else []), rest]
                )
                for name, _, delay, rest in _split_animation(changed["animation"])
            )
        if "animation-delay" in changed:
            changed["animation-delay"] = _reveal(_seconds(changed["animation-delay"]) / total)
        return changed

    return Motion(
        [(selector, rewrite(declarations)) for selector, declarations in motion.rules],
        {name: _trim(stops, start, end) for name, stops in motion.keyframes.items()},
    )


# ---------------------------------------------------------------- 输出


def _format_declarations(declarations: Declarations) -> str:
    return " ".join(f"{name}: {value};" for name, value in declarations.items())


def _format_keyframes(name: str, stops: Stops) -> str:
    groups: dict[str, list[str]] = {}
    for percent, declarations in stops.items():
        groups.setdefault(_format_declarations(declarations), []).append(f"{_number(percent)}%")
    body = " ".join(f"{', '.join(percents)} {{ {text} }}" for text, percents in groups.items())
    return f"@keyframes {name} {{ {body} }}"


def _format_icon(name: str, motion: Motion, is_loop: bool) -> tuple[list[str], list[str]]:
    """一个图标的样式行，与其中带动画的选择器（要在 reduced-motion 块里关掉）。"""
    scopes = [LOOP_SCOPE] if is_loop else [HOVER_SCOPE, PLAYING_SCOPE]
    prefix = f"icon-{name}-"
    lines, animated = [], []
    for suffix, declarations in motion.rules:
        tail = re.sub(r"^>", " > ", suffix).replace(",", ", ")
        selectors = [scope.format(name=name) + tail for scope in scopes]
        text = _format_declarations(declarations)
        if "animation" in declarations:
            text = re.sub(rf"{PREFIX_MARK}(?=[a-z])", prefix, text)
            animated += selectors
        lines.append(f"{',\n'.join(selectors)} {{ {text} }}")
    lines += [_format_keyframes(prefix + key, stops) for key, stops in motion.keyframes.items()]
    return lines, animated


def _build_stylesheet(icons: Mapping[str, Mapping[str, Any]], subset: Mapping[str, Any]) -> str:
    lines, animated = [], []
    for name, entry in icons.items():
        source = subset["motions"][_motion_name(entry)]
        shape = subset["shapes"][entry["shape"]]
        motion = _parse_motion(source["css"] if "css" in source else render_prototype(source, len(shape)))
        is_loop = entry.get("loop", False)
        icon_lines, icon_animated = _format_icon(name, motion if is_loop else _play_once(motion), is_loop)
        lines += ["", *icon_lines]
        animated += icon_animated
    header = (
        "/* 图标动画。由 tools/icons/build_icons.py 生成，不要手改。取自「Icons in motion」，改成只播一次。\n"
        "   悬停或键盘聚焦在按钮、链接上时播，js/motion.js 的 playIcon 加 .is-playing 时也播；\n"
        "   .icon-loop 一直转，只用于加载中。 */\n"
        ".icon > * { transform-box: view-box; }"
    )
    reduced = ",\n".join(f"  {selector}" for selector in animated)
    return (
        "\n".join([header, *lines])
        + f"\n\n@media (prefers-reduced-motion: reduce) {{\n{reduced} {{ animation: none; }}\n}}\n"
    )


def _build_template(icons: Mapping[str, Mapping[str, Any]], subset: Mapping[str, Any]) -> str:
    shapes = []
    for name, entry in icons.items():
        elements = [
            re.sub(r"^<(\w+)", rf'<\1 class="e{index}" pathLength="1"', check_shape(name, element))
            for index, element in enumerate(subset["shapes"][entry["shape"]], start=1)
        ]
        shapes.append(f"  '{name}': '{''.join(elements)}',")
    classes = ", ".join(f"'{name}': '{entry['class']}'" for name, entry in icons.items() if "class" in entry)
    return (
        TEMPLATE_SOURCE_FILE.read_text(encoding="utf-8")
        .replace("@VERSION@", subset["version"])
        .replace("@SHAPES@", "\n".join(shapes))
        .replace("@CLASSES@", classes)
    )


# ---------------------------------------------------------------- 读取与子命令


def check_shape(name: str, element: str) -> str:
    """确认子元素只有形状标签与几何属性，原样返回。

    Raises:
        IconBuildError: 含有别的标签或属性。
    """
    if SHAPE_PATTERN.fullmatch(element) is None or "'" in element:
        raise IconBuildError(f"图标 {name} 有不认识的内容：{element}")
    return element


def _motion_name(entry: Mapping[str, Any]) -> str:
    return entry.get("motion", entry["shape"])


def _load_map() -> dict[str, dict[str, Any]]:
    icons = json.loads(MAP_FILE.read_text(encoding="utf-8"))
    for name in icons:
        if NAME_PATTERN.fullmatch(name) is None:
            raise IconBuildError(f"图标名只能用小写字母、数字与连字符：{name}")
    return icons


def _direction(text: str) -> list[int]:
    return [int(part) for part in text.split(",")] if text else []


def extract(data_file: Path) -> dict[str, Any]:
    """从完整数据里取出 ``icon_map.json`` 用到的形状与动画。

    Raises:
        IconBuildError: 数据里没有要用的图标或动画。
    """
    data = json.loads(data_file.read_text(encoding="utf-8"))
    icons = _load_map()
    motions: dict[str, dict[str, Any]] = {name: {"css": css} for name, _, css in data["hand"]}
    for name, verb, targets, _, direction, *bbox in data["spec"]:
        motions[name] = {
            "verb": verb,
            "targets": targets or [],
            "direction": _direction(direction),
            "bbox": bbox[0] if bbox else [],
        }
    shape_names = sorted({entry["shape"] for entry in icons.values()})
    motion_names = sorted({_motion_name(entry) for entry in icons.values()})
    missing = [name for name in shape_names if name not in data["icons"]]
    missing += [name for name in motion_names if name not in motions]
    if missing:
        raise IconBuildError(f"数据里没有：{'、'.join(missing)}")
    return {
        "version": data["ver"],
        "shapes": {name: [check_shape(name, element) for element in data["icons"][name]] for name in shape_names},
        "motions": {name: motions[name] for name in motion_names},
    }


def add_shapes(package_dir: Path) -> dict[str, Any]:
    """返回补上缺失形状后的 ``lucide-subset.json`` 内容，不写文件；已有的形状与动画原样保留。

    Args:
        package_dir: 解开的 ``lucide-static`` npm 包目录，含 ``package.json`` 与 ``icons/``。

    Raises:
        IconBuildError: 包的版本不同，或图标含有不认识的内容、没有子元素。
        OSError: 包里没有要用的图标。
    """
    subset = json.loads(SUBSET_FILE.read_text(encoding="utf-8"))
    version = json.loads((package_dir / "package.json").read_text(encoding="utf-8"))["version"]
    if version != subset["version"]:
        raise IconBuildError(f"版本不同：包是 {version}，入库的是 {subset['version']}")
    shapes: dict[str, list[str]] = dict(subset["shapes"])
    for name in sorted({entry["shape"] for entry in _load_map().values()} - shapes.keys()):
        source = (package_dir / "icons" / f"{name}.svg").read_text(encoding="utf-8")
        elements = [SELF_CLOSING_PATTERN.sub("/>", element) for element in SVG_ELEMENT_PATTERN.findall(source)]
        if not elements:
            raise IconBuildError(f"图标 {name} 里没有形状")
        shapes[name] = [check_shape(name, element) for element in elements]
    return {**subset, "shapes": dict(sorted(shapes.items()))}


def build() -> Artifacts:
    """由入库的 ``lucide-subset.json`` 生成模板与样式表的全文，不写文件。

    Raises:
        IconBuildError: 数据有误或用到没移植的原型。
    """
    icons = _load_map()
    subset = json.loads(SUBSET_FILE.read_text(encoding="utf-8"))
    return Artifacts(_build_template(icons, subset), _build_stylesheet(icons, subset))


def _write_subset(subset: Mapping[str, Any]) -> None:
    SUBSET_FILE.write_text(json.dumps(subset, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _run_extract(arguments: argparse.Namespace) -> None:
    _write_subset(extract(arguments.data))


def _run_add_shapes(arguments: argparse.Namespace) -> None:
    _write_subset(add_shapes(arguments.package))


def _run_build(_: argparse.Namespace) -> None:
    artifacts = build()
    TEMPLATE_FILE.write_text(artifacts.template, encoding="utf-8")
    STYLESHEET_FILE.write_text(artifacts.stylesheet, encoding="utf-8")


def main(argv: Sequence[str] | None = None) -> int:
    """命令行入口，返回退出码：0 成功，1 失败；用法错误由 ``argparse`` 以 2 退出。"""
    parser = argparse.ArgumentParser(description="生成图标模板与动画样式")
    commands = parser.add_subparsers(required=True)
    extract_command = commands.add_parser("extract", help="从完整数据取出用到的图标")
    extract_command.add_argument("data", type=Path, help="「Icons in motion」的 data.json")
    extract_command.set_defaults(handler=_run_extract)
    add_command = commands.add_parser("add-shapes", help="从官方 SVG 补上缺的形状")
    add_command.add_argument("package", type=Path, help="解开的 lucide-static 包目录")
    add_command.set_defaults(handler=_run_add_shapes)
    commands.add_parser("build", help="生成模板与样式表").set_defaults(handler=_run_build)
    arguments = parser.parse_args(argv)
    try:
        arguments.handler(arguments)
    except (IconBuildError, OSError, ValueError, KeyError) as error:
        print(f"build_icons: {error!r}", file=sys.stderr)  # rule-ignore 命令行工具的出错信息
        return EXIT_FAILED
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
