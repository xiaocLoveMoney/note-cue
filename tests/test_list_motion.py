"""列表、提示条、详情与延后菜单的动效：只检查脚本与样式之间靠约定对上的地方，实际效果在浏览器里看。"""

import re

from note_cue.api.deps import STATIC_DIR, TEMPLATE_DIR
from tests.test_list_pages import list_web  # noqa: F401 -- 夹具按名字注入

LIVE = (STATIC_DIR / "js" / "live.js").read_text(encoding="utf-8")
BULK = (STATIC_DIR / "js" / "bulk.js").read_text(encoding="utf-8")
SNOOZE = (STATIC_DIR / "js" / "snooze.js").read_text(encoding="utf-8")


def _css(name: str) -> str:
    return (STATIC_DIR / "css" / f"{name}.css").read_text(encoding="utf-8")


def _function(source: str, name: str) -> str:
    """脚本里某个函数的源码（按本项目的两格缩进找结尾）。"""
    start = source.index(f"function {name}(")
    return source[start : source.index("\n  }\n", start)]


def test_rows_move_through_the_shared_motion_script() -> None:
    assert "motion.flip(" in _function(LIVE, "moveRows")
    for name in ("mark", "unmark"):
        assert "moveRows(" in _function(LIVE, name), name
    # 换掉一块之前先把里面的动画收尾
    swap = _function(LIVE, "swap")
    assert swap.index("settle(") < swap.index("replace()")


def test_swap_waits_only_for_running_motion() -> None:
    wait = _function(LIVE, "swapMillisLeft")
    assert "MOTION_ATTRIBUTE" in wait and "document.hidden" in wait and "queuedCount" in wait
    # 上限取自 token，不在脚本里另写一个数
    assert '"--duration-base"' in LIVE
    # 新操作、离开页面时马上落地，不让提交或跳转等它
    for name in ("flush", "enqueue", "undoStaged", "sendNow"):
        assert "landHeld()" in _function(LIVE, name), name


def test_undo_countdown_has_one_duration() -> None:
    assert LIVE.count("8000") == 1
    assert '"--undo-duration", UNDO_MILLIS + "ms"' in LIVE
    front = _css("front")
    rule = re.search(r"\.snackbar\[data-countdown\]::after \{([^}]*)\}", front)
    assert rule is not None and "animation: undo-countdown var(--undo-duration) linear" in rule.group(1)
    assert '"data-countdown"' in LIVE


def test_snackbar_keyframes_are_only_a_fallback() -> None:
    front = _css("front")
    fallback = "html:not([data-motion]) .snackbar[data-snackbar]:not([hidden])"
    # 有动画、关掉动画各一次；同一个元素不能同时跑样式动画和 GSAP
    assert front.count(fallback) == 2
    # 正在退场时 hidden 还是 false，不能拿它当「是否正在显示」
    assert "snackbar.hidden &&" not in LIVE and "element.hidden)" not in LIVE


def test_bulk_bar_fades_only_when_switching() -> None:
    assert '"data-bulk-switched"' in BULK
    assert ".mail[data-bulk-switched] :is(.bulk-actions, .mail-idle)" in _css("list")


def test_snooze_menu_is_measured_at_full_size() -> None:
    assert SNOOZE.count("MEASURING_ATTRIBUTE") == 3
    assert "details.snooze[open] > .snooze-panel[data-measuring] { animation: none; }" in _css("snooze")


def test_detail_fades_only_when_the_item_changes() -> None:
    assert '"data-refreshed"' in LIVE
    assert "[data-refreshed] .detail" in _css("detail")


def test_section_titles_move_with_rows() -> None:
    source = (TEMPLATE_DIR / "lists" / "list.html").read_text(encoding="utf-8")
    assert '<h2 class="mail-section-title" data-flip="section-{{ section.bucket }}">' in source


def test_day_strip_is_a_twelve_column_scroller() -> None:
    css = _css("day-strip")
    # 默认今天 9 格、明天露出 3 格；滚过去后明天 9 格
    assert "--grid-columns: 12; --today-columns: 9; --peek-columns: 3; --tomorrow-columns: 9;" in css
    assert "scroll-snap-type: x mandatory" in css and "scroll-snap-align: start" in css
    # 平滑滚动也是动效，要能关掉；脚本不能绕过样式自己指定
    reduced = css.split("@media (prefers-reduced-motion: reduce)", 1)[1]
    assert css.count("scroll-behavior: smooth") == 1
    assert ".day-scroller { scroll-behavior: auto; }" in reduced
    assert "behavior:" not in (STATIC_DIR / "js" / "day-strip.js").read_text(encoding="utf-8")


async def test_empty_list_shows_an_icon_once(list_web) -> None:  # noqa: F811 -- 夹具按名字注入
    client, _, _ = list_web
    page = await client.get("/inbox?urgency=board_only")
    empty = re.search(r'<p class="empty-state">\s*<svg class="icon icon-[\w-]+ is-playing".*?</p>', page.text, re.S)
    assert empty is not None and "icon-loop" not in empty.group(0)


async def test_search_without_results_shows_the_search_icon(list_web) -> None:  # noqa: F811 -- 夹具按名字注入
    client, _, _ = list_web
    page = await client.get("/search", params={"q": "<b>不存在的词</b>"})
    empty = re.search(r'<p class="empty-state">(.*?)</p>', page.text, re.S)
    assert empty is not None and empty.group(1).startswith('<svg class="icon icon-search is-playing"')
    # 搜索词照旧转义，文案不变
    text = "没有找到与「&lt;b&gt;不存在的词&lt;/b&gt;」相关的事务。只查标题和摘要，换个更短的词试试。"
    assert empty.group(1).endswith(f"</svg>{text}")
