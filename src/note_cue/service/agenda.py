"""事务的时间分组与展示用视图：时间锚点、分组、相对时间文案、周条、月历、未来若干天时间轴。

全部是纯函数，不访问数据库（未读、延后的判定取自 ``item_dao``）；「现在」由调用方传入，便于测试。
"""

from calendar import Calendar
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from note_cue.clock import to_local
from note_cue.consts.agenda_consts import (
    BUCKET_ORDER,
    COUNTDOWN_DAYS_HOURS_TEXT,
    COUNTDOWN_DAYS_TEXT,
    COUNTDOWN_HOURS_MINUTES_TEXT,
    COUNTDOWN_HOURS_TEXT,
    COUNTDOWN_MINUTES_TEXT,
    COUNTDOWN_NOW_TEXT,
    COUNTDOWN_SUFFIX,
    DATE_FORMAT,
    DATE_WITH_YEAR_FORMAT,
    DEADLINE_PREFIX,
    GROUP_LABEL_FALLBACK,
    HOURS_PER_DAY,
    MINUTES_PER_HOUR,
    MONTH_PARAM_FORMAT,
    MONTH_TITLE_FORMAT,
    MONTHS_PER_YEAR,
    OVERDUE_DAYS_TEXT,
    OVERDUE_HOURS_TEXT,
    OVERDUE_JUST_NOW_TEXT,
    OVERDUE_MINUTES_TEXT,
    PASSED_DAYS_TEXT,
    PASSED_TODAY_TEXT,
    REMAINING_DAYS_TEXT,
    SECTION_DATE_FORMAT,
    SUNDAY_WEEKDAY,
    TIME_FORMAT,
    TODAY_TEXT,
    TOMORROW_TEXT,
    UNDATED_RELATIVE_TEXT,
    UNDATED_TIME_TEXT,
    WEEKDAY_TEXTS,
    YEAR_OMIT_DAYS,
)
from note_cue.consts.calendar_view_consts import MAX_CALENDAR_YEAR, MIN_CALENDAR_YEAR, WEEKDAY_HEADER_FORMAT
from note_cue.consts.item_consts import ItemOrigin, ItemStatus
from note_cue.consts.time_consts import MILLIS_PER_MINUTE
from note_cue.consts.web_consts import DAYS_PER_WEEK, AgendaBucket, TimeTone
from note_cue.dao import item_dao
from note_cue.labels import SOURCE_LABELS
from note_cue.model.orm import NoticeItem
from note_cue.service.sanitizer import mask_id


@dataclass(frozen=True, slots=True)
class ItemView:
    """一条事务在列表、侧边面板、日历里的展示数据。"""

    item: NoticeItem
    anchor_at: int | None
    """排序与分组用的时间：还没到的时间里最早的那个；都过了就取最晚的；没有时间为 None。"""
    is_deadline_anchor: bool
    """锚点取的是截止时间（而不是开始时间）。"""
    bucket: AgendaBucket
    time_text: str
    """绝对时间，如「今天 14:00」「截止 12月12日 12:57」「无明确时间」。"""
    relative_text: str
    """相对时间，如「逾期 6 天」「3 小时 12 分后」「还有 21 天」「未定」。"""
    tone: TimeTone
    group_label: str
    """来源的显示名，同 ``source_label``。"""
    is_overdue: bool
    """已自动过期且从未处理过，在看板上显示为已逾期。"""
    is_confirmed_expired: bool = False
    """已过期、且人工确认过相关（确认已过期事务时状态保持已过期，只记相关反馈）。"""
    qq_seqs: tuple[int, ...] = ()
    """来自哪些 QQ（账号内编号，升序）。"""
    source_group_id: int | None = None
    """``group_label`` 对应的群；按 QQ 筛选时可能不是事务的首个来源群，不是群消息来的为 None。"""
    is_unread: bool = False
    is_snoozed: bool = False
    """延后中，还没到点。"""
    is_resurfaced: bool = False
    """延后到点，排在所有分组之前。"""
    origin: ItemOrigin = ItemOrigin.GROUP
    """事务从哪里来；只有 ``GROUP`` 有来源群与来源消息。"""
    snooze_text: str = ""
    """延后到什么时候，如「明天 08:00」；没有在延后时为空串。"""
    snippet: str = ""
    """单行摘要，列表里接在标题后面。"""

    @property
    def source_label(self) -> str:
        """来源的显示名：群消息是群名（自己写的备注优先，都没有则是群号尾号），其余是「手动新建」「学习通」这类。"""
        return self.group_label

    @property
    def is_manual(self) -> bool:
        """手动新建，没有来源群与来源消息。"""
        return self.origin == ItemOrigin.MANUAL


@dataclass(frozen=True, slots=True)
class ItemOrigins:
    """一批事务的来源：各自来自哪些 QQ，以及按 QQ 筛选时该显示哪个群。"""

    qq_seqs: Mapping[int, tuple[int, ...]]
    """事务 id → QQ 编号（账号内，升序）。"""
    group_ids: Mapping[int, int]
    """事务 id → 所选 QQ 收到的那条来源所在的群；不筛选时为空。"""


NO_ORIGINS = ItemOrigins({}, {})


@dataclass(frozen=True, slots=True)
class AgendaSection:
    """一个时间分组及其事务。``bucket`` 为 None 表示不分组的平铺列表。"""

    bucket: AgendaBucket | None
    views: list[ItemView]
    date_text: str = ""
    """标题里的日期，如「12月24日 周四」；只有「今天」「明天」对应确切的一天，其余为空串。"""


@dataclass(frozen=True, slots=True)
class DayEntry:
    """日概要条里的一件事。"""

    view: ItemView
    clock_text: str
    """当天的几点，如「09:00」；取自时间锚点。"""


@dataclass(frozen=True, slots=True)
class DayStrip:
    """「今天」页列表上方的日概要条：今天的几个数与下一件事，明天的逐条安排。

    几个数与列表里的分组同口径；``upcoming`` 与 ``tomorrow`` 按时间落在哪天算，延后到点的也在内，
    否则它们排在「延后到点」分组里时，这里会误报那天没有安排。
    """

    today_text: str
    """今天的日期，如「12月24日 周四」。"""
    tomorrow_text: str
    resurfaced_count: int
    overdue_count: int
    today_count: int
    confirmed_count: int
    """「今天」分组里已确认的，是 ``today_count`` 的一部分。"""
    upcoming: list[DayEntry]
    """今天还没到点的事，按时间先后；第一件就是「下一件」。"""
    tomorrow: list[DayEntry]
    """明天的事，按时间先后。"""


@dataclass(frozen=True, slots=True)
class DayCell:
    """周条、时间轴、月历里的一天。"""

    day: date
    weekday_text: str
    is_today: bool
    is_current_month: bool
    """月历里用：不属于当前月的补位日为 False。"""
    categories: tuple[str, ...]
    """当天各事务的类别（去重、按出现顺序），用来画彩色圆点。"""
    count: int


@dataclass(frozen=True, slots=True)
class DetailDay:
    """详情页周条里的一天。"""

    day: date
    weekday_text: str
    is_today: bool
    is_anchor: bool
    """事务的时间锚点落在这一天。"""
    is_previous: bool
    """最近一次改期前的原定时间（开始或截止）落在这一天。"""


@dataclass(frozen=True, slots=True)
class MonthView:
    """一个月的月历：按周分行，每行周一到周日。"""

    title: str
    weeks: list[list[DayCell]]
    is_current: bool = True
    """显示的就是本月（不给「回到本月」）。"""
    previous_key: str | None = None
    """上一月的 ``month`` 参数值（``YYYY-MM``）；超出日历允许的年份范围时为 None。"""
    next_key: str | None = None
    """下一月的 ``month`` 参数值；超出范围时为 None。"""


@dataclass(frozen=True, slots=True)
class RailView:
    """侧边面板的数据。"""

    next_view: ItemView | None
    """最近一件还没到时间的事务。"""
    next_countdown: str
    """距离它还有多久，如「3 小时 12 分」；没有下一件事时为空串。"""
    week: list[DayCell]
    timeline: list[DayCell]
    month: MonthView


def anchor_time(item: NoticeItem, now: int) -> tuple[int | None, bool]:
    """事务的时间锚点。

    Returns:
        (锚点毫秒时间戳或 None, 锚点是否取自截止时间)。
    """
    candidates = [(item.start_at, False), (item.deadline_at, True)]
    times = [(value, is_deadline) for value, is_deadline in candidates if value is not None]
    if not times:
        return None, False
    upcoming = [entry for entry in times if entry[0] >= now]
    return min(upcoming) if upcoming else max(times)


def bucket_of(anchor_at: int | None, now: int, tz: ZoneInfo) -> AgendaBucket:
    """锚点落在哪个时间分组。「本周」指后天到本周日。"""
    if anchor_at is None:
        return AgendaBucket.UNDATED
    today = to_local(now, tz).date()
    day = to_local(anchor_at, tz).date()
    if day < today:
        return AgendaBucket.OVERDUE
    if day == today:
        return AgendaBucket.TODAY
    if day == today + timedelta(days=1):
        return AgendaBucket.TOMORROW
    week_end = today + timedelta(days=SUNDAY_WEEKDAY - today.weekday())
    return AgendaBucket.THIS_WEEK if day <= week_end else AgendaBucket.LATER


def _format_date(day: date, today: date) -> str:
    if day == today:
        return TODAY_TEXT
    if day == today + timedelta(days=1):
        return TOMORROW_TEXT
    is_near = abs((day - today).days) < YEAR_OMIT_DAYS
    template = DATE_FORMAT if is_near else DATE_WITH_YEAR_FORMAT
    return template.format(year=day.year, month=day.month, day=day.day)


def format_moment(millis: int, now: int, tz: ZoneInfo) -> str:
    """绝对时间的中文写法：「今天 14:00」「明天 09:00」「12月18日 14:00」「2027年9月1日 08:00」。"""
    moment = to_local(millis, tz)
    clock = TIME_FORMAT.format(hour=moment.hour, minute=moment.minute)
    return f"{_format_date(moment.date(), to_local(now, tz).date())} {clock}"


def countdown_text(anchor_at: int, now: int) -> str:
    """距离某个将来时刻还有多久：「21 天」「2 天 3 小时」「3 小时 12 分」「45 分钟」。"""
    remaining_minutes = max(0, (anchor_at - now) // MILLIS_PER_MINUTE)
    if remaining_minutes == 0:
        return COUNTDOWN_NOW_TEXT
    hours, minutes = divmod(remaining_minutes, MINUTES_PER_HOUR)
    days, hours = divmod(hours, HOURS_PER_DAY)
    if days and hours:
        return COUNTDOWN_DAYS_HOURS_TEXT.format(days=days, hours=hours)
    if days:
        return COUNTDOWN_DAYS_TEXT.format(days=days)
    if hours and minutes:
        return COUNTDOWN_HOURS_MINUTES_TEXT.format(hours=hours, minutes=minutes)
    if hours:
        return COUNTDOWN_HOURS_TEXT.format(hours=hours)
    return COUNTDOWN_MINUTES_TEXT.format(minutes=minutes)


def _past_text(anchor_at: int, now: int, tz: ZoneInfo, *, is_deadline: bool) -> str:
    # 不足 24 小时按实际时长说（昨天 23:59 截止、现在 00:01 只逾期 2 分钟），满 24 小时才按自然日数
    elapsed_minutes = (now - anchor_at) // MILLIS_PER_MINUTE
    hours, minutes = divmod(elapsed_minutes, MINUTES_PER_HOUR)
    if hours >= HOURS_PER_DAY:
        days = (to_local(now, tz).date() - to_local(anchor_at, tz).date()).days
        return (OVERDUE_DAYS_TEXT if is_deadline else PASSED_DAYS_TEXT).format(days=days)
    if not is_deadline:
        return PASSED_TODAY_TEXT
    if hours >= 1:
        return OVERDUE_HOURS_TEXT.format(hours=hours)
    if minutes >= 1:
        return OVERDUE_MINUTES_TEXT.format(minutes=minutes)
    return OVERDUE_JUST_NOW_TEXT


def relative_time(anchor_at: int | None, now: int, tz: ZoneInfo, *, is_deadline: bool) -> tuple[str, TimeTone]:
    """相对时间文案与语气。

    Args:
        is_deadline: 锚点是截止时间。过了截止时间叫「逾期」，过了开始时间只说「已过」「已开始」。
    """
    if anchor_at is None:
        return UNDATED_RELATIVE_TEXT, TimeTone.MUTED
    if anchor_at < now:
        return _past_text(anchor_at, now, tz, is_deadline=is_deadline), TimeTone.DANGER
    bucket = bucket_of(anchor_at, now, tz)
    if bucket == AgendaBucket.TODAY:
        countdown = countdown_text(anchor_at, now)
        # 不到一分钟时倒计时就是「现在」，不能再接「后」
        suffix = "" if countdown == COUNTDOWN_NOW_TEXT else COUNTDOWN_SUFFIX
        return countdown + suffix, TimeTone.ACCENT
    if bucket == AgendaBucket.TOMORROW:
        return TOMORROW_TEXT, TimeTone.ACCENT
    days = (to_local(anchor_at, tz).date() - to_local(now, tz).date()).days
    return REMAINING_DAYS_TEXT.format(days=days), TimeTone.INFO


def item_origin(item: NoticeItem) -> ItemOrigin:
    """事务来源；还没写进库、没填来源的对象按列的缺省值算群消息。"""
    return ItemOrigin(item.origin or ItemOrigin.GROUP)


def source_text(origin: ItemOrigin, group_id: int | None, labels: Mapping[int, str]) -> str:
    """来源的显示名（见 ``ItemView.source_label``）；群没有备注和群名时只给群号尾号。"""
    if origin != ItemOrigin.GROUP or group_id is None:
        return SOURCE_LABELS[origin]
    return labels.get(group_id) or GROUP_LABEL_FALLBACK.format(masked=mask_id(group_id))


def build_view(
    item: NoticeItem,
    now: int,
    tz: ZoneInfo,
    labels: Mapping[int, str],
    *,
    is_overdue: bool = False,
    has_feedback: bool = False,
    origins: ItemOrigins = NO_ORIGINS,
) -> ItemView:
    """把事务转成展示数据。

    Args:
        labels: 群号 → 显示名。
        is_overdue: 该事务已自动过期且从未处理过；强制归入「已逾期」分组。
        has_feedback: 该事务有过人工反馈；已过期且相关时据此标出「已确认相关」。
        origins: 来源 QQ 与按 QQ 筛选时的群；不在其中的事务用首个来源群。
    """
    is_snoozed = item_dao.is_snoozed(item, now)
    is_resurfaced = item_dao.is_resurfaced(item, now)
    source_group_id = origins.group_ids.get(item.id, item.group_id)
    origin = item_origin(item)
    anchor_at, is_deadline = anchor_time(item, now)
    if anchor_at is None:
        time_text = UNDATED_TIME_TEXT
    else:
        time_text = (DEADLINE_PREFIX if is_deadline else "") + format_moment(anchor_at, now, tz)
    relative_text, tone = relative_time(anchor_at, now, tz, is_deadline=is_deadline)
    if is_resurfaced:
        bucket = AgendaBucket.RESURFACED
    else:
        bucket = AgendaBucket.OVERDUE if is_overdue else bucket_of(anchor_at, now, tz)
    return ItemView(
        item=item,
        anchor_at=anchor_at,
        is_deadline_anchor=is_deadline,
        bucket=bucket,
        time_text=time_text,
        relative_text=relative_text,
        tone=TimeTone.DANGER if is_overdue else tone,
        group_label=source_text(origin, source_group_id, labels),
        is_overdue=is_overdue,
        is_confirmed_expired=has_feedback and item.is_relevant and item.status == ItemStatus.EXPIRED,
        qq_seqs=origins.qq_seqs.get(item.id, ()),
        source_group_id=source_group_id,
        is_unread=item_dao.is_unread(item, now),
        is_snoozed=is_snoozed,
        is_resurfaced=is_resurfaced,
        origin=origin,
        snooze_text=format_moment(item.snoozed_until, now, tz) if is_snoozed else "",
        snippet=" ".join(item.summary.split()),
    )


def _sort_key(view: ItemView) -> tuple[bool, int, int]:
    return view.anchor_at is None, view.anchor_at or 0, view.item.id


def _section_date(day: date) -> str:
    return SECTION_DATE_FORMAT.format(
        date=DATE_FORMAT.format(month=day.month, day=day.day),
        weekday=WEEKDAY_HEADER_FORMAT.format(weekday=WEEKDAY_TEXTS[day.weekday()]),
    )


def group_into_sections(views: Sequence[ItemView], now: int, tz: ZoneInfo) -> list[AgendaSection]:
    """按时间分组，组内按时间先后排。所有分组（``BUCKET_ORDER``）都会返回，没有事务的分组 ``views`` 为空。

    Args:
        now: 当前毫秒时间戳，与算 ``views`` 时用的是同一个。
        tz: 用户时区，「今天」「明天」标题里的日期按它算。
    """
    today = to_local(now, tz).date()
    dates = {
        AgendaBucket.TODAY: _section_date(today),
        AgendaBucket.TOMORROW: _section_date(today + timedelta(days=1)),
    }
    grouped: dict[AgendaBucket, list[ItemView]] = {bucket: [] for bucket in BUCKET_ORDER}
    for view in views:
        grouped[view.bucket].append(view)
    return [
        AgendaSection(bucket, sorted(grouped[bucket], key=_sort_key), dates.get(bucket, "")) for bucket in BUCKET_ORDER
    ]


def build_day_strip(sections: Sequence[AgendaSection], now: int, tz: ZoneInfo) -> DayStrip:
    """从「今天」页的分组算出日概要条。

    Args:
        sections: ``group_into_sections`` 的结果。
        now: 当前毫秒时间戳，与分组时用的是同一个。
        tz: 用户时区，「今天」「明天」按它算。
    """
    today = to_local(now, tz).date()
    tomorrow = today + timedelta(days=1)
    grouped = {section.bucket: section.views for section in sections}
    todays = grouped.get(AgendaBucket.TODAY, [])
    by_day: dict[date, list[DayEntry]] = {today: [], tomorrow: []}
    dated = [view for section in sections for view in section.views if view.anchor_at is not None]
    for view in sorted(dated, key=_sort_key):
        moment = to_local(view.anchor_at, tz)
        if moment.date() in by_day and view.anchor_at >= now and not view.is_overdue:
            clock = TIME_FORMAT.format(hour=moment.hour, minute=moment.minute)
            by_day[moment.date()].append(DayEntry(view, clock))
    return DayStrip(
        today_text=_section_date(today),
        tomorrow_text=_section_date(tomorrow),
        resurfaced_count=len(grouped.get(AgendaBucket.RESURFACED, [])),
        overdue_count=len(grouped.get(AgendaBucket.OVERDUE, [])),
        today_count=len(todays),
        confirmed_count=sum(view.item.status == ItemStatus.CONFIRMED for view in todays),
        upcoming=by_day[today],
        tomorrow=by_day[tomorrow],
    )


def _categories_by_day(views: Sequence[ItemView], tz: ZoneInfo) -> dict[date, list[str]]:
    by_day: dict[date, list[str]] = {}
    for view in sorted(views, key=_sort_key):
        if view.anchor_at is not None:
            by_day.setdefault(to_local(view.anchor_at, tz).date(), []).append(view.item.category)
    return by_day


def _day_cell(day: date, today: date, by_day: Mapping[date, Sequence[str]], *, month: int | None = None) -> DayCell:
    categories = by_day.get(day, ())
    return DayCell(
        day=day,
        weekday_text=WEEKDAY_TEXTS[day.weekday()],
        is_today=day == today,
        is_current_month=month is None or day.month == month,
        categories=tuple(dict.fromkeys(categories)),
        count=len(categories),
    )


def week_of(day: date) -> list[date]:
    """``day`` 所在的那一周，周一到周日。"""
    monday = day - timedelta(days=day.weekday())
    return [monday + timedelta(days=offset) for offset in range(DAYS_PER_WEEK)]


def detail_week(view: ItemView, now: int, tz: ZoneInfo) -> list[DetailDay]:
    """详情页的周条：锚点所在的那一周（周一到周日），没有锚点时取本周。

    标出今天、锚点日，以及改期前原定时间所在的日子（不在这一周就都不标；与现在时间相同的原定时间不标）。
    """
    today = to_local(now, tz).date()
    anchor_day = to_local(view.anchor_at, tz).date() if view.anchor_at is not None else None
    item = view.item
    # 原定时间与现在的时间相同（旧数据里没改的字段也写了原定时间）时不算原定日
    previous_times = (
        (item.previous_start_at, item.start_at),
        (item.previous_deadline_at, item.deadline_at),
    )
    previous_days = {
        to_local(previous, tz).date()
        for previous, current in previous_times
        if previous is not None and previous != current
    }
    return [
        DetailDay(
            day=day,
            weekday_text=WEEKDAY_TEXTS[day.weekday()],
            is_today=day == today,
            is_anchor=day == anchor_day,
            is_previous=day in previous_days,
        )
        for day in week_of(anchor_day or today)
    ]


def week_strip(views: Sequence[ItemView], now: int, tz: ZoneInfo) -> list[DayCell]:
    """本周七天，每天带当天事务的类别。"""
    today = to_local(now, tz).date()
    by_day = _categories_by_day(views, tz)
    return [_day_cell(day, today, by_day) for day in week_of(today)]


def timeline(views: Sequence[ItemView], now: int, tz: ZoneInfo, days: int) -> list[DayCell]:
    """从今天起连续 ``days`` 天，每天带当天事务的类别。"""
    today = to_local(now, tz).date()
    by_day = _categories_by_day(views, tz)
    return [_day_cell(today + timedelta(days=offset), today, by_day) for offset in range(days)]


def shift_month(first_day: date, months: int) -> date:
    """某月一号往前或往后挪若干个月，得到那个月的一号。"""
    index = first_day.year * MONTHS_PER_YEAR + first_day.month - 1 + months
    return date(index // MONTHS_PER_YEAR, index % MONTHS_PER_YEAR + 1, 1)


def _month_key(first_day: date) -> str | None:
    """``month`` 参数值；年份超出日历页允许的范围时为 None（不再给翻页链接）。"""
    if not MIN_CALENDAR_YEAR <= first_day.year <= MAX_CALENDAR_YEAR:
        return None
    return MONTH_PARAM_FORMAT.format(year=first_day.year, month=first_day.month)


def month_grid(views: Sequence[ItemView], now: int, tz: ZoneInfo, month: date | None = None) -> MonthView:
    """某月月历（缺省本月），首尾用相邻月份的日子补齐整周；带上一月、下一月的参数值。

    Args:
        month: 要显示的月份（取其年、月，日忽略）；None 表示本月。
    """
    today = to_local(now, tz).date()
    first_day = (month or today).replace(day=1)
    by_day = _categories_by_day(views, tz)
    weeks = [
        [_day_cell(day, today, by_day, month=first_day.month) for day in week]
        for week in Calendar().monthdatescalendar(first_day.year, first_day.month)
    ]
    return MonthView(
        MONTH_TITLE_FORMAT.format(year=first_day.year, month=first_day.month),
        weeks,
        is_current=first_day == today.replace(day=1),
        previous_key=_month_key(shift_month(first_day, -1)),
        next_key=_month_key(shift_month(first_day, 1)),
    )


def next_upcoming(views: Sequence[ItemView], now: int) -> ItemView | None:
    """最近一件还没到时间的事务；没有则为 None。"""
    upcoming = [view for view in views if view.anchor_at is not None and view.anchor_at >= now]
    return min(upcoming, key=_sort_key) if upcoming else None


def build_rail(
    views: Sequence[ItemView], now: int, tz: ZoneInfo, timeline_days: int, month: date | None = None
) -> RailView:
    """侧边面板：下一件事倒计时、本周周条、未来若干天时间轴、月历（缺省本月，``month`` 指定别的月）。"""
    next_view = next_upcoming(views, now)
    has_next = next_view is not None and next_view.anchor_at is not None
    return RailView(
        next_view=next_view,
        next_countdown=countdown_text(next_view.anchor_at, now) if has_next else "",
        week=week_strip(views, now, tz),
        timeline=timeline(views, now, tz, timeline_days),
        month=month_grid(views, now, tz, month),
    )


def local_midnight(day: date, tz: ZoneInfo) -> datetime:
    """某天在本地时区的零点。"""
    return datetime(day.year, day.month, day.day, tzinfo=tz)
