"""看板日历页：块的列 / 起始格 / 跨度、重叠并排、截止行、原定时间块、翻页、非法日期、已忽略开关、CSP、转义。"""

import ast
import re
import secrets
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest

from note_cue.api import deps
from note_cue.api.app import create_app
from note_cue.app_context import build_context
from note_cue.clock import from_local
from note_cue.config import Settings
from note_cue.consts.calendar_view_consts import LANE_GRID_COLUMNS, MAX_LANES, MAX_SLOT_SPAN, SLOT_COUNT
from note_cue.consts.item_consts import ItemCategory, ItemStatus, Urgency
from note_cue.consts.time_consts import DEFAULT_TIMEZONE
from note_cue.consts.web_consts import CalendarView
from note_cue.dao import item_dao
from note_cue.model.orm import GroupInfo, NoticeItem
from note_cue.service import calendar_view_service, dashboard_service
from note_cue.service.calendar_view_service import CalendarViewService, SlotRange, assign_lanes, slot_range
from note_cue.service.dashboard_service import DashboardService
from note_cue.service.user_settings_service import UiPreferences
from tests.fakes import ScriptedCompleter
from tests.test_web import _login, ensure_owner

TZ = ZoneInfo(DEFAULT_TIMEZONE)
GROUP_ID = 900000001
YEAR = 2026
NOW_LOCAL = datetime(YEAR, 12, 18, 10, 48, tzinfo=TZ)
"""固定的「现在」：周五。这一周是 12月14日（周一）到 20 日。"""
NOW = from_local(NOW_LOCAL, TZ)
CSS_PATH = Path(__file__).parent.parent / "src/note_cue/api/static/css/calendar.css"
SERVICE_PATH = Path(calendar_view_service.__file__)
CSRF_PATTERN = re.compile(r'name="csrf_token" value="([^"]+)"')
INLINE_PATTERN = re.compile(r"<style|\sstyle=|\son[a-z]+=|<script(?![^>]*\bsrc=)[^>]*>")
XSS_TITLE = "<b>班会</b><script>alert(1)</script>"


def _at(day: int, hour: int, minute: int = 0, *, month: int = 12, year: int = YEAR) -> int:
    return from_local(datetime(year, month, day, hour, minute, tzinfo=TZ), TZ)


def _item(title: str, **fields) -> NoticeItem:
    values = dict(
        title=title,
        category=ItemCategory.MEETING,
        urgency=Urgency.DIGEST,
        fingerprint=secrets.token_hex(8),
        group_id=GROUP_ID,
        confidence=0.9,
        status=ItemStatus.PENDING,
        gmt_create=NOW,
        gmt_modified=NOW,
    )
    return NoticeItem(**{**values, **fields})


async def _add(session_factory, *items: NoticeItem, with_group: bool = True) -> None:
    """把事务记到 owner 名下（没有 owner 时现建）；``with_group`` 时一并建好虚构群。"""
    owner_id = await ensure_owner(session_factory)
    async with session_factory() as session:
        if with_group:
            session.add(
                GroupInfo(
                    user_id=owner_id,
                    group_id=GROUP_ID,
                    name="虚构群",
                    note="班级群",
                    tier="full",
                    gmt_create=NOW,
                    gmt_modified=NOW,
                )
            )
        for item in items:
            item.user_id = owner_id
        session.add_all(items)
        await session.commit()


@pytest.fixture(autouse=True)
def fixed_now(monkeypatch: pytest.MonkeyPatch) -> None:
    """日历页、看板快照与模板里的相对时间文案（「今天 18:00」）共用同一个固定的「现在」，不随真实日期变化。"""
    monkeypatch.setattr(dashboard_service, "now_millis", lambda: NOW)
    monkeypatch.setattr(deps, "now_millis", lambda: NOW)


async def _page(session_factory, anchor: date | None = None, *, is_showing_ignored: bool = False):
    owner_id = await ensure_owner(session_factory)
    snapshot = await DashboardService(session_factory, TZ).snapshot(owner_id)
    service = CalendarViewService(session_factory, TZ)
    return await service.page(
        owner_id, CalendarView.WEEK, anchor, is_showing_ignored=is_showing_ignored, snapshot=snapshot
    )


def _blocks(page):
    return [block for day in page.week for block in day.blocks]


# ---------------- 纯函数：格子与车道 ----------------


@pytest.mark.parametrize(
    ("hour", "minute", "expected"),
    [
        (14, 0, SlotRange(15, 2, False)),
        (14, 15, SlotRange(15, 3, False)),
        (7, 0, SlotRange(1, 2, False)),
        (22, 0, SlotRange(31, 2, False)),
        (22, 30, SlotRange(32, 1, True)),
        (6, 30, SlotRange(1, 1, True)),
        (5, 0, SlotRange(1, 1, True)),
        (23, 30, SlotRange(SLOT_COUNT, 1, True)),
    ],
)
def test_slot_range_rounds_and_clamps(hour: int, minute: int, expected: SlotRange) -> None:
    assert slot_range(datetime(YEAR, 12, 18, hour, minute, tzinfo=TZ), 60) == expected


def test_assign_lanes_puts_overlaps_side_by_side() -> None:
    ranges = [SlotRange(15, 2, False), SlotRange(16, 2, False), SlotRange(17, 2, False), SlotRange(25, 2, False)]
    # 第三块与第二块重叠、与第一块不重叠，复用第一条车道；最后一块自成一簇
    assert assign_lanes(ranges) == [(1, 2), (2, 2), (1, 2), (1, 1)]


def test_assign_lanes_collapses_overflow_instead_of_stacking() -> None:
    """C-12：同一时刻超过 MAX_LANES 个块时，多出来的收起（车道 0），留最后一条车道给「+N」。"""
    lanes = assign_lanes([SlotRange(10, 2, False)] * (MAX_LANES + 2))
    visible = [(lane, count) for lane, count in lanes if lane]
    assert visible == [(lane, MAX_LANES) for lane in range(1, MAX_LANES)]
    assert sum(1 for lane, _ in lanes if lane == 0) == 3


def test_css_defines_every_position_class() -> None:
    css = CSS_PATH.read_text(encoding="utf-8")
    names = [f"slot-start-{n}" for n in range(1, SLOT_COUNT + 1)]
    names += [f"slot-span-{n}" for n in range(1, MAX_SLOT_SPAN + 1)]
    names += [f"lane-{c}-{lane}" for c in range(1, MAX_LANES + 1) for lane in range(1, c + 1)]
    assert [name for name in names if not re.search(rf"\.{name}\s*\{{", css)] == []
    assert f"repeat({SLOT_COUNT}," in css
    assert f"repeat({LANE_GRID_COLUMNS}," in css


# ---------------- 服务：排进这一周 ----------------


async def test_block_column_slot_and_span(session_factory) -> None:
    await _add(session_factory, _item("班会", start_at=_at(16, 14), location="A301"))
    page = await _page(session_factory)
    assert page.days[0] == date(YEAR, 12, 14)
    (block,) = _blocks(page)
    assert (block.column, block.slots.start, block.slots.span) == (3, 15, 2)
    assert block.time_text == "14:00 – 15:00"
    assert block.position_class == "slot-start-15 slot-span-2 lane-1-1"
    assert page.week[2].entries[0].view.item.title == "班会"


async def test_overlapping_blocks_on_same_day_get_lanes(session_factory) -> None:
    await _add(
        session_factory,
        _item("甲", start_at=_at(17, 9)),
        _item("乙", start_at=_at(17, 9, 30)),
        _item("丙", start_at=_at(18, 9, 30)),
    )
    page = await _page(session_factory)
    thursday = {block.view.item.title: (block.lane, block.lane_count) for block in page.week[3].blocks}
    assert thursday == {"甲": (1, 2), "乙": (2, 2)}
    assert [(block.lane, block.lane_count) for block in page.week[4].blocks] == [(1, 1)]


async def test_early_and_late_blocks_clamp_but_keep_real_time(session_factory) -> None:
    await _add(session_factory, _item("早", start_at=_at(15, 5)), _item("晚", start_at=_at(15, 23, 30)))
    blocks = {block.view.item.title: block for block in _blocks(await _page(session_factory))}
    assert blocks["早"].slots == SlotRange(1, 1, True)
    assert blocks["早"].time_text == "05:00 – 06:00"
    assert blocks["晚"].slots == SlotRange(SLOT_COUNT, 1, True)
    assert blocks["晚"].time_text == "23:30 – 00:30"


async def test_deadline_only_goes_to_all_day_row(session_factory) -> None:
    await _add(session_factory, _item("交作业", category=ItemCategory.DEADLINE, deadline_at=_at(19, 12)))
    page = await _page(session_factory)
    assert not _blocks(page)
    (chip,) = page.week[5].deadlines
    assert (chip.column, chip.time_text, chip.is_ghost) == (6, "12:00", False)
    assert page.week[5].entries[0].time_text == "截止 12:00"


async def test_previous_start_ghost_only_when_in_same_week(session_factory) -> None:
    await _add(
        session_factory,
        _item("改到本周", start_at=_at(18, 14), previous_start_at=_at(16, 14), reschedule_count=1),
        _item("从上周改来", start_at=_at(17, 10), previous_start_at=_at(9, 10), reschedule_count=1),
        _item("旧数据", start_at=_at(15, 10), reschedule_count=2),
    )
    page = await _page(session_factory)
    assert [(block.view.item.title, block.column) for block in _blocks(page) if block.is_ghost] == [("改到本周", 3)]
    real = sorted(block.view.item.title for block in _blocks(page) if not block.is_ghost)
    assert real == ["从上周改来", "改到本周", "旧数据"]

    previous_week = await _page(session_factory, date(YEAR, 12, 9))
    ghosts = [(block.view.item.title, block.column) for block in _blocks(previous_week) if block.is_ghost]
    assert ghosts == [("从上周改来", 3)]
    assert not [block for block in _blocks(previous_week) if not block.is_ghost]


async def test_previous_deadline_ghost_chip(session_factory) -> None:
    await _add(session_factory, _item("交表", deadline_at=_at(18, 17), previous_deadline_at=_at(17, 12)))
    page = await _page(session_factory)
    assert [(chip.column, chip.is_ghost) for day in page.week for chip in day.deadlines] == [(4, True), (5, False)]


async def test_now_marker_only_in_current_week(session_factory) -> None:
    await _add(session_factory)
    page = await _page(session_factory)
    assert page.now_marker is not None
    assert (page.now_marker.column, page.now_marker.slot, page.now_marker.text) == (5, 8, "10:48")
    assert page.is_current_week
    other = await _page(session_factory, date(YEAR, 12, 25))
    assert other.now_marker is None
    assert not other.is_current_week


async def test_week_navigation_and_year_limits(session_factory) -> None:
    await _add(session_factory)
    page = await _page(session_factory, date(YEAR + 1, 1, 1))
    assert page.days[0] == date(YEAR, 12, 28)
    assert page.title == "2026年12月 – 2027年1月"
    assert (page.previous_day, page.next_day) == (date(YEAR, 12, 21), date(YEAR + 1, 1, 4))
    assert (await _page(session_factory, date(2000, 1, 5))).previous_day is None
    assert (await _page(session_factory, date(2099, 12, 31))).next_day is None


async def test_ignored_items_only_when_enabled(session_factory) -> None:
    await _add(session_factory, _item("已忽略", start_at=_at(16, 10), status=ItemStatus.IGNORED))
    assert not _blocks(await _page(session_factory))
    (block,) = _blocks(await _page(session_factory, is_showing_ignored=True))
    assert block.is_ignored


async def test_pending_panel_heatmap_and_next(session_factory) -> None:
    await _add(
        session_factory,
        _item("未定"),
        _item("考试", category=ItemCategory.EXAM, start_at=_at(8, 9, month=1, year=YEAR + 1), status="confirmed"),
        _item("班会", start_at=_at(18, 14)),
        _item("远期", start_at=_at(20, 9, month=2, year=YEAR + 1)),
    )
    page = await _page(session_factory)
    assert [view.item.title for view in page.pending] == ["班会", "远期", "未定"]
    assert page.next_view is not None and page.next_view.item.title == "班会"
    labels = [week.label for week in page.heatmap]
    assert labels == ["12月14日 – 20", "12月21日 – 27", "12月28日 – 1月3日", "1月4日 – 10"]
    friday = page.heatmap[0].cells[4]
    assert (friday.is_today, friday.category, friday.level) == (True, ItemCategory.MEETING, 1)
    exam_day = page.heatmap[3].cells[4]
    assert (exam_day.day, exam_day.category) == (date(YEAR + 1, 1, 8), ItemCategory.EXAM)


# ---------------- 路由与页面 ----------------


@pytest.fixture
async def web(tmp_path: Path, database_url: str, session_factory, monkeypatch: pytest.MonkeyPatch):
    login_value = secrets.token_urlsafe(16)
    overrides = {
        "database_url": database_url,
        "profile_path": tmp_path / "missing-profile.yaml",
        "groups_path": tmp_path / "missing-groups.yaml",
        "dashboard_password": login_value,
        "session_secret": secrets.token_urlsafe(32),
        "calendar_token": secrets.token_urlsafe(16),
    }
    settings = Settings(_env_file=None, **overrides)
    owner_id = await ensure_owner(session_factory, settings)
    context = build_context(settings, completer=ScriptedCompleter(["{}"]), notifiers=[], operator_id=owner_id)
    await _add(
        context.session_factory,
        _item(XSS_TITLE, start_at=_at(18, 14), location="A301", previous_start_at=_at(16, 14), reschedule_count=1),
        _item("补交成绩单", category=ItemCategory.DEADLINE, deadline_at=_at(17, 12)),
        _item("被忽略的讲座", start_at=_at(15, 19), status=ItemStatus.IGNORED),
    )
    transport = httpx.ASGITransport(app=create_app(context))
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            await _login(client)
            yield client, context
    finally:
        await context.close()


async def test_week_page_renders_blocks_without_inline_styles(web) -> None:
    client, _ = web
    response = await client.get("/calendar?date=2026-12-16")
    assert response.status_code == 200
    html = response.text
    assert not INLINE_PATTERN.search(html)
    assert "<b>班会</b>" not in html and "&lt;b&gt;班会&lt;/b&gt;" in html
    assert "slot-start-15 slot-span-2 lane-1-1" in html
    assert "data-ghost" in html and "原定时间" in html
    assert "补交成绩单" in html and "全天 / 截止" in html
    assert 'id="cal-now"' in html and "10:48" in html
    assert 'name="return_to" value="calendar"' in html
    assert "被忽略的讲座" not in html
    assert "/static/js/calendar.js" in html


async def test_agenda_view_groups_by_day(web) -> None:
    client, _ = web
    html = (await client.get("/calendar?view=agenda&date=2026-12-16")).text
    assert "agenda-day" in html and "没有事务" in html
    assert not INLINE_PATTERN.search(html)
    assert "cal-event" not in html


async def test_navigation_links_keep_view(web) -> None:
    client, _ = web
    html = (await client.get("/calendar?view=agenda&date=2026-12-16")).text
    links = re.findall(r'href="(/calendar\?[^"]+)"', html)
    assert any("view=agenda" in link and "date=2026-12-07" in link for link in links)
    assert any("view=agenda" in link and "date=2026-12-21" in link for link in links)


@pytest.mark.parametrize("value", ["2026-13-01", "abc", "1999-12-31", "2100-01-01", "0001-01-01", "9999-12-31"])
async def test_bad_dates_return_400(web, value: str) -> None:
    client, _ = web
    assert (await client.get(f"/calendar?date={value}")).status_code == 400


async def test_ignored_toggle_shows_struck_items(web) -> None:
    client, context = web
    await context.user_settings.update_ui_preferences(
        context.operator_id, UiPreferences(is_calendar_showing_ignored=True)
    )
    html = (await client.get("/calendar?date=2026-12-16")).text
    assert "被忽略的讲座" in html and "data-ignored" in html


FORM_PATTERN = re.compile(r'<form method="post" action="/items/(\d+)/feedback".*?</form>', re.S)
HIDDEN_PATTERN = re.compile(r'<input type="hidden" name="([a-z_]+)" value="([^"]*)">')


@pytest.mark.parametrize(
    ("view", "anchor", "expected_date"),
    [("week", "2026-12-23", "2026-12-21"), ("agenda", "2026-12-16", "2026-12-14")],
)
async def test_feedback_returns_to_same_view_and_week(web, view: str, anchor: str, expected_date: str) -> None:
    client, context = web
    await _add(context.session_factory, _item("下周的讲座", start_at=_at(22, 15)), with_group=False)
    html = (await client.get(f"/calendar?view={view}&date={anchor}")).text
    forms = FORM_PATTERN.findall(html)
    assert forms
    blocks = [match.group(0) for match in FORM_PATTERN.finditer(html)]
    for block in blocks:
        fields = dict(HIDDEN_PATTERN.findall(block))
        assert (fields["return_to"], fields["return_view"], fields["return_date"]) == ("calendar", view, expected_date)
    # 待确认面板和展开卡片里的表单都带同样的字段；随便挑一个「忽略」提交，应回到同一视图同一周
    target = next(match for match in FORM_PATTERN.finditer(html) if 'value="irrelevant"' in match.group(0))
    response = await client.post(
        f"/items/{target.group(1)}/feedback", data=dict(HIDDEN_PATTERN.findall(target.group(0)))
    )
    assert response.status_code == 303
    location = response.headers["location"]
    assert location.startswith("/calendar?")
    assert f"view={view}" in location and f"date={expected_date}" in location


async def test_toolbar_marks_current_view_and_today(web) -> None:
    client, _ = web
    html = (await client.get("/calendar?view=agenda&date=2026-12-16")).text
    assert re.findall(r'<a class="cal-view"[^>]*aria-current="page"[^>]*>([^<]+)</a>', html) == ["日程"]
    assert re.search(r'<a class="pk-btn cal-today"[^>]*href="/calendar\?view=agenda"', html)
    assert "（今天）" in html
    assert 'aria-label="上一周"' in html and 'aria-label="下一周"' in html


async def test_week_arrow_at_year_limit_is_not_a_link(web) -> None:
    client, _ = web
    html = (await client.get("/calendar?date=2000-01-05")).text
    assert 'aria-label="上一周"' not in html and 'aria-label="下一周"' in html
    assert '<span class="icon-btn" aria-disabled="true">' in html


async def test_side_panel_opener_is_plain_link_without_js(web) -> None:
    """没有脚本时，图标条与手机抽屉里的「日程概览」都是到 /panel 整页的链接；面板默认收着。"""
    client, _ = web
    html = (await client.get("/calendar")).text
    openers = re.findall(r'<a [^>]*data-panel-open="agenda"[^>]*>', html)
    assert len(openers) == 2
    assert all('href="/panel"' in opener for opener in openers)
    assert re.search(r"<aside [^>]*data-side-panel[^>]*\shidden>", html)
    assert "/static/js/side-panel.js" in html and "/static/css/panel.css" in html
    panel_page = (await client.get("/panel")).text
    assert "data-panel-body" in panel_page and "data-side-panel" not in panel_page


# ---------------- 审查修复：C-8 / C-12 / P-4 / P-9 / R-2 ----------------


async def test_start_and_deadline_in_same_week_both_show(session_factory) -> None:
    """C-8：周二开始、周四截止，开始块和截止条都要画；热力条两天都算。"""
    await _add(session_factory, _item("社团招新", start_at=_at(15, 10), deadline_at=_at(17, 18)))
    page = await _page(session_factory)
    assert [(block.column, block.is_ghost) for block in _blocks(page)] == [(2, False)]
    assert [(chip.column, chip.time_text) for day in page.week for chip in day.deadlines] == [(4, "18:00")]
    assert [entry.time_text for entry in page.week[1].entries] == ["10:00 – 11:00"]
    assert [entry.time_text for entry in page.week[3].entries] == ["截止 18:00"]
    cells = page.heatmap[0].cells
    assert (cells[1].count, cells[3].count) == (1, 1)


async def test_overflow_blocks_collapse_into_more_entry(session_factory) -> None:
    """C-12：同一时刻 6 个块，只画 3 个加一个「+3」，互不完全重叠。"""
    await _add(session_factory, *[_item(f"讲座{index}", start_at=_at(16, 14)) for index in range(MAX_LANES + 2)])
    page = await _page(session_factory)
    day = page.week[2]
    assert len(day.blocks) == MAX_LANES - 1
    (overflow,) = day.overflows
    assert overflow.count == 3
    assert {block.view.item.title for block in overflow.blocks} | {block.view.item.title for block in day.blocks} == {
        f"讲座{index}" for index in range(MAX_LANES + 2)
    }
    lanes = [block.lane for block in day.blocks] + [overflow.lane]
    assert sorted(lanes) == list(range(1, MAX_LANES + 1))
    assert overflow.position_class == f"slot-start-15 slot-span-2 lane-{MAX_LANES}-{MAX_LANES}"


async def test_calendar_request_loads_active_items_once(web, monkeypatch: pytest.MonkeyPatch) -> None:
    """P-4：一次 /calendar 请求只查一次活跃事务（导航计数与待确认面板共用看板快照）。"""
    client, _ = web
    calls: list[int] = []
    original = item_dao.list_active

    async def counting(session, *args, **kwargs):
        calls.append(args)
        return await original(session, *args, **kwargs)

    monkeypatch.setattr(item_dao, "list_active", counting)
    assert (await client.get("/calendar")).status_code == 200
    assert len(calls) == 1


def test_motion_respects_reduced_motion() -> None:
    """P-9：calendar.css 里每条带过渡或动画的规则，在 prefers-reduced-motion 下都关掉。"""
    css = re.sub(r"/\*.*?\*/", "", CSS_PATH.read_text(encoding="utf-8"), flags=re.S)
    reduced = "".join(re.findall(r"@media \(prefers-reduced-motion: reduce\) \{(.*?)\n\}", css, re.S))
    animated = [
        selector.strip()
        for selector, body in re.findall(r"([^{}@]+)\{([^{}]*)\}", css)
        if re.search(r"\b(transition|animation)\s*:", body) and "none" not in body
    ]
    assert animated
    assert [selector for selector in animated if selector not in reduced] == []


def test_motion_uses_tokens_and_known_keyframes() -> None:
    """时长只用 token；用到的关键帧都有定义；带 data-item 的行不写动画，免得与 motion.js 的补位打架。"""
    css = re.sub(r"/\*.*?\*/", "", CSS_PATH.read_text(encoding="utf-8"), flags=re.S)
    icons = CSS_PATH.with_name("icons-motion.css").read_text(encoding="utf-8")
    rules = re.findall(r"([^{}@]+)\{([^{}]*)\}", css)
    motions = [
        (selector.strip(), motion)
        for selector, body in rules
        for motion in re.findall(r"\b(?:transition|animation)\s*:\s*([^;]+)", body)
        if motion.strip() != "none"
    ]
    assert [motion for _, motion in motions if re.search(r"\d+m?s\b|cubic-bezier", motion)] == []
    names = re.findall(r"\banimation\s*:\s*(?!none)([\w-]+)", css)
    assert {"view-in", "view-refresh", "today-in", "card-in", "icon-flag-f", "icon-calendar-h"} == set(names)
    assert [name for name in names if f"@keyframes {name} " not in css + icons] == []
    # 写在 [open] 上才会每次展开都播；收起的卡片在浏览器里也算有样式，写在 .event-card 上只播得到一次
    assert [selector for selector, motion in motions if "card-in" in motion] == [".cal-pop[open] > .event-card"]
    assert [
        selector
        for selector, body in rules
        if re.search(r"\.(?:agenda-entry|pending-card)$", selector.strip()) and "animation:" in body
    ] == []


async def test_calendar_fills_what_is_left_below_the_bars(web) -> None:
    """宽屏下日历占满公告条、提示条之外的高度，网格自己滚动；规则不依赖上面有几行，手机上不生效。"""
    css = re.sub(r"/\*.*?\*/", "", CSS_PATH.read_text(encoding="utf-8"), flags=re.S)
    wide = "".join(re.findall(r"@media \(min-width: 769px\) \{(.*?)\n\}", css, re.S))
    page_rule = re.search(r"\.content\.content-fill:has\(> \.cal-frame\) \{([^}]*)\}", wide).group(1)
    frame_rule = re.search(r"\.content-fill > \.cal-frame \{([^}]*)\}", wide).group(1)
    assert (
        "display: flex" in page_rule and "flex-direction: column" in page_rule and "grid-template-rows" not in page_rule
    )
    assert "flex: 1" in frame_rule and "min-height: 0" in frame_rule
    assert css.count(":has(> .cal-frame)") == 1
    client = web[0]
    for params in ({}, {"view": "agenda"}, {"bulk_notice": "starred"}):
        main = (await client.get("/calendar", params=params)).text.split('<main class="content content-fill"', 1)[1]
        # 选择器要求 .cal-frame 是 main 的直接子级：它前面的容器都已经闭合
        before = main.split('<div class="cal-frame">', 1)[0]
        assert before.count("<div") == before.count("</div>"), params


def test_public_functions_have_docstrings() -> None:
    """R-2：日历服务里所有不以下划线开头的函数（含内部函数）都有 docstring。"""
    tree = ast.parse(SERVICE_PATH.read_text(encoding="utf-8"))
    missing = [
        node.name
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        and not node.name.startswith("_")
        and not ast.get_docstring(node)
    ]
    assert missing == []


async def test_overflow_entry_renders_without_js(web) -> None:
    """C-12：「+N」用 <details> 展开，被收起的事务都能看到。"""
    client, context = web
    items = [_item(f"并发讲座{index}", start_at=_at(16, 9)) for index in range(MAX_LANES + 1)]
    await _add(context.session_factory, *items, with_group=False)
    html = (await client.get("/calendar?date=2026-12-16")).text
    assert re.search(r'<details class="cal-pop cal-event cal-more[^"]*"', html)
    assert "+2" in html
    assert all(f"并发讲座{index}" in html for index in range(MAX_LANES + 1))
    assert not INLINE_PATTERN.search(html)


async def test_reschedule_compare_line_only_when_something_moved(web) -> None:
    """改期对比行：开始没变只改了截止时只比截止；两边都没变时不留空行。"""
    client, context = web
    await _add(
        context.session_factory,
        _item(
            "只改截止",
            start_at=_at(16, 9),
            previous_start_at=_at(16, 9),
            deadline_at=_at(19, 18),
            previous_deadline_at=_at(18, 18),
            reschedule_count=1,
        ),
        _item("没有变化", start_at=_at(17, 9), previous_start_at=_at(17, 9), reschedule_count=1),
        with_group=False,
    )
    html = (await client.get("/calendar?date=2026-12-16")).text
    assert not re.search(r'<p class="event-card-line">\s*</p>', html)
    compares = re.findall(r'<span class="reschedule-compare[^"]*">(.*?)</span>\s*</p>', html, re.S)
    texts = [re.sub(r"<[^>]+>", " ", compare) for compare in compares]
    assert not [text for text in texts if "12月16日 09:00" in text]
    assert [text for text in texts if "今天 18:00" in text and "明天 18:00" in text]


async def test_pending_panel_and_next_survive_truncated_snapshot(session_factory, monkeypatch) -> None:
    """快照被截断时：面板标题用真实的待确认总数，「下一件事」仍是最近的未来事务。"""
    monkeypatch.setattr(dashboard_service, "MAX_AGENDA_ITEMS", 2)
    await _add(
        session_factory,
        _item("早就过了一", start_at=_at(1, 9)),
        _item("早就过了二", start_at=_at(2, 9)),
        _item("早就过了三", start_at=_at(3, 9)),
        _item("下周的会", start_at=_at(22, 9), status=ItemStatus.CONFIRMED),
        _item("没有时间"),
    )
    page = await _page(session_factory)
    assert page.pending_total == 4
    assert page.is_pending_truncated
    assert len(page.pending) < page.pending_total
    assert page.next_view is not None and page.next_view.item.title == "下周的会"
