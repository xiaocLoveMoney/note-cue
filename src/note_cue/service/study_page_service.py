"""作业监督页的数据：顶部数字、按时间分组的列表、按课程汇总的进度。只读库，不访问平台。"""

from collections.abc import Callable, Iterable, Sequence
from datetime import timedelta
from operator import attrgetter
from typing import Protocol
from zoneinfo import ZoneInfo

from note_cue.clock import is_displayable, now_millis, to_local
from note_cue.consts.agenda_consts import BUCKET_ORDER, HOURS_PER_DAY, MINUTES_PER_HOUR, REMAINING_DAYS_TEXT
from note_cue.consts.study_consts import (
    OPEN_TASK_STATES,
    STALE_OVERDUE_DAYS,
    WEEK_DAYS,
    StudyEdition,
    StudyPlatform,
    StudyTaskFilter,
    StudyTaskState,
    StudyView,
)
from note_cue.consts.study_page_consts import (
    HOURS_AGO_TEXT,
    JUST_NOW_TEXT,
    MINUTES_AGO_TEXT,
    NO_DEADLINE_TEXT,
    REMAINING_HOURS_TEXT,
    REMAINING_MINUTES_TEXT,
    REMAINING_NOW_TEXT,
    TASK_URL_SCHEME,
    UNVERIFIED_DEADLINE_TEXT,
)
from note_cue.consts.time_consts import MILLIS_PER_DAY, MILLIS_PER_MINUTE
from note_cue.consts.web_consts import AgendaBucket, TimeTone
from note_cue.dao import study_dao
from note_cue.dao.database import SessionFactory
from note_cue.model.orm import StudyTask
from note_cue.service.agenda import bucket_of, format_moment, relative_time
from note_cue.service.study_views import (
    StudyAccountView,
    StudyCourseView,
    StudyPage,
    StudyStats,
    StudyTaskSection,
    StudyTaskView,
)

UNGROUPED_STATES = (StudyTaskState.SUBMITTED, StudyTaskState.UNKNOWN)
"""不按时间分组的状态，各成一组，排在按时间分的组后面。"""


class StudyAccountReader(Protocol):
    """读平台账号的展示数据；由 ``StudyAccountService`` 实现。"""

    async def get_account_view(self, user_id: int, platform: StudyPlatform) -> StudyAccountView:
        """该用户在这个平台上的账号；没绑定时状态为 ``UNBOUND``。"""
        ...


def is_unfinished(task: StudyTask) -> bool:
    """平台上还要用户做的（待交或退回），不管逾期多久。"""
    return task.state in OPEN_TASK_STATES


def is_open(task: StudyTask, now: int) -> bool:
    """算不算「待交」：还要用户做，且没有逾期太久。与 ``study_dao.count_open`` 同口径。"""
    is_stale = task.deadline_at is not None and task.deadline_at < now - STALE_OVERDUE_DAYS * MILLIS_PER_DAY
    return is_unfinished(task) and not is_stale


def is_overdue(task: StudyTask, now: int) -> bool:
    """过了截止时间还没交。"""
    return is_unfinished(task) and task.deadline_at is not None and task.deadline_at < now


def is_due_soon(task: StudyTask, now: int) -> bool:
    """24 小时内截止且还没交。"""
    return is_unfinished(task) and task.deadline_at is not None and now <= task.deadline_at <= now + MILLIS_PER_DAY


def remaining_text(deadline_at: int, now: int, tz: ZoneInfo) -> str:
    """离截止还有多久：不足一天说小时或分钟，再远按自然日说天数，如「还有 6 小时」「还有 3 天」。

    Args:
        deadline_at: 截止时间，不早于 ``now``。
    """
    minutes = (deadline_at - now) // MILLIS_PER_MINUTE
    hours = minutes // MINUTES_PER_HOUR
    if hours >= HOURS_PER_DAY:
        days = (to_local(deadline_at, tz).date() - to_local(now, tz).date()).days
        return REMAINING_DAYS_TEXT.format(days=days)
    if hours:
        return REMAINING_HOURS_TEXT.format(hours=hours)
    return REMAINING_MINUTES_TEXT.format(minutes=minutes) if minutes else REMAINING_NOW_TEXT


def ago_text(millis: int, now: int, tz: ZoneInfo) -> str:
    """多久以前：「刚刚」「3 分钟前」「5 小时前」，超过一天写时间，如「12月26日 08:00」。"""
    minutes = max(0, now - millis) // MILLIS_PER_MINUTE
    hours = minutes // MINUTES_PER_HOUR
    if hours >= HOURS_PER_DAY:
        return format_moment(millis, now, tz)
    if hours:
        return HOURS_AGO_TEXT.format(hours=hours)
    return MINUTES_AGO_TEXT.format(minutes=minutes) if minutes else JUST_NOW_TEXT


def _deadline_text(task: StudyTask, now: int, tz: ZoneInfo) -> str:
    if task.deadline_at is not None and is_displayable(task.deadline_at):
        return format_moment(task.deadline_at, now, tz)
    is_unverified = task.checked_at == 0 and is_unfinished(task)
    return UNVERIFIED_DEADLINE_TEXT if is_unverified else NO_DEADLINE_TEXT


def build_task_view(task: StudyTask, now: int, tz: ZoneInfo) -> StudyTaskView:
    """把一份作业转成展示数据。"""
    relative_text, tone = "", TimeTone.MUTED
    if is_overdue(task, now):
        relative_text, tone = relative_time(task.deadline_at, now, tz, is_deadline=True)
    elif is_unfinished(task) and task.deadline_at is not None:
        relative_text = remaining_text(task.deadline_at, now, tz)
        tone = TimeTone.ACCENT if is_due_soon(task, now) else TimeTone.INFO
    return StudyTaskView(
        id=task.id,
        course_key=task.course_key,
        course_name=task.course_name,
        unit_name=task.unit_name,
        title=task.title,
        state=StudyTaskState(task.state),
        edition=StudyEdition(task.edition),
        deadline_at=task.deadline_at,
        deadline_text=_deadline_text(task, now, tz),
        relative_text=relative_text,
        tone=tone,
        is_overdue=is_overdue(task, now),
        is_due_soon=is_due_soon(task, now),
        done_count=task.done_count,
        total_count=task.total_count,
        url=task.url if task.url.startswith(TASK_URL_SCHEME) else "",
        item_id=task.item_id,
    )


def _by_deadline(task: StudyTask) -> tuple[bool, int, int]:
    """截止早的在前，没有截止时间的最后。"""
    return task.deadline_at is None, task.deadline_at or 0, task.id


def _by_recent(task: StudyTask) -> tuple[int, int]:
    """最近交的在前；绑定时就已经交了的不知道何时交，按截止时间排在后面。"""
    return -(task.submitted_at or 0), -(task.deadline_at or 0)


def _bucket(task: StudyTask, now: int, tz: ZoneInfo) -> AgendaBucket:
    # 今天早些时候截止的已经逾期，不能留在「今天」
    return AgendaBucket.OVERDUE if is_overdue(task, now) else bucket_of(task.deadline_at, now, tz)


def build_sections(tasks: Iterable[StudyTask], now: int, tz: ZoneInfo) -> tuple[StudyTaskSection, ...]:
    """时间列表：没交的按截止时间分组，已交的与状态不认识的各成一组排在最后。没有作业的组不返回。"""
    grouped: dict[AgendaBucket, list[StudyTask]] = {bucket: [] for bucket in BUCKET_ORDER}
    ungrouped: dict[str, list[StudyTask]] = {state: [] for state in UNGROUPED_STATES}
    for task in tasks:
        if is_unfinished(task):
            grouped[_bucket(task, now, tz)].append(task)
        else:
            ungrouped[task.state].append(task)
    ordered = [(bucket, sorted(rows, key=_by_deadline)) for bucket, rows in grouped.items()]
    ordered += [(None, sorted(rows, key=_by_recent)) for rows in ungrouped.values()]
    return tuple(
        StudyTaskSection(bucket, tuple(build_task_view(task, now, tz) for task in rows))
        for bucket, rows in ordered
        if rows
    )


def _progress(tasks: Sequence[StudyTask]) -> tuple[int, int]:
    """一门课的完成数与总数：U校园新版数必修小任务，其余数作业份数。"""
    if tasks[0].edition == StudyEdition.UNIPUS_NEW:
        return sum(task.done_count or 0 for task in tasks), sum(task.total_count or 0 for task in tasks)
    return sum(task.state == StudyTaskState.SUBMITTED for task in tasks), len(tasks)


def build_courses(
    tasks: Sequence[StudyTask],
    is_shown: Callable[[StudyTask], bool],
    now: int,
    tz: ZoneInfo,
    *,
    is_by_unit: bool = False,
) -> tuple[StudyCourseView, ...]:
    """按课程汇总，最急的课在前，都交了的在后。

    Args:
        tasks: 要显示的课程的全部作业；计数按它算。
        is_shown: 当前状态标签下显示哪些作业。没有可显示的课程照样返回，``tasks`` 为空。
        is_by_unit: 课内按平台上的先后（即入库先后）排，单元进度用；缺省按截止时间。
    """
    grouped: dict[str, list[StudyTask]] = {}
    for task in tasks:
        grouped.setdefault(task.course_key, []).append(task)

    def urgency(rows: list[StudyTask]) -> tuple[bool, tuple[bool, int, int], str]:
        pending = [_by_deadline(task) for task in rows if is_open(task, now)]
        return not pending, min(pending, default=(True, 0, 0)), rows[0].course_name

    task_order = attrgetter("id") if is_by_unit else _by_deadline
    views = []
    for rows in sorted(grouped.values(), key=urgency):
        done, total = _progress(rows)
        views.append(
            StudyCourseView(
                course_key=rows[0].course_key,
                name=rows[0].course_name,
                edition=StudyEdition(rows[0].edition),
                done=done,
                total=total,
                has_overdue=any(is_open(task, now) and is_overdue(task, now) for task in rows),
                tasks=tuple(build_task_view(task, now, tz) for task in sorted(rows, key=task_order) if is_shown(task)),
            )
        )
    return tuple(views)


def build_stats(tasks: Iterable[StudyTask], now: int, tz: ZoneInfo) -> StudyStats:
    """页面顶部的数字。「本周已交」从本地时区的周一零点算起。"""
    today = to_local(now, tz).date()
    week_start = today - timedelta(days=today.weekday())
    week_end = week_start + timedelta(days=WEEK_DAYS)
    rows = list(tasks)
    pending = [task for task in rows if is_open(task, now)]
    return StudyStats(
        open=len(pending),
        due_soon=sum(is_due_soon(task, now) for task in pending),
        overdue=sum(is_overdue(task, now) for task in pending),
        submitted_this_week=sum(
            task.state == StudyTaskState.SUBMITTED
            and task.submitted_at is not None
            and week_start <= to_local(task.submitted_at, tz).date() < week_end
            for task in rows
        ),
    )


class StudyPageService:
    """监督页的只读查询。"""

    def __init__(self, session_factory: SessionFactory, tz: ZoneInfo, accounts: StudyAccountReader) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            tz: 用户时区，分组与文案按它算。
            accounts: 平台账号的展示数据从这里取。
        """
        self._session_factory = session_factory
        self._tz = tz
        self._accounts = accounts

    async def load(
        self,
        user_id: int,
        platform: StudyPlatform,
        *,
        status: StudyTaskFilter,
        view: StudyView,
        course_key: str | None,
    ) -> StudyPage:
        """载入一个平台的监督页。

        Args:
            status: 状态标签；不影响顶部数字与各门课的计数。
            view: 布局，原样带回给模板。
            course_key: 只看这门课；不存在时列表与课程都为空。None 表示全部。

        Raises:
            DAOError: 查询失败。
        """
        account = await self._accounts.get_account_view(user_id, platform)
        async with self._session_factory() as session:
            rows = await study_dao.list_tasks(session, user_id, platform)
        now, tz = now_millis(), self._tz

        def is_shown(task: StudyTask) -> bool:
            if status == StudyTaskFilter.OPEN:
                return is_open(task, now)
            return status == StudyTaskFilter.ALL or task.state == StudyTaskState.SUBMITTED

        picked = [task for task in rows if course_key is None or task.course_key == course_key]
        names = {task.course_key: task.course_name for task in rows}
        return StudyPage(
            platform=platform,
            account=account,
            stats=build_stats(rows, now, tz),
            status=status,
            view=view,
            course_key=course_key,
            course_options=tuple(sorted(names.items(), key=lambda option: (option[1], option[0]))),
            sections=build_sections([task for task in picked if is_shown(task)], now, tz),
            courses=build_courses(picked, is_shown, now, tz, is_by_unit=view == StudyView.UNITS),
        )
