"""作业监督页的数据：分组、排序、进度、顶部数字与时间文案。"""

from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from note_cue.clock import from_local, now_millis
from note_cue.consts.study_consts import (
    STALE_OVERDUE_DAYS,
    StudyAccountState,
    StudyEdition,
    StudyPlatform,
    StudyTaskFilter,
    StudyTaskState,
    StudyView,
)
from note_cue.consts.time_consts import MILLIS_PER_DAY, MILLIS_PER_HOUR, MILLIS_PER_MINUTE
from note_cue.consts.web_consts import AgendaBucket, TimeTone
from note_cue.dao import study_dao
from note_cue.dao.database import SessionFactory
from note_cue.model.orm import StudyTask
from note_cue.service.study_page_service import (
    StudyPageService,
    ago_text,
    build_courses,
    build_sections,
    build_stats,
    build_task_view,
    remaining_text,
)
from note_cue.service.study_views import StudyAccountView

TZ = ZoneInfo("Asia/Shanghai")
CHAOXING, UNIPUS = StudyPlatform.CHAOXING, StudyPlatform.UNIPUS
TODO, RETURNED = StudyTaskState.TODO, StudyTaskState.RETURNED
SUBMITTED, UNKNOWN = StudyTaskState.SUBMITTED, StudyTaskState.UNKNOWN
SIX_HOURS = 6 * MILLIS_PER_HOUR


def _at(day: int, hour: int = 0, minute: int = 0) -> int:
    """2026 年 9 月的某个本地时刻；9 日是周三。"""
    return from_local(datetime(2026, 9, day, hour, minute), TZ)


NOW = _at(9, 12)


def _task(task_id: int, *, course: str = "电路分析", **overrides: Any) -> StudyTask:
    values: dict[str, Any] = {
        "id": task_id,
        "user_id": 1,
        "platform": CHAOXING,
        "external_key": f"hw-{task_id}",
        "course_key": course,
        "course_name": course,
        "unit_name": "",
        "title": f"作业{task_id}",
        "edition": StudyEdition.NONE,
        "state": TODO,
        "deadline_at": None,
        "url": "",
        "checked_at": NOW,
        "gmt_create": NOW,
        "gmt_modified": NOW,
    }
    return StudyTask(**{**values, **overrides})


# ---------------------------------------------------------------- 文案


@pytest.mark.parametrize(
    ("deadline_at", "expected"),
    [
        (NOW + MILLIS_PER_MINUTE // 2, "马上截止"),
        (NOW + 59 * MILLIS_PER_MINUTE, "还有 59 分钟"),
        (NOW + SIX_HOURS, "还有 6 小时"),
        (_at(10, 11, 59), "还有 23 小时"),
        (_at(10, 12), "还有 1 天"),
        (_at(12, 0, 1), "还有 3 天"),
    ],
)
def test_remaining_text(deadline_at: int, expected: str) -> None:
    assert remaining_text(deadline_at, NOW, TZ) == expected


@pytest.mark.parametrize(
    ("millis", "expected"),
    [
        (NOW + MILLIS_PER_MINUTE, "刚刚"),
        (NOW, "刚刚"),
        (NOW - 12 * MILLIS_PER_MINUTE, "12 分钟前"),
        (NOW - SIX_HOURS, "6 小时前"),
        (_at(7, 8), "9月7日 08:00"),
    ],
)
def test_ago_text(millis: int, expected: str) -> None:
    assert ago_text(millis, NOW, TZ) == expected


def test_task_view_marks_urgency_only_for_unfinished_tasks() -> None:
    soon = build_task_view(_task(1, deadline_at=NOW + SIX_HOURS), NOW, TZ)
    assert (soon.is_due_soon, soon.is_overdue, soon.tone) == (True, False, TimeTone.ACCENT)
    assert (soon.deadline_text, soon.relative_text) == ("今天 18:00", "还有 6 小时")

    late = build_task_view(_task(2, state=RETURNED, deadline_at=_at(7, 12)), NOW, TZ)
    assert (late.is_due_soon, late.is_overdue, late.relative_text) == (False, True, "逾期 2 天")

    for state in (SUBMITTED, UNKNOWN):
        done = build_task_view(_task(3, state=state, deadline_at=_at(7, 12)), NOW, TZ)
        assert (done.is_due_soon, done.is_overdue, done.relative_text) == (False, False, "")


def test_deadline_not_confirmed_yet_is_not_called_missing() -> None:
    assert build_task_view(_task(1, checked_at=0), NOW, TZ).deadline_text == "截止时间待确认"
    assert build_task_view(_task(1), NOW, TZ).deadline_text == "未设截止时间"
    # 交了的不会再去确认，不说「待确认」
    assert build_task_view(_task(1, checked_at=0, state=SUBMITTED), NOW, TZ).deadline_text == "未设截止时间"


@pytest.mark.parametrize("url", ["http://example.com/", "javascript:alert(1)", "//example.com", ""])
def test_only_https_links_reach_the_page(url: str) -> None:
    assert build_task_view(_task(1, url=url), NOW, TZ).url == ""
    assert build_task_view(_task(1, url="https://example.com/a"), NOW, TZ).url == "https://example.com/a"


# ---------------------------------------------------------------- 分组与汇总


def test_sections_follow_deadline_then_finished_tasks() -> None:
    tasks = [
        _task(1, state=SUBMITTED, submitted_at=_at(8)),
        _task(2),
        _task(3, deadline_at=_at(30)),
        _task(4, deadline_at=_at(11)),
        _task(5, deadline_at=_at(9, 20)),
        _task(6, deadline_at=_at(9, 8)),
        _task(7, state=UNKNOWN),
        _task(8, state=SUBMITTED, submitted_at=_at(9)),
        _task(9, state=SUBMITTED, deadline_at=_at(1)),
        _task(10, state=RETURNED, deadline_at=_at(9, 18)),
    ]
    sections = [(section.bucket, [task.id for task in section.tasks]) for section in build_sections(tasks, NOW, TZ)]
    assert sections == [
        # 今天早些时候截止的算逾期，不留在「今天」
        (AgendaBucket.OVERDUE, [6]),
        (AgendaBucket.TODAY, [10, 5]),
        (AgendaBucket.THIS_WEEK, [4]),
        (AgendaBucket.LATER, [3]),
        (AgendaBucket.UNDATED, [2]),
        # 已交的最近交的在前，不知道何时交的在后
        (None, [8, 1, 9]),
        (None, [7]),
    ]


def test_courses_count_everything_but_list_only_the_filtered() -> None:
    tasks = [
        _task(1, course="线性代数", state=SUBMITTED),
        _task(2, course="大学物理", deadline_at=_at(20)),
        _task(3, course="电路分析", state=SUBMITTED),
        _task(4, course="电路分析", deadline_at=_at(8)),
        _task(5, course="电路分析", deadline_at=_at(7)),
    ]
    courses = build_courses(tasks, lambda task: task.state == TODO, NOW, TZ)
    assert [(c.name, c.done, c.total, c.has_overdue) for c in courses] == [
        ("电路分析", 1, 3, True),
        ("大学物理", 0, 1, False),
        ("线性代数", 1, 1, False),
    ]
    assert [[task.id for task in course.tasks] for course in courses] == [[5, 4], [2], []]


def test_unipus_units_count_required_steps_and_keep_unit_order() -> None:
    unit = {"course": "视听说教程 3", "edition": StudyEdition.UNIPUS_NEW}
    tasks = [
        _task(1, **unit, state=SUBMITTED, done_count=8, total_count=8),
        _task(2, **unit, deadline_at=_at(20), done_count=5, total_count=8),
        _task(3, **unit, deadline_at=_at(10), done_count=None, total_count=None),
    ]
    (course,) = build_courses(tasks, lambda _: True, NOW, TZ, is_by_unit=True)
    assert (course.done, course.total) == (13, 16)
    assert [task.id for task in course.tasks] == [1, 2, 3]
    (by_deadline,) = build_courses(tasks, lambda _: True, NOW, TZ)
    assert [task.id for task in by_deadline.tasks] == [3, 2, 1]


def test_stats_use_local_week_and_leave_out_stale_tasks() -> None:
    stale = NOW - (STALE_OVERDUE_DAYS + 1) * MILLIS_PER_DAY
    tasks = [
        _task(1, deadline_at=NOW + SIX_HOURS),
        _task(2, deadline_at=_at(8)),
        _task(3, deadline_at=stale),
        _task(4),
        _task(5, state=UNKNOWN, deadline_at=NOW + SIX_HOURS),
        _task(6, state=SUBMITTED, submitted_at=_at(7)),
        _task(7, state=SUBMITTED, submitted_at=_at(7) - 1),
        _task(8, state=SUBMITTED),
    ]
    stats = build_stats(tasks, NOW, TZ)
    assert (stats.open, stats.due_soon, stats.overdue, stats.submitted_this_week) == (3, 1, 1, 1)


# ---------------------------------------------------------------- 载入


class _Accounts:
    async def get_account_view(self, user_id: int, platform: StudyPlatform) -> StudyAccountView:
        return StudyAccountView(StudyAccountState.OK)


async def _load(session_factory: SessionFactory, user_id: int, **overrides: Any) -> Any:
    options = {"status": StudyTaskFilter.OPEN, "view": StudyView.LIST, "course_key": None, **overrides}
    platform = options.pop("platform", CHAOXING)
    return await StudyPageService(session_factory, TZ, _Accounts()).load(user_id, platform, **options)


def _listed(page: Any) -> set[str]:
    return {task.title for section in page.sections for task in section.tasks}


async def test_load_filters_by_status_course_platform_and_owner(session_factory, make_user) -> None:
    user, stranger = await make_user(), await make_user()
    now = now_millis()
    stale = now - (STALE_OVERDUE_DAYS + 1) * MILLIS_PER_DAY
    rows = [
        (user.id, CHAOXING, "电路分析", "待交的", TODO, now + MILLIS_PER_DAY),
        (user.id, CHAOXING, "电路分析", "交了的", SUBMITTED, None),
        (user.id, CHAOXING, "大学物理", "不认识的", UNKNOWN, None),
        (user.id, CHAOXING, "大学物理", "很久以前的", TODO, stale),
        (user.id, UNIPUS, "读写教程", "别的平台的", TODO, None),
        (stranger.id, CHAOXING, "电路分析", "别人的", TODO, None),
    ]
    async with session_factory() as session:
        session.add_all(
            _task(
                None,
                external_key=title,
                user_id=user_id,
                platform=platform,
                course=course,
                title=title,
                state=state,
                deadline_at=deadline_at,
            )
            for user_id, platform, course, title, state, deadline_at in rows
        )
        await session.commit()

    opened = await _load(session_factory, user.id)
    assert _listed(opened) == {"待交的"}
    assert opened.course_options == (("大学物理", "大学物理"), ("电路分析", "电路分析"))
    assert _listed(await _load(session_factory, user.id, status=StudyTaskFilter.SUBMITTED)) == {"交了的"}
    everything = await _load(session_factory, user.id, status=StudyTaskFilter.ALL)
    assert _listed(everything) == {"待交的", "交了的", "不认识的", "很久以前的"}

    picked = await _load(session_factory, user.id, status=StudyTaskFilter.ALL, course_key="大学物理")
    assert _listed(picked) == {"不认识的", "很久以前的"} and [c.name for c in picked.courses] == ["大学物理"]
    # 顶部数字与课程下拉框不受筛选影响
    assert picked.stats == opened.stats and picked.course_options == opened.course_options
    missing = await _load(session_factory, user.id, course_key="没有这门课")
    assert (missing.sections, missing.courses) == ((), ())

    # 顶部的「待交」与侧栏的数字同一口径
    async with session_factory() as session:
        assert await study_dao.count_open(session, user.id, now) == {CHAOXING: opened.stats.open, UNIPUS: 1}
