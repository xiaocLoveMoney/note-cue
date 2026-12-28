"""时间分组与展示视图的纯函数：固定「现在」与时区，不依赖真实时间。"""

from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from note_cue.clock import from_local
from note_cue.consts.agenda_consts import BUCKET_ORDER
from note_cue.consts.item_consts import ItemCategory, ItemOrigin, ItemStatus, Urgency
from note_cue.consts.time_consts import MILLIS_PER_HOUR, MILLIS_PER_MINUTE, MILLIS_PER_SECOND
from note_cue.consts.web_consts import AgendaBucket, TimeTone
from note_cue.labels import SOURCE_LABELS
from note_cue.model.orm import NoticeItem
from note_cue.service.agenda import (
    anchor_time,
    bucket_of,
    build_day_strip,
    build_rail,
    build_view,
    countdown_text,
    detail_week,
    format_moment,
    group_into_sections,
    month_grid,
    next_upcoming,
    relative_time,
    timeline,
    week_of,
    week_strip,
)

TZ = ZoneInfo("Asia/Shanghai")
UTC = ZoneInfo("UTC")
GROUP_ID = 900000001
UNNAMED_GROUP_ID = 900000077
LABELS = {GROUP_ID: "班级群"}


def _at(year: int, month: int, day: int, hour: int = 0, minute: int = 0, tz: ZoneInfo = TZ) -> int:
    return from_local(datetime(year, month, day, hour, minute, tzinfo=tz), tz)


NOW = _at(2026, 12, 16, 10)
"""2026-12-16 周三 10:00（上海）。"""


def _item(
    item_id: int = 1,
    start_at: int | None = None,
    deadline_at: int | None = None,
    category: ItemCategory = ItemCategory.MEETING,
    group_id: int | None = GROUP_ID,
    summary: str = "",
    status: ItemStatus = ItemStatus.PENDING,
    **fields,
) -> NoticeItem:
    return NoticeItem(
        id=item_id,
        title=f"事务 {item_id}",
        summary=summary,
        category=category,
        urgency=Urgency.DIGEST,
        status=status,
        fingerprint=str(item_id),
        group_id=group_id,
        start_at=start_at,
        deadline_at=deadline_at,
        **fields,
    )


# ---- 时间锚点 ----


def test_anchor_without_time() -> None:
    assert anchor_time(_item(), NOW) == (None, False)


def test_anchor_both_upcoming_takes_earliest() -> None:
    start, deadline = NOW + MILLIS_PER_HOUR, NOW + 2 * MILLIS_PER_HOUR
    assert anchor_time(_item(start_at=start, deadline_at=deadline), NOW) == (start, False)
    assert anchor_time(_item(start_at=deadline, deadline_at=start), NOW) == (start, True)


def test_anchor_only_start_passed_takes_deadline() -> None:
    start, deadline = NOW - MILLIS_PER_HOUR, NOW + MILLIS_PER_HOUR
    assert anchor_time(_item(start_at=start, deadline_at=deadline), NOW) == (deadline, True)


def test_anchor_both_passed_takes_latest() -> None:
    start, deadline = NOW - 2 * MILLIS_PER_HOUR, NOW - MILLIS_PER_HOUR
    assert anchor_time(_item(start_at=start, deadline_at=deadline), NOW) == (deadline, True)
    assert anchor_time(_item(start_at=deadline, deadline_at=start), NOW) == (deadline, False)


def test_anchor_exactly_now_counts_as_upcoming() -> None:
    assert anchor_time(_item(start_at=NOW, deadline_at=NOW + MILLIS_PER_HOUR), NOW) == (NOW, False)


# ---- 分组边界 ----


@pytest.mark.parametrize(
    ("now", "anchor", "expected"),
    [
        (NOW, None, AgendaBucket.UNDATED),
        (NOW, _at(2026, 12, 15, 23, 59), AgendaBucket.OVERDUE),
        (NOW, _at(2026, 12, 16, 0, 0), AgendaBucket.TODAY),
        (NOW, _at(2026, 12, 16, 23, 59), AgendaBucket.TODAY),
        (NOW, _at(2026, 12, 17, 0, 0), AgendaBucket.TOMORROW),
        (NOW, _at(2026, 12, 18, 0, 0), AgendaBucket.THIS_WEEK),
        (NOW, _at(2026, 12, 20, 23, 59), AgendaBucket.THIS_WEEK),
        (NOW, _at(2026, 12, 21, 0, 0), AgendaBucket.LATER),
        # 时区：UTC 16:30 已经是上海的第二天
        (NOW, _at(2026, 12, 16, 16, 30, tz=UTC), AgendaBucket.TOMORROW),
        # 今天是周日：明天就是下周一，没有「本周」
        (_at(2026, 12, 20, 9), _at(2026, 12, 20, 22), AgendaBucket.TODAY),
        (_at(2026, 12, 20, 9), _at(2026, 12, 21, 9), AgendaBucket.TOMORROW),
        (_at(2026, 12, 20, 9), _at(2026, 12, 22, 9), AgendaBucket.LATER),
        # 今天是周六：周日是明天，周一跨周
        (_at(2026, 12, 19, 9), _at(2026, 12, 20, 9), AgendaBucket.TOMORROW),
        (_at(2026, 12, 19, 9), _at(2026, 12, 21, 9), AgendaBucket.LATER),
        # 跨年：2026-12-31 是周四，2027-01-03 是周日
        (_at(2026, 12, 31, 9), _at(2027, 1, 1, 9), AgendaBucket.TOMORROW),
        (_at(2026, 12, 31, 9), _at(2027, 1, 3, 23, 59), AgendaBucket.THIS_WEEK),
        (_at(2026, 12, 31, 9), _at(2027, 1, 4, 0, 0), AgendaBucket.LATER),
        (_at(2027, 1, 1, 9), _at(2026, 12, 31, 23, 59), AgendaBucket.OVERDUE),
    ],
)
def test_bucket_boundaries(now: int, anchor: int | None, expected: AgendaBucket) -> None:
    assert bucket_of(anchor, now, TZ) == expected


# ---- 绝对时间与相对时间 ----


@pytest.mark.parametrize(
    ("millis", "expected"),
    [
        (_at(2026, 12, 16, 14), "今天 14:00"),
        (_at(2026, 12, 17, 9, 5), "明天 09:05"),
        (_at(2026, 12, 20, 14), "12月20日 14:00"),
        (_at(2026, 12, 12, 12, 57), "12月12日 12:57"),
        (_at(2027, 1, 5, 9), "1月5日 09:00"),
        (_at(2027, 9, 1, 8), "2027年9月1日 08:00"),
        (_at(2025, 12, 1, 8), "2025年12月1日 08:00"),
    ],
)
def test_format_moment(millis: int, expected: str) -> None:
    assert format_moment(millis, NOW, TZ) == expected


def test_overdue_across_midnight_counts_minutes() -> None:
    """截止昨天 23:59、现在 00:01，只逾期 2 分钟，不能说「逾期 1 天」。"""
    just_after_midnight = _at(2026, 12, 16, 0, 1)
    text, _ = relative_time(_at(2026, 12, 15, 23, 59), just_after_midnight, TZ, is_deadline=True)
    assert text == "逾期 2 分钟"


@pytest.mark.parametrize(
    ("anchor", "is_deadline", "expected"),
    [
        (None, False, ("未定", TimeTone.MUTED)),
        (_at(2026, 12, 14, 18), True, ("逾期 2 天", TimeTone.DANGER)),
        (_at(2026, 12, 15, 9), True, ("逾期 1 天", TimeTone.DANGER)),
        (_at(2026, 12, 15, 23), True, ("逾期 11 小时", TimeTone.DANGER)),
        (NOW - 3 * MILLIS_PER_HOUR, True, ("逾期 3 小时", TimeTone.DANGER)),
        (NOW - 10 * MILLIS_PER_MINUTE, True, ("逾期 10 分钟", TimeTone.DANGER)),
        (NOW - 30 * MILLIS_PER_SECOND, True, ("刚刚逾期", TimeTone.DANGER)),
        (NOW - 3 * MILLIS_PER_HOUR, False, ("已开始", TimeTone.DANGER)),
        (_at(2026, 12, 15, 19), False, ("已开始", TimeTone.DANGER)),
        (_at(2026, 12, 15, 9), False, ("已过 1 天", TimeTone.DANGER)),
        (NOW + 3 * MILLIS_PER_HOUR + 12 * MILLIS_PER_MINUTE, False, ("3 小时 12 分后", TimeTone.ACCENT)),
        (NOW + 45 * MILLIS_PER_MINUTE, True, ("45 分钟后", TimeTone.ACCENT)),
        (NOW + 30 * MILLIS_PER_SECOND, False, ("现在", TimeTone.ACCENT)),
        (_at(2026, 12, 17, 23, 59), False, ("明天", TimeTone.ACCENT)),
        (_at(2026, 12, 21, 8), False, ("还有 5 天", TimeTone.INFO)),
        (_at(2027, 1, 6, 8), True, ("还有 21 天", TimeTone.INFO)),
    ],
)
def test_relative_time(anchor: int | None, is_deadline: bool, expected: tuple[str, TimeTone]) -> None:
    assert relative_time(anchor, NOW, TZ, is_deadline=is_deadline) == expected


# ---- 倒计时 ----


@pytest.mark.parametrize(
    ("delta", "expected"),
    [
        (21 * 24 * MILLIS_PER_HOUR, "21 天"),
        ((2 * 24 + 3) * MILLIS_PER_HOUR + 59 * MILLIS_PER_MINUTE, "2 天 3 小时"),
        (3 * MILLIS_PER_HOUR + 12 * MILLIS_PER_MINUTE, "3 小时 12 分"),
        (3 * MILLIS_PER_HOUR, "3 小时"),
        (45 * MILLIS_PER_MINUTE + 30 * MILLIS_PER_SECOND, "45 分钟"),
        (59 * MILLIS_PER_SECOND, "现在"),
        (0, "现在"),
        (-MILLIS_PER_HOUR, "现在"),
    ],
)
def test_countdown_text(delta: int, expected: str) -> None:
    assert countdown_text(NOW + delta, NOW) == expected


# ---- 展示视图与分组 ----


def test_build_view_texts_and_group_label() -> None:
    view = build_view(_item(deadline_at=_at(2026, 12, 16, 14)), NOW, TZ, LABELS)
    assert view.time_text == "截止 今天 14:00" and view.is_deadline_anchor
    assert (view.bucket, view.relative_text, view.tone) == (AgendaBucket.TODAY, "4 小时后", TimeTone.ACCENT)
    assert view.group_label == "班级群" and not view.is_overdue
    undated = build_view(_item(group_id=UNNAMED_GROUP_ID), NOW, TZ, LABELS)
    assert (undated.time_text, undated.relative_text) == ("无明确时间", "未定")
    assert undated.group_label == "群 *0077" and str(UNNAMED_GROUP_ID) not in undated.group_label


def test_build_view_overdue_forces_bucket_and_tone() -> None:
    # 没有时间的过期事务本该进「无日期」，标记为逾期后强制进「已逾期」
    view = build_view(_item(), NOW, TZ, LABELS, is_overdue=True)
    assert (view.bucket, view.tone, view.is_overdue) == (AgendaBucket.OVERDUE, TimeTone.DANGER, True)


def test_build_view_states() -> None:
    fresh = build_view(_item(summary="第一行\n  第二行"), NOW, TZ, LABELS)
    assert fresh.is_unread and not fresh.is_snoozed and not fresh.is_resurfaced and not fresh.is_manual
    assert (fresh.snooze_text, fresh.snippet) == ("", "第一行 第二行")
    assert not build_view(_item(read_at=NOW), NOW, TZ, LABELS).is_unread

    snoozed = build_view(_item(read_at=NOW, snoozed_until=_at(2026, 12, 17, 8)), NOW, TZ, LABELS)
    assert snoozed.is_snoozed and not snoozed.is_resurfaced and not snoozed.is_unread
    assert snoozed.snooze_text == "明天 08:00" and snoozed.bucket == AgendaBucket.UNDATED

    # 恰好到点：延后之前读过的重新算未读，到点之后读过的不算
    due = build_view(_item(read_at=NOW - 1, snoozed_until=NOW), NOW, TZ, LABELS)
    assert due.is_resurfaced and due.is_unread and not due.is_snoozed and due.snooze_text == ""
    assert due.bucket == AgendaBucket.RESURFACED
    assert not build_view(_item(read_at=NOW, snoozed_until=NOW - 1), NOW, TZ, LABELS).is_unread


def test_build_view_manual_item_has_no_group() -> None:
    view = build_view(_item(group_id=None, origin=ItemOrigin.MANUAL, read_at=NOW), NOW, TZ, LABELS)
    assert view.is_manual and view.group_label == SOURCE_LABELS[ItemOrigin.MANUAL]


def test_group_into_sections_order_and_sorting() -> None:
    items = [
        _item(1),
        _item(2, start_at=_at(2026, 12, 25, 9)),
        _item(3, start_at=_at(2026, 12, 16, 15)),
        _item(4, start_at=_at(2026, 12, 16, 11)),
        _item(5, deadline_at=_at(2026, 12, 14, 9)),
        _item(6, start_at=_at(2026, 12, 17, 9)),
        _item(7, start_at=_at(2026, 12, 16, 11)),
        _item(8, start_at=_at(2026, 12, 25, 9), snoozed_until=NOW - MILLIS_PER_HOUR),
    ]
    sections = group_into_sections([build_view(item, NOW, TZ, LABELS) for item in items], NOW, TZ)
    assert [section.bucket for section in sections] == list(BUCKET_ORDER)
    ids = {section.bucket: [view.item.id for view in section.views] for section in sections}
    assert ids == {
        AgendaBucket.RESURFACED: [8],
        AgendaBucket.OVERDUE: [5],
        AgendaBucket.TODAY: [4, 7, 3],
        AgendaBucket.TOMORROW: [6],
        AgendaBucket.THIS_WEEK: [],
        AgendaBucket.LATER: [2],
        AgendaBucket.UNDATED: [1],
    }


@pytest.mark.parametrize(
    ("now", "tz", "today_text", "tomorrow_text"),
    [
        (NOW, TZ, "12月16日 周三", "12月17日 周四"),
        # 同一时刻，换个时区可能是另一天；跨年照常
        (_at(2026, 12, 31, 7), TZ, "12月31日 周四", "1月1日 周五"),
        (_at(2026, 12, 31, 7), UTC, "12月30日 周三", "12月31日 周四"),
    ],
)
def test_section_dates_follow_the_timezone(now: int, tz: ZoneInfo, today_text: str, tomorrow_text: str) -> None:
    dates = {section.bucket: section.date_text for section in group_into_sections([], now, tz)}
    expected = {AgendaBucket.TODAY: today_text, AgendaBucket.TOMORROW: tomorrow_text}
    assert dates == {bucket: expected.get(bucket, "") for bucket in BUCKET_ORDER}


def _strip(items: list[NoticeItem], now: int = NOW, tz: ZoneInfo = TZ, overdue_ids: tuple[int, ...] = ()):
    views = [build_view(item, now, tz, LABELS, is_overdue=item.id in overdue_ids) for item in items]
    return build_day_strip(group_into_sections(views, now, tz), now, tz)


def test_day_strip_counts_match_sections() -> None:
    strip = _strip(
        [
            _item(1, start_at=_at(2026, 12, 16, 8)),
            _item(2, start_at=_at(2026, 12, 16, 20), status=ItemStatus.CONFIRMED),
            _item(3, start_at=_at(2026, 12, 16, 18)),
            _item(4, deadline_at=_at(2026, 12, 14, 9), status=ItemStatus.EXPIRED),
            _item(5, start_at=_at(2026, 12, 17, 14)),
            _item(6, deadline_at=_at(2026, 12, 17, 9), status=ItemStatus.CONFIRMED),
            _item(7, start_at=_at(2026, 12, 18, 9), status=ItemStatus.CONFIRMED),
            _item(8),
        ],
        overdue_ids=(4,),
    )
    assert (strip.today_text, strip.tomorrow_text) == ("12月16日 周三", "12月17日 周四")
    # 已确认只数「今天」分组里的，明天、以后的不算
    assert (strip.overdue_count, strip.today_count, strip.confirmed_count, strip.resurfaced_count) == (1, 3, 1, 0)
    # 今天已经过了的不是「下一件」
    assert [(entry.view.item.id, entry.clock_text) for entry in strip.upcoming] == [(3, "18:00"), (2, "20:00")]
    assert [(entry.view.item.id, entry.clock_text) for entry in strip.tomorrow] == [(6, "09:00"), (5, "14:00")]


def test_day_strip_keeps_resurfaced_items_on_their_day() -> None:
    # 延后到点的排在自己的分组里，但事情仍在今天、明天发生，概要条不能说那天没有安排
    snoozed_until = NOW - MILLIS_PER_HOUR
    strip = _strip(
        [
            _item(1, start_at=_at(2026, 12, 16, 20), snoozed_until=snoozed_until),
            _item(2, start_at=_at(2026, 12, 17, 9), snoozed_until=snoozed_until),
        ]
    )
    assert (strip.today_count, strip.resurfaced_count) == (0, 2)
    assert [entry.view.item.id for entry in strip.upcoming] == [1]
    assert [entry.view.item.id for entry in strip.tomorrow] == [2]


def test_day_strip_follows_the_timezone() -> None:
    item = _item(1, start_at=_at(2026, 12, 17, 7))
    assert [entry.clock_text for entry in _strip([item]).tomorrow] == ["07:00"]
    strip = _strip([item], tz=UTC)
    assert ([entry.clock_text for entry in strip.upcoming], strip.tomorrow) == (["23:00"], [])


# ---- 周条、月历、时间轴 ----


def _views(*items: NoticeItem):
    return [build_view(item, NOW, TZ, LABELS) for item in items]


def test_week_strip_marks_today_and_dedupes_categories() -> None:
    views = _views(
        _item(1, start_at=_at(2026, 12, 18, 9), category=ItemCategory.EXAM),
        _item(2, start_at=_at(2026, 12, 18, 14), category=ItemCategory.MEETING),
        _item(3, start_at=_at(2026, 12, 18, 16), category=ItemCategory.EXAM),
        _item(4, start_at=_at(2026, 12, 21, 9)),
        _item(5),
    )
    week = week_strip(views, NOW, TZ)
    assert [cell.day for cell in week] == week_of(date(2026, 12, 16)) == week_of(date(2026, 12, 20))
    assert week[0].day == date(2026, 12, 14) and week[-1].day == date(2026, 12, 20)
    assert [cell.weekday_text for cell in week] == list("一二三四五六日")
    assert [cell.is_today for cell in week] == [False, False, True, False, False, False, False]
    friday = week[4]
    assert friday.categories == (ItemCategory.EXAM, ItemCategory.MEETING) and friday.count == 3
    assert sum(cell.count for cell in week) == 3


def test_month_grid_pads_with_adjacent_months() -> None:
    month = month_grid(_views(_item(1, start_at=_at(2026, 12, 31, 9))), NOW, TZ)
    assert month.title == "2026年12月"
    days = [cell for week in month.weeks for cell in week]
    assert all(len(week) == 7 for week in month.weeks) and len(month.weeks) == 5
    # 12 月 1 日是周二：第一行从 11 月 30 日补起；最后一行补到 2027 年 1 月 3 日
    assert days[0].day == date(2026, 11, 30) and not days[0].is_current_month
    assert days[-1].day == date(2027, 1, 3) and not days[-1].is_current_month
    assert days[1].day == date(2026, 12, 1) and days[1].is_current_month
    assert [cell.day for cell in days if cell.is_today] == [date(2026, 12, 16)]
    assert [cell.day for cell in days if cell.count] == [date(2026, 12, 31)]


def test_timeline_crosses_year() -> None:
    now = _at(2026, 12, 25, 20)
    views = [build_view(_item(1, start_at=_at(2027, 1, 2, 9)), now, TZ, LABELS)]
    cells = timeline(views, now, TZ, 14)
    assert len(cells) == 14 and cells[0].day == date(2026, 12, 25) and cells[0].is_today
    assert cells[-1].day == date(2027, 1, 7)
    assert [cell.day for cell in cells if cell.count] == [date(2027, 1, 2)]


# ---- 下一件事 ----


def test_next_upcoming_skips_past_and_undated() -> None:
    views = _views(
        _item(1, start_at=NOW - MILLIS_PER_HOUR),
        _item(2),
        _item(3, start_at=_at(2026, 12, 18, 9)),
        _item(4, deadline_at=NOW + 2 * MILLIS_PER_HOUR),
    )
    upcoming = next_upcoming(views, NOW)
    assert upcoming is not None and upcoming.item.id == 4
    assert next_upcoming(_views(_item(1, start_at=NOW - MILLIS_PER_HOUR), _item(2)), NOW) is None


def test_build_rail() -> None:
    rail = build_rail(_views(_item(1, start_at=NOW + 3 * MILLIS_PER_HOUR + 12 * MILLIS_PER_MINUTE)), NOW, TZ, 14)
    assert rail.next_view is not None and rail.next_countdown == "3 小时 12 分"
    assert len(rail.week) == 7 and len(rail.timeline) == 14 and rail.month.title == "2026年12月"
    empty = build_rail([], NOW, TZ, 14)
    assert empty.next_view is None and empty.next_countdown == ""


# ---- 详情页周条 ----


def _detail_days(item: NoticeItem) -> list:
    return detail_week(build_view(item, NOW, TZ, LABELS), NOW, TZ)


def test_detail_week_follows_anchor() -> None:
    days = _detail_days(_item(start_at=_at(2026, 12, 24, 9)))
    assert [cell.day for cell in days] == week_of(date(2026, 12, 24)) and days[0].day == date(2026, 12, 21)
    assert [cell.weekday_text for cell in days] == list("一二三四五六日")
    assert [cell.day for cell in days if cell.is_anchor] == [date(2026, 12, 24)]
    # 锚点在下周：今天不在这一周
    assert not any(cell.is_today for cell in days) and not any(cell.is_previous for cell in days)


def test_detail_week_without_anchor_uses_this_week() -> None:
    days = _detail_days(_item())
    assert [cell.day for cell in days] == week_of(date(2026, 12, 16))
    assert [cell.day for cell in days if cell.is_today] == [date(2026, 12, 16)]
    assert not any(cell.is_anchor for cell in days)


def test_detail_week_marks_previous_day_in_same_week() -> None:
    item = _item(start_at=_at(2026, 12, 18, 14))
    item.previous_start_at = _at(2026, 12, 17, 14)
    days = _detail_days(item)
    assert [cell.day for cell in days if cell.is_previous] == [date(2026, 12, 17)]
    assert [cell.day for cell in days if cell.is_anchor] == [date(2026, 12, 18)]
    assert [cell.day for cell in days if cell.is_today] == [date(2026, 12, 16)]
    deadline_item = _item(deadline_at=_at(2026, 12, 19, 18))
    deadline_item.previous_deadline_at = _at(2026, 12, 20, 18)
    assert [cell.day for cell in _detail_days(deadline_item) if cell.is_previous] == [date(2026, 12, 20)]


def test_detail_week_previous_day_in_other_week() -> None:
    item = _item(start_at=_at(2026, 12, 18, 14))
    item.previous_start_at = _at(2026, 12, 25, 14)
    days = _detail_days(item)
    assert not any(cell.is_previous for cell in days)
    assert [cell.day for cell in days if cell.is_anchor] == [date(2026, 12, 18)]
