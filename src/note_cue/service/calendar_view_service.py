"""看板日历页：某一周的周时间线 / 日程、待确认面板、未来四周热力条。

与 ``calendar_service``（生成 ICS 订阅）不同，这里服务的是看板自己的日历页。

页面不允许内联样式，日历块的位置全部由这里算成「第几列、第几格起、跨几格、第几条车道」，
模板只把它们拼成 ``calendar.css`` 里预定义的 class。布局计算都是纯函数，「现在」由调用方传入。
"""

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.clock import from_local, to_local
from note_cue.consts.agenda_consts import (
    DATE_FORMAT,
    DEADLINE_PREFIX,
    MINUTES_PER_HOUR,
    MONTH_TITLE_FORMAT,
    TIME_FORMAT,
    WEEKDAY_TEXTS,
)
from note_cue.consts.calendar_consts import EVENT_DURATION_MINUTES
from note_cue.consts.calendar_view_consts import (
    GRID_START_HOUR,
    HEATMAP_MAX_LEVEL,
    HEATMAP_WEEK_CROSS_MONTH_FORMAT,
    HEATMAP_WEEK_FORMAT,
    LATE_COLUMN_START,
    LEGEND_CATEGORIES,
    MAX_CALENDAR_YEAR,
    MAX_LANES,
    MAX_SLOT_SPAN,
    MIN_CALENDAR_YEAR,
    MINUTES_PER_SLOT,
    MONTH_RANGE_CROSS_YEAR_FORMAT,
    MONTH_RANGE_SAME_YEAR_FORMAT,
    SLOT_COUNT,
    TIME_RANGE_FORMAT,
    WEEK_RANGE_FORMAT,
    WEEKDAY_HEADER_FORMAT,
)
from note_cue.consts.item_consts import ACTIVE_STATUSES, ItemCategory, ItemStatus
from note_cue.consts.web_consts import (
    CALENDAR_HEATMAP_WEEKS,
    DAYS_PER_WEEK,
    MAX_CALENDAR_ITEMS,
    CalendarView,
)
from note_cue.dao import group_dao, item_dao
from note_cue.dao.database import SessionFactory
from note_cue.dao.item_dao import ALL_QQ, QqFilter
from note_cue.model.orm import NoticeItem
from note_cue.service.agenda import ItemView, build_view, local_midnight, next_upcoming, week_of
from note_cue.service.dashboard_service import BoardSnapshot, load_item_origins

FIRST_CALENDAR_DAY = date(MIN_CALENDAR_YEAR, 1, 1)
LAST_CALENDAR_DAY = date(MAX_CALENDAR_YEAR, 12, 31)


@dataclass(frozen=True, slots=True)
class SlotRange:
    """一个块在网格里的竖向位置。"""

    start: int
    """起始格，从 1 数起，对应 ``.slot-start-N``。"""
    span: int
    """跨几格，对应 ``.slot-span-N``。"""
    is_clamped: bool
    """真实时间超出网格显示范围，被夹到了边缘。"""


@dataclass(frozen=True, slots=True)
class CalendarBlock:
    """周视图里一个有开始时间的块（或改期前「原定时间」的虚线块）。"""

    view: ItemView
    column: int
    """第几天，周一为 1。"""
    slots: SlotRange
    lane: int
    """并排时的车道，从 1 数起。"""
    lane_count: int
    """与它时间重叠的那一簇块一共占几条车道。"""
    time_text: str
    """真实时间，如「14:00 – 15:00」；夹到边缘时仍是真实时间。"""
    is_ghost: bool
    """改期前的原定时间，画成虚线半透明。"""
    is_ignored: bool

    @property
    def position_class(self) -> str:
        """定位用的 class，全部在 ``calendar.css`` 里预定义。"""
        return f"slot-start-{self.slots.start} slot-span-{self.slots.span} lane-{self.lane_count}-{self.lane}"

    @property
    def is_late_column(self) -> bool:
        """靠右的列，展开的卡片要向左弹出。"""
        return self.column >= LATE_COLUMN_START


@dataclass(frozen=True, slots=True)
class CalendarOverflow:
    """同一时刻块太多时收起来的那些，在最后一条车道上画成「+N」，点开（``<details>``）列出它们。"""

    column: int
    slots: SlotRange
    blocks: list[CalendarBlock]
    """被收起的块，按时间先后。"""

    @property
    def count(self) -> int:
        """收起的块数，即「+N」里的 N。"""
        return len(self.blocks)

    @property
    def lane(self) -> int:
        """总在最后一条车道。"""
        return MAX_LANES

    @property
    def position_class(self) -> str:
        """定位用的 class，与 ``CalendarBlock.position_class`` 同一套。"""
        return f"slot-start-{self.slots.start} slot-span-{self.slots.span} lane-{MAX_LANES}-{MAX_LANES}"

    @property
    def is_late_column(self) -> bool:
        """靠右的列，展开的列表要向左弹出。"""
        return self.column >= LATE_COLUMN_START


@dataclass(frozen=True, slots=True)
class DeadlineChip:
    """顶部「全天 / 截止」行里的一条：只有截止时间的事务（或其改期前的原定截止时间）。"""

    view: ItemView
    column: int
    time_text: str
    """截止时刻，如「12:00」。"""
    is_ghost: bool
    is_ignored: bool

    @property
    def is_late_column(self) -> bool:
        """靠右的列，展开的卡片要向左弹出。"""
        return self.column >= LATE_COLUMN_START


@dataclass(frozen=True, slots=True)
class AgendaEntry:
    """日程视图里的一行。"""

    view: ItemView
    time_text: str
    """「14:00 – 15:00」或「截止 12:00」。"""
    is_deadline: bool
    is_ignored: bool


@dataclass(frozen=True, slots=True)
class WeekDay:
    """这一周里的一天，以及落在这天的块、截止、日程行。"""

    day: date
    column: int
    weekday_text: str
    """「周一」。"""
    date_text: str
    """「12月14日」。"""
    is_today: bool
    blocks: list[CalendarBlock]
    """网格里直接画出来的块。"""
    overflows: list[CalendarOverflow]
    """同一时刻块太多时收起的部分，每个重叠簇最多一个。"""
    deadlines: list[DeadlineChip]
    entries: list[AgendaEntry]


@dataclass(frozen=True, slots=True)
class HourMark:
    """左侧小时刻度。"""

    slot: int
    text: str


@dataclass(frozen=True, slots=True)
class NowMarker:
    """当前时间线：今天那一列、精确到一格。"""

    column: int
    slot: int
    text: str


@dataclass(frozen=True, slots=True)
class HeatCell:
    """热力条里的一天。"""

    day: date
    is_today: bool
    is_past: bool
    category: str | None
    """当天最多的分类，决定方块颜色；没有事务为 None。"""
    level: int
    """事务数分档，0 表示没有，最多 ``HEATMAP_MAX_LEVEL``。"""
    count: int
    date_text: str


@dataclass(frozen=True, slots=True)
class HeatWeek:
    """热力条里的一周。"""

    label: str
    cells: list[HeatCell]


@dataclass(frozen=True, slots=True)
class CalendarPage:
    """日历页的数据。"""

    view: CalendarView
    today: date
    title: str
    """「2026年12月」；一周跨月时是「2026年11月 – 12月」。"""
    range_text: str
    """「12月14日 – 12月20日」。"""
    days: list[date]
    """当前显示的七天，周一到周日。"""
    week: list[WeekDay]
    views: list[ItemView]
    """时间（或改期前的原定时间）落在这七天里的事务。"""
    pending: list[ItemView]
    """右侧面板：待确认事务，不限于这一周；按时间先后，时间未定的排最后。
    看板快照被截断时只含其中最紧迫的那些。"""
    pending_total: int
    """库里待确认事务的真实总数（面板标题上的数字），不受快照条数上限影响。"""
    previous_day: date | None
    """「上一周」链接指向的日期；超出允许的年份范围为 None。"""
    next_day: date | None
    """「下一周」链接指向的日期；超出允许的年份范围为 None。"""
    is_current_week: bool
    now_marker: NowMarker | None
    """这一周包含今天、且现在落在网格显示范围内时才有。"""
    hour_marks: list[HourMark]
    heatmap: list[HeatWeek]
    """从本周起的未来四周（与正在看的哪一周无关）。"""
    next_view: ItemView | None
    """最近一件还没到时间的活跃事务。"""
    legend: tuple[ItemCategory, ...]

    @property
    def is_pending_truncated(self) -> bool:
        """待确认事务多于面板里列出的条数。"""
        return len(self.pending) < self.pending_total


def is_day_in_range(day: date) -> bool:
    """日期是否在日历页允许的年份范围内。"""
    return FIRST_CALENDAR_DAY <= day <= LAST_CALENDAR_DAY


def _minutes_from_grid_start(moment: datetime) -> int:
    return (moment.hour - GRID_START_HOUR) * MINUTES_PER_HOUR + moment.minute


def slot_range(moment: datetime, duration_minutes: int) -> SlotRange:
    """把本地时刻换算成网格里的格子：向下取整到起始格、向上取整到结束格，超出显示范围的夹到边缘。

    Args:
        moment: 块开始的本地时间。
        duration_minutes: 块的时长。
    """
    offset = _minutes_from_grid_start(moment)
    start = offset // MINUTES_PER_SLOT
    end = -(-(offset + duration_minutes) // MINUTES_PER_SLOT)
    if start >= SLOT_COUNT:
        return SlotRange(SLOT_COUNT, 1, True)
    if end <= 0:
        return SlotRange(1, 1, True)
    clamped_start, clamped_end = max(start, 0), min(end, SLOT_COUNT)
    is_clamped = (clamped_start, clamped_end) != (start, end)
    span = max(1, min(clamped_end - clamped_start, MAX_SLOT_SPAN))
    return SlotRange(clamped_start + 1, span, is_clamped)


def assign_lanes(ranges: Sequence[SlotRange]) -> list[tuple[int, int]]:
    """同一天里时间重叠的块并排：每块分到一条车道，并给出所在重叠簇的车道总数。

    贪心：按起始格排序，放进最早空出来的车道，车道数不设上限。一簇需要的车道超过 ``MAX_LANES`` 时，
    只保留前 ``MAX_LANES - 1`` 条车道上的块，其余收起（车道记为 0），最后一条车道留给「+N」入口，
    这样任何两个块都不会互相完全盖住。

    Returns:
        与 ``ranges`` 一一对应的 (车道, 车道总数)，车道从 1 数起；收起的块为 (0, ``MAX_LANES``)。
    """
    order = sorted(range(len(ranges)), key=lambda index: (ranges[index].start, -ranges[index].span, index))
    lanes_of: dict[int, int] = {}
    clusters: list[list[int]] = []
    lane_ends: list[int] = []
    cluster_end = 0
    for index in order:
        slot = ranges[index]
        end = slot.start + slot.span
        if slot.start >= cluster_end:
            clusters.append([])
            lane_ends = []
            cluster_end = 0
        free = [lane for lane, lane_end in enumerate(lane_ends) if lane_end <= slot.start]
        if free:
            lane = free[0]
        else:
            lane_ends.append(0)
            lane = len(lane_ends) - 1
        lane_ends[lane] = end
        lanes_of[index] = lane + 1
        clusters[-1].append(index)
        cluster_end = max(cluster_end, end)
    result = [(0, 0)] * len(ranges)
    for cluster in clusters:
        lane_count = max(lanes_of[index] for index in cluster)
        is_overflowing = lane_count > MAX_LANES
        for index in cluster:
            lane = lanes_of[index]
            if is_overflowing:
                result[index] = (lane if lane < MAX_LANES else 0, MAX_LANES)
            else:
                result[index] = (lane, lane_count)
    return result


def overflow_slots(ranges: Sequence[SlotRange]) -> SlotRange:
    """「+N」入口的位置：从被收起的块里最早的起始格开始，跨到其中最晚的结束格（不超过 ``MAX_SLOT_SPAN``）。

    Args:
        ranges: 被收起的那些块的格子，不能为空。
    """
    first = min(slot.start for slot in ranges)
    last = max(slot.start + slot.span for slot in ranges)
    return SlotRange(first, max(1, min(last - first, MAX_SLOT_SPAN)), is_clamped=False)


def _clock(moment: datetime) -> str:
    return TIME_FORMAT.format(hour=moment.hour, minute=moment.minute)


def _time_range_text(moment: datetime) -> str:
    end = moment + timedelta(minutes=EVENT_DURATION_MINUTES)
    return TIME_RANGE_FORMAT.format(start=_clock(moment), end=_clock(end))


@dataclass(slots=True)
class _Placement:
    """布局过程中的中间结果：某个时刻落在这一周的哪一天。"""

    view: ItemView
    moment: datetime
    is_ghost: bool
    is_deadline: bool


def _placements(view: ItemView, days: Sequence[date], tz: ZoneInfo) -> list[_Placement]:
    """一条事务在这一周里要画的东西：开始时间块、截止条、原定时间的虚线块或虚线截止条。

    开始时间与截止时间各自独立：落在这一周的都画，两者同在一周时块和截止条都有。
    """
    item = view.item
    week = set(days)

    def local_in_week(millis: int | None) -> datetime | None:
        """毫秒时间戳转成本地时间；不在这一周（或为空）时返回 None。"""
        if millis is None:
            return None
        moment = to_local(millis, tz)
        return moment if moment.date() in week else None

    start = local_in_week(item.start_at)
    deadline = local_in_week(item.deadline_at)
    placements: list[_Placement] = []
    # 开始和截止各自判断是否落在这一周，分别出块（C-8：两者同在一周时截止也要显示）
    if start is not None:
        placements.append(_Placement(view, start, is_ghost=False, is_deadline=False))
    if deadline is not None:
        placements.append(_Placement(view, deadline, is_ghost=False, is_deadline=True))
    previous_start = local_in_week(item.previous_start_at)
    if previous_start is not None and item.previous_start_at != item.start_at:
        placements.append(_Placement(view, previous_start, is_ghost=True, is_deadline=False))
    previous_deadline = local_in_week(item.previous_deadline_at)
    is_deadline_only = item.start_at is None and item.previous_start_at is None
    if previous_deadline is not None and is_deadline_only and item.previous_deadline_at != item.deadline_at:
        placements.append(_Placement(view, previous_deadline, is_ghost=True, is_deadline=True))
    return placements


def _overflows(column: int, hidden: Sequence[CalendarBlock]) -> list[CalendarOverflow]:
    """把收起的块按重叠簇归成一个个「+N」：彼此时间相连的收在同一个入口里。"""
    groups: list[list[CalendarBlock]] = []
    group_end = 0
    for block in sorted(hidden, key=lambda entry: (entry.slots.start, entry.view.item.id)):
        block_end = block.slots.start + block.slots.span
        if not groups or block.slots.start >= group_end:
            groups.append([])
            group_end = block_end
        groups[-1].append(block)
        group_end = max(group_end, block_end)
    return [CalendarOverflow(column, overflow_slots([block.slots for block in group]), group) for group in groups]


def _build_day(day: date, column: int, today: date, placements: Sequence[_Placement]) -> WeekDay:
    timed = sorted((p for p in placements if not p.is_deadline), key=lambda p: (p.moment, p.view.item.id))
    ranges = [slot_range(p.moment, EVENT_DURATION_MINUTES) for p in timed]
    lanes = assign_lanes(ranges)
    all_blocks = [
        CalendarBlock(
            view=p.view,
            column=column,
            slots=slots,
            lane=lane,
            lane_count=lane_count,
            time_text=_time_range_text(p.moment),
            is_ghost=p.is_ghost,
            is_ignored=p.view.item.status == ItemStatus.IGNORED,
        )
        for p, slots, (lane, lane_count) in zip(timed, ranges, lanes, strict=True)
    ]
    blocks = [block for block in all_blocks if block.lane]
    deadline_placements = sorted((p for p in placements if p.is_deadline), key=lambda p: (p.moment, p.view.item.id))
    deadlines = [
        DeadlineChip(
            view=p.view,
            column=column,
            time_text=_clock(p.moment),
            is_ghost=p.is_ghost,
            is_ignored=p.view.item.status == ItemStatus.IGNORED,
        )
        for p in deadline_placements
    ]
    real = sorted((p for p in placements if not p.is_ghost), key=lambda p: (p.moment, p.view.item.id))
    entries = [
        AgendaEntry(
            view=p.view,
            time_text=DEADLINE_PREFIX + _clock(p.moment) if p.is_deadline else _time_range_text(p.moment),
            is_deadline=p.is_deadline,
            is_ignored=p.view.item.status == ItemStatus.IGNORED,
        )
        for p in real
    ]
    return WeekDay(
        day=day,
        column=column,
        weekday_text=WEEKDAY_HEADER_FORMAT.format(weekday=WEEKDAY_TEXTS[day.weekday()]),
        date_text=DATE_FORMAT.format(month=day.month, day=day.day),
        is_today=day == today,
        blocks=blocks,
        overflows=_overflows(column, [block for block in all_blocks if not block.lane]),
        deadlines=deadlines,
        entries=entries,
    )


def build_week(views: Sequence[ItemView], days: Sequence[date], today: date, tz: ZoneInfo) -> list[WeekDay]:
    """把事务排进周一到周日七列。

    有开始时间的画成 ``EVENT_DURATION_MINUTES`` 长的块；只有截止时间的进顶部「全天 / 截止」行；
    改期前的原定时间落在这一周时再画一个虚线块（或虚线截止条），不在这一周就不画。
    """
    by_day: dict[date, list[_Placement]] = {day: [] for day in days}
    for view in views:
        for placement in _placements(view, days, tz):
            by_day[placement.moment.date()].append(placement)
    return [_build_day(day, column, today, by_day[day]) for column, day in enumerate(days, start=1)]


def hour_marks() -> list[HourMark]:
    """网格左侧每个整点的刻度。"""
    slots_per_hour = MINUTES_PER_HOUR // MINUTES_PER_SLOT
    return [
        HourMark(slot=index * slots_per_hour + 1, text=TIME_FORMAT.format(hour=GRID_START_HOUR + index, minute=0))
        for index in range(SLOT_COUNT // slots_per_hour)
    ]


def now_marker(now: int, days: Sequence[date], tz: ZoneInfo) -> NowMarker | None:
    """当前时间线的位置；这一周不含今天、或现在不在网格显示范围内时为 None。"""
    moment = to_local(now, tz)
    if moment.date() not in days:
        return None
    slot = _minutes_from_grid_start(moment) // MINUTES_PER_SLOT
    if not 0 <= slot < SLOT_COUNT:
        return None
    return NowMarker(column=days.index(moment.date()) + 1, slot=slot + 1, text=_clock(moment))


def _placement_days(item: NoticeItem, tz: ZoneInfo) -> list[date]:
    """事务在日历上出现的日子：开始日与截止日（同一天只算一次），与周视图的出块口径一致。"""
    times = (item.start_at, item.deadline_at)
    return list(dict.fromkeys(to_local(millis, tz).date() for millis in times if millis is not None))


def _heat_label(first: date, last: date) -> str:
    template = HEATMAP_WEEK_FORMAT if first.month == last.month else HEATMAP_WEEK_CROSS_MONTH_FORMAT
    return template.format(month=first.month, day=first.day, end_month=last.month, end_day=last.day)


def build_heatmap(items: Sequence[NoticeItem], today: date, tz: ZoneInfo) -> list[HeatWeek]:
    """从本周一起 ``CALENDAR_HEATMAP_WEEKS`` 周，每天按当天事务最多的分类上色、按件数分档。

    一件事务在开始日和截止日各算一次（同一天只算一次），与周视图的出块口径一致。
    """
    by_day: dict[date, list[str]] = {}
    for item in sorted(items, key=lambda entry: (entry.start_at or entry.deadline_at or 0, entry.id)):
        for day in _placement_days(item, tz):
            by_day.setdefault(day, []).append(item.category)
    monday = week_of(today)[0]
    weeks: list[HeatWeek] = []
    for week_index in range(CALENDAR_HEATMAP_WEEKS):
        days = [monday + timedelta(days=week_index * DAYS_PER_WEEK + offset) for offset in range(DAYS_PER_WEEK)]
        cells = []
        for day in days:
            categories = by_day.get(day, [])
            top = Counter(categories).most_common(1)
            cells.append(
                HeatCell(
                    day=day,
                    is_today=day == today,
                    is_past=day < today,
                    category=top[0][0] if top else None,
                    level=min(len(categories), HEATMAP_MAX_LEVEL),
                    count=len(categories),
                    date_text=DATE_FORMAT.format(month=day.month, day=day.day),
                )
            )
        weeks.append(HeatWeek(label=_heat_label(days[0], days[-1]), cells=cells))
    return weeks


def month_title(days: Sequence[date]) -> str:
    """页头标题：这一周所在的月份；跨月时写成区间。"""
    first, last = days[0], days[-1]
    if (first.year, first.month) == (last.year, last.month):
        return MONTH_TITLE_FORMAT.format(year=first.year, month=first.month)
    template = MONTH_RANGE_SAME_YEAR_FORMAT if first.year == last.year else MONTH_RANGE_CROSS_YEAR_FORMAT
    return template.format(year=first.year, month=first.month, end_year=last.year, end_month=last.month)


def _pending_sort_key(view: ItemView) -> tuple[bool, int, int]:
    return view.anchor_at is None, view.anchor_at or 0, view.item.id


def _neighbor_week(monday: date, weeks: int) -> date | None:
    try:
        target = monday + timedelta(days=weeks * DAYS_PER_WEEK)
    except OverflowError:
        return None
    return target if is_day_in_range(target) else None


def _is_timed_between(item: NoticeItem, range_start: int, range_end: int) -> bool:
    """与 ``item_dao.list_timed_between`` 同口径：开始、截止或改期前的原定时间落在 [range_start, range_end) 内。"""
    times = (item.start_at, item.deadline_at, item.previous_start_at, item.previous_deadline_at)
    return any(value is not None and range_start <= value < range_end for value in times)


class CalendarViewService:
    """日历页服务。"""

    def __init__(self, session_factory: SessionFactory, tz: ZoneInfo) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            tz: 本地时区。
        """
        self._session_factory = session_factory
        self._tz = tz

    @staticmethod
    async def _load_week_and_heat(
        session: AsyncSession,
        user_id: int,
        week: tuple[int, int],
        heat: tuple[int, int],
        statuses: Sequence[str],
        qq: QqFilter,
    ) -> tuple[list[NoticeItem], list[NoticeItem]]:
        """这一周的事务（按 ``statuses``）与热力条四周的活跃事务。

        这一周在热力条范围内时只查一次再切分；取满上限说明可能有没取到的，切分就不准了，退回各查一次。
        """
        if heat[0] <= week[0] and week[1] <= heat[1]:
            rows = await item_dao.list_timed_between(session, user_id, *heat, statuses, MAX_CALENDAR_ITEMS, qq=qq)
            if len(rows) < MAX_CALENDAR_ITEMS:
                items = [item for item in rows if _is_timed_between(item, *week)]
                return items, [item for item in rows if item.status in ACTIVE_STATUSES]
        items = await item_dao.list_timed_between(session, user_id, *week, statuses, MAX_CALENDAR_ITEMS, qq=qq)
        heat_items = await item_dao.list_timed_between(
            session, user_id, *heat, ACTIVE_STATUSES, MAX_CALENDAR_ITEMS, qq=qq
        )
        return items, heat_items

    async def page(
        self,
        user_id: int,
        view: CalendarView,
        anchor: date | None,
        *,
        is_showing_ignored: bool,
        snapshot: BoardSnapshot,
        qq: QqFilter = ALL_QQ,
    ) -> CalendarPage:
        """载入该用户 ``anchor`` 所在那一周的事务、待确认面板与未来四周热力条。

        Args:
            user_id: 当前用户；``snapshot`` 必须是同一用户的快照。
            view: 周视图或日程视图。
            anchor: 这一周里的任意一天；None 表示今天。调用方保证在 ``is_day_in_range`` 范围内。
            is_showing_ignored: 是否也显示已忽略的事务。
            snapshot: 本次请求已经载入的看板快照。「现在」取它的 ``now``，待确认面板和「下一件事」用它的
                活跃事务，导航计数也用同一份，一次请求只查一次活跃事务。
            qq: 只看来自这些 QQ 的事务；``snapshot`` 必须按同样的条件载入。

        Raises:
            DAOError: 查询失败。
        """
        now = snapshot.now
        tz = self._tz
        today = to_local(now, tz).date()
        days = week_of(anchor or today)
        range_start = from_local(local_midnight(days[0], tz), tz)
        range_end = from_local(local_midnight(days[-1] + timedelta(days=1), tz), tz)
        this_week = week_of(today)
        heat_start = from_local(local_midnight(this_week[0], tz), tz)
        heat_end_day = this_week[0] + timedelta(days=CALENDAR_HEATMAP_WEEKS * DAYS_PER_WEEK)
        heat_end = from_local(local_midnight(heat_end_day, tz), tz)
        statuses = (*ACTIVE_STATUSES, ItemStatus.IGNORED) if is_showing_ignored else ACTIVE_STATUSES
        async with self._session_factory() as session:
            items, heat_items = await self._load_week_and_heat(
                session, user_id, (range_start, range_end), (heat_start, heat_end), statuses, qq
            )
            labels = await group_dao.get_group_labels(session, user_id)
            pending_total = await item_dao.count_active(session, user_id, statuses=(ItemStatus.PENDING,), qq=qq)
            origins = await load_item_origins(session, user_id, [*items, *heat_items], qq)
        week_views = [build_view(item, now, tz, labels, origins=origins) for item in items]
        active = [entry for entry in snapshot.views if not entry.is_overdue]
        # 快照截断时按时间早的在前保留，最远的未来事务可能被截掉；热力条覆盖的四周事务单独查过，
        # 一并纳入「下一件事」的候选，保证近期的下一件事不会因为截断而丢失
        heat_views = [build_view(item, now, tz, labels, origins=origins) for item in heat_items]
        candidates = list({entry.item.id: entry for entry in (*active, *heat_views)}.values())
        return CalendarPage(
            view=view,
            today=today,
            title=month_title(days),
            range_text=WEEK_RANGE_FORMAT.format(
                month=days[0].month, day=days[0].day, end_month=days[-1].month, end_day=days[-1].day
            ),
            days=days,
            week=build_week(week_views, days, today, tz),
            views=week_views,
            pending=sorted((view for view in active if view.item.status == ItemStatus.PENDING), key=_pending_sort_key),
            pending_total=pending_total,
            previous_day=_neighbor_week(days[0], -1),
            next_day=_neighbor_week(days[0], 1),
            is_current_week=today in days,
            now_marker=now_marker(now, days, tz),
            hour_marks=hour_marks(),
            heatmap=build_heatmap(heat_items, today, tz),
            next_view=next_upcoming(candidates, now),
            legend=LEGEND_CATEGORIES,
        )
