"""看板查询与群分级管理。"""

from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.clock import day_key, from_local, now_millis, to_local
from note_cue.consts.group_consts import DEFAULT_GROUP_SORT, MAX_BULK_GROUPS, GroupSortField, GroupTier
from note_cue.consts.item_consts import ACTIVE_STATUSES, ItemStatus, Urgency
from note_cue.consts.time_consts import MILLIS_PER_DAY
from note_cue.consts.web_consts import (
    ACTIVITY_BAR_LEVELS,
    GROUP_ACTIVITY_DAYS,
    MAX_AGENDA_ITEMS,
    MAX_OVERDUE_ITEMS,
    OVERDUE_LOOKBACK_DAYS,
    UPCOMING_TIMELINE_DAYS,
    InboxSortField,
    ListScope,
)
from note_cue.dao import (
    feedback_dao,
    group_dao,
    item_dao,
    llm_usage_dao,
    notification_dao,
    qq_stats_dao,
    raw_message_dao,
    user_qq_dao,
)
from note_cue.dao.database import SessionFactory
from note_cue.dao.item_dao import ALL_QQ, ItemQuery, QqFilter
from note_cue.dao.llm_usage_dao import UsageSummary
from note_cue.model.orm import Feedback, GroupInfo, NoticeItem, NotificationLog
from note_cue.service.agenda import (
    AgendaSection,
    DetailDay,
    ItemOrigins,
    ItemView,
    RailView,
    build_rail,
    build_view,
    detail_week,
    group_into_sections,
    local_midnight,
)
from note_cue.service.errors import GroupNotFoundError, InvalidInputError, ItemNotFoundError, TooManyGroupsError
from note_cue.service.quota_service import ensure_group_limit

ARCHIVED_STATUSES = (ItemStatus.IGNORED, ItemStatus.EXPIRED)
"""「已归档」页包含的状态。"""
AGENDA_SCOPES = frozenset({ListScope.TODAY, ListScope.INBOX})
"""日程类列表页：一次载入、按时间分组，不分页。"""


def scoped_query(scope: ListScope, query: ItemQuery, now: int) -> ItemQuery:
    """给分页列表页的查询加上该页固有的条件：归档只看已忽略与已过期，加星标、已延后各看各的，全部事务不加。

    列表、批量「选择全部符合条件的」、上一条 / 下一条都经过这里，口径不会分叉。
    """
    match scope:
        case ListScope.ARCHIVE:
            return replace(query, statuses=ARCHIVED_STATUSES)
        case ListScope.STARRED:
            return replace(query, is_starred_only=True)
        case ListScope.SNOOZED:
            return replace(query, snoozed_at=now)
        case _:
            return query


def agenda_statuses(scope: ListScope) -> tuple[ItemStatus, ...]:
    """日程类列表页载入哪些活跃事务：收件箱只看待确认，今天全看（两者都另带已逾期的）。"""
    return (ItemStatus.PENDING,) if scope == ListScope.INBOX else ACTIVE_STATUSES


@dataclass(frozen=True, slots=True)
class DashboardStats:
    """看板顶部统计。"""

    status_counts: dict[str, int]
    message_count: int
    usage_today: UsageSummary


@dataclass(frozen=True, slots=True)
class ItemDetail:
    """事务详情：事务本身、来源消息、反馈与推送记录。"""

    item: NoticeItem
    feedbacks: list[Feedback]
    notifications: list[NotificationLog]
    group_names: dict[int, str]
    """群号到群名，来源消息展示用。"""
    view: ItemView
    """与列表页同口径的展示数据（相对时间、语气、锚点是否截止时间、是否已逾期）。"""
    week: list[DetailDay]
    """锚点所在周（没有锚点则本周）的七天，标出今天、锚点日、改期前的原定日。"""
    message_qq_seqs: Mapping[int, tuple[int, ...]]
    """来源消息 id → 收到它的 QQ 编号（账号内，升序）。"""

    @property
    def is_confirmed(self) -> bool:
        """已确认相关：状态为已确认，或已过期且人工确认过（这时不再显示「确认」按钮）。"""
        return self.item.status == ItemStatus.CONFIRMED or self.view.is_confirmed_expired

    @property
    def is_ignored(self) -> bool:
        """已忽略（这时不再显示「忽略」按钮）。"""
        return self.item.status == ItemStatus.IGNORED


@dataclass(frozen=True, slots=True)
class NavCounts:
    """侧边栏导航上的数字。"""

    today: int
    """已逾期加上今天的事务数，不含延后中的。"""
    inbox: int
    """收件箱列表（待确认加上已逾期，不含延后中的）里未读的事务数。"""


@dataclass(frozen=True, slots=True)
class QqItemCounts:
    """各 QQ（账号内编号）名下的事务，切换器用。"""

    pending: Mapping[int, int]
    """编号 → 待确认的事务数，不含延后中的；没有的不在表里。同一条事务来自几个 QQ 就各算一次。"""
    retired_with_items: Collection[int]
    """已停用的 QQ 里，名下还有事务（不论状态）的编号。"""


@dataclass(frozen=True, slots=True)
class BoardSnapshot:
    """某一时刻的活跃事务与逾期事务，「今天」「收件箱」、侧边面板、日历的待确认都从它算出，避免重复查库。

    事务多于上限时 ``views`` 只含按时间紧迫度排在前面的那些，``total`` 与导航计数仍是库里的真实数量。
    """

    now: int
    views: list[ItemView]
    """活跃事务与已逾期事务的展示数据，未排序。"""
    total: int
    """符合载入条件的事务总数（活跃 + 已逾期），不受条数上限影响。"""
    counts: NavCounts
    """侧边栏导航计数（按 COUNT 统计，不受载入条件和条数上限影响）。"""

    @property
    def is_truncated(self) -> bool:
        """事务多于上限，``views`` 只含最紧迫的一部分。"""
        return len(self.views) < self.total

    def nav_counts(self) -> NavCounts:
        """导航计数。"""
        return self.counts


@dataclass(frozen=True, slots=True)
class ListPage:
    """列表页的数据。"""

    scope: ListScope
    sections: list[AgendaSection]
    """分组列表；不分组的页面只有一个 ``bucket`` 为 None 的分组。"""
    total: int
    """符合条件的事务总数；分组页被截断时大于实际列出的条数。"""
    page: int
    page_count: int
    is_truncated: bool = False
    """分组页的事务多于上限，只列出了最紧迫的那些（页面上给出提示）。"""
    offset: int = 0
    """本页之前还有多少条。"""

    @property
    def range_start(self) -> int:
        """本页第一条是第几条，从 1 数起；本页为空时为 0。"""
        return self.offset + 1 if self.views else 0

    @property
    def range_end(self) -> int:
        """本页最后一条是第几条；本页为空时为 0。"""
        return self.offset + len(self.views) if self.views else 0

    @property
    def is_agenda(self) -> bool:
        """是否日程类列表页（「今天」「收件箱」）。"""
        return self.scope in AGENDA_SCOPES

    @property
    def is_grouped(self) -> bool:
        """是否按时间分组：日程类列表页按默认的时间紧迫度排时分组；收件箱改按别的字段排时平铺。"""
        return self.is_agenda and any(section.bucket is not None for section in self.sections)

    @property
    def views(self) -> list[ItemView]:
        """按页面上的先后顺序排好的全部事务。"""
        return [view for section in self.sections for view in section.views]

    def find(self, item_id: int | None) -> ItemView | None:
        """按 id 找当前页里的事务；没给 id 或不在当前页时返回 None。"""
        return next((view for view in self.views if view.item.id == item_id), None)

    def neighbor_ids(self, item_id: int) -> tuple[int | None, int | None]:
        """某条事务在本页里的上一条与下一条的 id；到头了、或它不在本页时为 None。"""
        item_ids = [view.item.id for view in self.views]
        if item_id not in item_ids:
            return None, None
        index = item_ids.index(item_id)
        return item_ids[index - 1] if index else None, next(iter(item_ids[index + 1 :]), None)

    def with_read(self, item_id: int) -> "ListPage":
        """把其中一条换成已读的副本：载入之后才标为已读时用，不必再查一遍。"""
        sections = [
            replace(
                section,
                views=[replace(view, is_unread=False) if view.item.id == item_id else view for view in section.views],
            )
            for section in self.sections
        ]
        return replace(self, sections=sections)


@dataclass(frozen=True, slots=True)
class GroupView:
    """群分级页的一行。"""

    group: GroupInfo
    daily_counts: tuple[int, ...]
    """最近若干天每天的消息数，旧的在前，最后一个是今天。"""
    bar_levels: tuple[int, ...]
    """与 ``daily_counts`` 对应的柱高档位，0 到 ``ACTIVITY_BAR_LEVELS``，全页统一按最忙的一天归一。"""
    message_total: int
    item_count: int
    qq_seqs: tuple[int, ...] = ()
    """现在在这个群里的 QQ（账号内编号，升序）。"""


def group_display_name(group: GroupInfo) -> str:
    """群的显示名：自己写的备注优先，其次群名；都没有时为空串。"""
    return group.note or group.name


@dataclass(frozen=True, slots=True)
class GroupFilter:
    """群分级页的筛选与排序条件。Web 层已按长度与白名单校验过。"""

    query: str = ""
    """搜索词，按显示名与群名做不区分大小写的子串匹配；空串不过滤。"""
    tier: GroupTier | None = None
    sort: GroupSortField = DEFAULT_GROUP_SORT
    qq_seqs: tuple[int, ...] = ()
    """只看这些 QQ 所在的群（账号内编号，已确认属于当前用户）；空为不限。分级本身对该群的所有 QQ 生效。"""

    @property
    def has_group_condition(self) -> bool:
        """是否按群名或分级筛选（不含 QQ：它由切换器控制，「清除筛选」不动它）。"""
        return bool(self.query) or self.tier is not None

    @property
    def is_filtering(self) -> bool:
        """是否带了会缩小集合的条件（排序不算）。"""
        return self.has_group_condition or bool(self.qq_seqs)

    def matches(self, group: GroupInfo, group_qq_seqs: Collection[int] = ()) -> bool:
        """群是否落在筛选条件内。只看库里的字段，不依赖消息统计，按条件批量时可以单独重算。

        Args:
            group_qq_seqs: 现在在这个群里的 QQ 编号。
        """
        if self.qq_seqs and set(self.qq_seqs).isdisjoint(group_qq_seqs):
            return False
        if self.tier is not None and group.tier != self.tier:
            return False
        if not self.query:
            return True
        needle = self.query.casefold()
        return needle in group.note.casefold() or needle in group.name.casefold()


GROUP_SORT_KEYS: dict[GroupSortField, Callable[[GroupView], tuple[object, ...]]] = {
    GroupSortField.ACTIVITY: lambda view: (-view.message_total, view.group.group_id),
    # 没有名字的群排最后，免得一串「未命名群」挤在最前面
    GroupSortField.NAME: lambda view: (
        not group_display_name(view.group),
        group_display_name(view.group).casefold(),
        view.group.group_id,
    ),
}


@dataclass(frozen=True, slots=True)
class GroupListing:
    """群分级页的数据：全部群（顶部统计用）与筛选、排序后的群。"""

    all_rows: list[GroupView]
    rows: list[GroupView]


@dataclass(frozen=True, slots=True)
class BulkTierResult:
    """批量设置分级的结果。"""

    updated: int
    """实际更新的群数。"""


INBOX_SORT_KEYS: dict[InboxSortField, Callable[[ItemView], tuple[bool, int, int]]] = {
    # 没有截止时间的排最后；同截止时间新建的在前
    InboxSortField.DEADLINE: lambda view: (
        view.item.deadline_at is None,
        view.item.deadline_at or 0,
        -view.item.id,
    ),
    InboxSortField.CREATED: lambda view: (False, -view.item.gmt_create, -view.item.id),
}
"""收件箱平铺排序的排序键（``URGENCY`` 走按时间分组，不在表里）。与 ``/items`` 的同名排序同口径。"""


def _flat_page(scope: ListScope, views: list[ItemView], total: int, page: int, page_size: int) -> ListPage:
    page_count = max(1, (total + page_size - 1) // page_size)
    return ListPage(scope, [AgendaSection(None, views)], total, page, page_count, offset=(page - 1) * page_size)


def _is_overdue(item: NoticeItem, *, has_feedback: bool, now: int) -> bool:
    """与 ``item_dao.list_recent_expired_unhandled`` 同口径：自动过期、从未反馈、时间在回看窗口内，且不是手动新建的。"""
    if item.group_id is None or item.status != ItemStatus.EXPIRED or has_feedback:
        return False
    overdue_after = now - OVERDUE_LOOKBACK_DAYS * MILLIS_PER_DAY
    return any(value is not None and value >= overdue_after for value in (item.start_at, item.deadline_at))


def _bar_level(count: int, busiest: int) -> int:
    """消息数换成柱高档位；有消息就至少一档，免得和「没有消息」分不清。"""
    if count <= 0 or busiest <= 0:
        return 0
    return max(1, round(count * ACTIVITY_BAR_LEVELS / busiest))


async def load_item_origins(
    session: AsyncSession, user_id: int, items: Sequence[NoticeItem], qq: QqFilter
) -> ItemOrigins:
    """这些事务各自来自哪些 QQ；按 QQ 筛选时，连同所选 QQ 收到的那条来源所在的群。

    Raises:
        DAOError: 查询失败。
    """
    item_ids = {item.id for item in items}
    return ItemOrigins(
        qq_seqs=await item_dao.map_item_qq_seqs(session, user_id, item_ids),
        group_ids=await item_dao.map_item_groups(session, user_id, item_ids, qq),
    )


class DashboardService:
    """看板服务。"""

    def __init__(self, session_factory: SessionFactory, tz: ZoneInfo) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            tz: 本地时区（统计「今天」用）。
        """
        self._session_factory = session_factory
        self._tz = tz

    async def stats(self, user_id: int, qq: QqFilter = ALL_QQ) -> DashboardStats:
        """该用户的统计数据；``qq`` 只影响事务数与消息数，模型用量总是整个账号的（每条消息只处理一次）。"""
        async with self._session_factory() as session:
            return DashboardStats(
                status_counts=await item_dao.count_by_status(session, user_id, qq=qq),
                message_count=await qq_stats_dao.count_messages_from(session, user_id, qq),
                usage_today=await llm_usage_dao.summarize_day(session, user_id, day_key(now_millis(), self._tz)),
            )

    def _tomorrow_start(self, now: int) -> int:
        tomorrow = to_local(now, self._tz).date() + timedelta(days=1)
        return from_local(local_midnight(tomorrow, self._tz), self._tz)

    async def _count_nav(
        self, session: AsyncSession, user_id: int, now: int, qq: QqFilter, overdue: int | None = None
    ) -> NavCounts:
        """导航计数；``overdue`` 为调用方已经数过的不限紧急度的已逾期数，传入可省一次查询。"""
        overdue_after = now - OVERDUE_LOOKBACK_DAYS * MILLIS_PER_DAY
        if overdue is None:
            overdue = await item_dao.count_recent_expired_unhandled(session, user_id, overdue_after, qq=qq)
        due_today = await item_dao.count_due_by(session, user_id, now, self._tomorrow_start(now), qq=qq)
        unread = await item_dao.count_active(
            session, user_id, statuses=agenda_statuses(ListScope.INBOX), qq=qq, visible_at=now, unread_at=now
        )
        # 已逾期的一条都没有时，未读的也不会有，省一次查询
        if overdue:
            unread += await item_dao.count_recent_expired_unhandled(
                session, user_id, overdue_after, qq=qq, unread_at=now
            )
        return NavCounts(today=due_today + overdue, inbox=unread)

    async def count_items_by_qq(self, user_id: int, retired_seqs: Collection[int] = ()) -> QqItemCounts:
        """该用户各 QQ 名下的待确认数（不含延后中的），以及已停用的 QQ 里哪些还有事务。

        Args:
            retired_seqs: 已停用的 QQ 编号；没有时不查历史事务。

        Raises:
            DAOError: 查询失败。
        """
        async with self._session_factory() as session:
            return QqItemCounts(
                pending=await item_dao.count_by_qq(
                    session, user_id, statuses=(ItemStatus.PENDING,), visible_at=now_millis()
                ),
                retired_with_items=await item_dao.list_qq_seqs_with_items(session, user_id, retired_seqs),
            )

    async def nav_counts(self, user_id: int, qq: QqFilter = ALL_QQ) -> NavCounts:
        """该用户的侧边栏导航计数：几条 COUNT 查询，不载入事务。

        Raises:
            DAOError: 查询失败。
        """
        async with self._session_factory() as session:
            return await self._count_nav(session, user_id, now_millis(), qq)

    async def _load_snapshot(
        self,
        session: AsyncSession,
        user_id: int,
        now: int,
        labels: dict[int, str],
        statuses: Sequence[str],
        urgency: Urgency | None,
        qq: QqFilter,
        *,
        is_hiding_snoozed: bool,
    ) -> BoardSnapshot:
        visible_at = now if is_hiding_snoozed else None
        overdue_after = now - OVERDUE_LOOKBACK_DAYS * MILLIS_PER_DAY
        active = await item_dao.list_active(
            session, user_id, MAX_AGENDA_ITEMS, statuses=statuses, urgency=urgency, qq=qq, visible_at=visible_at
        )
        overdue = await item_dao.list_recent_expired_unhandled(
            session, user_id, overdue_after, MAX_OVERDUE_ITEMS, urgency=urgency, qq=qq
        )
        # 没取满上限就是全部，不必再数一遍
        overdue_total = len(overdue)
        if overdue_total >= MAX_OVERDUE_ITEMS:
            overdue_total = await item_dao.count_recent_expired_unhandled(
                session, user_id, overdue_after, urgency=urgency, qq=qq
            )
        active_total = len(active)
        if active_total >= MAX_AGENDA_ITEMS:
            active_total = await item_dao.count_active(
                session, user_id, statuses=statuses, urgency=urgency, qq=qq, visible_at=visible_at
            )
        total = overdue_total + active_total
        counts = await self._count_nav(session, user_id, now, qq, overdue_total if urgency is None else None)
        origins = await load_item_origins(session, user_id, [*active, *overdue], qq)
        views = [build_view(item, now, self._tz, labels, origins=origins) for item in active]
        views += [build_view(item, now, self._tz, labels, is_overdue=True, origins=origins) for item in overdue]
        return BoardSnapshot(now, views, total, counts)

    async def snapshot(
        self,
        user_id: int,
        *,
        statuses: Sequence[str] = ACTIVE_STATUSES,
        urgency: Urgency | None = None,
        qq: QqFilter = ALL_QQ,
        is_hiding_snoozed: bool = False,
    ) -> BoardSnapshot:
        """载入该用户的活跃事务与已逾期事务（最近几天自动过期且从未处理过的）。

        事务多于 ``MAX_AGENDA_ITEMS`` 时按时间紧迫度取前面的（时间早的在前，没有时间的最后）。

        Args:
            statuses: 活跃事务里只载入这些状态（收件箱传待确认）；已逾期事务总是载入。
            urgency: 只载入某个紧急度；None 表示不限。
            qq: 只载入来自这些 QQ 的，导航计数同口径。
            is_hiding_snoozed: 不载入延后中的（「今天」「收件箱」）；日历与侧边面板照常显示它们，用缺省值。

        Raises:
            DAOError: 查询失败。
        """
        now = now_millis()
        async with self._session_factory() as session:
            labels = await group_dao.get_group_labels(session, user_id)
            return await self._load_snapshot(
                session, user_id, now, labels, statuses, urgency, qq, is_hiding_snoozed=is_hiding_snoozed
            )

    def agenda(
        self,
        snapshot: BoardSnapshot,
        scope: ListScope,
        urgency: Urgency | None = None,
        sort: InboxSortField = InboxSortField.URGENCY,
    ) -> ListPage:
        """「今天」「收件箱」列表页：默认按时间分组；``sort`` 选了别的字段时不分组，平铺排序。

        Args:
            scope: ``TODAY``（全部活跃事务）或 ``INBOX``（只看待确认）；两者都带上已逾期，不含延后中的。
            urgency: 只看某个紧急度；None 表示不限。快照已按同样条件载入时，总数取快照里的真实总数。
            sort: 排序方式；快照被截断时排的是载入的那些（按时间紧迫度取的前若干条）。
        """
        views = [view for view in snapshot.views if not view.is_snoozed]
        if scope == ListScope.INBOX:
            views = [view for view in views if view.is_overdue or view.item.status == ItemStatus.PENDING]
        if urgency is not None:
            views = [view for view in views if view.item.urgency == urgency]
        # 快照按别的条件载入、这里又筛掉了一部分时，只能报出筛出来的条数
        total = snapshot.total if len(views) == len(snapshot.views) else len(views)
        sort_key = INBOX_SORT_KEYS.get(sort)
        if sort_key is None:
            return ListPage(scope, group_into_sections(views), total, 1, 1, is_truncated=snapshot.is_truncated)
        sections = [AgendaSection(None, sorted(views, key=sort_key))]
        return ListPage(scope, sections, total, 1, 1, is_truncated=snapshot.is_truncated)

    def rail(self, snapshot: BoardSnapshot, month: date | None = None) -> RailView:
        """侧边面板：只看还在活跃的事务，已逾期的不进倒计时和月历。

        Args:
            month: 月历显示的月份（已校验在日历允许的年份范围内）；None 表示本月。月历上的圆点只来自快照里的活跃事务。
        """
        active = [view for view in snapshot.views if not view.is_overdue]
        return build_rail(active, snapshot.now, self._tz, UPCOMING_TIMELINE_DAYS, month)

    async def _load_paged(
        self,
        session: AsyncSession,
        user_id: int,
        now: int,
        labels: dict[int, str],
        scope: ListScope,
        query: ItemQuery,
    ) -> ListPage:
        items, total = await item_dao.list_page(session, user_id, scoped_query(scope, query, now))
        handled = await feedback_dao.list_item_ids_with_feedback(session, user_id, [item.id for item in items])
        origins = await load_item_origins(session, user_id, items, query.qq)
        views = [
            build_view(item, now, self._tz, labels, has_feedback=item.id in handled, origins=origins) for item in items
        ]
        return _flat_page(scope, views, total, query.page, query.page_size)

    async def paged(self, user_id: int, scope: ListScope, query: ItemQuery) -> ListPage:
        """该用户不分组、分页的列表页：全部事务、已归档、已加星标、已延后，各页固有的条件见 ``scoped_query``。

        Raises:
            DAOError: 查询失败。
        """
        now = now_millis()
        async with self._session_factory() as session:
            labels = await group_dao.get_group_labels(session, user_id)
            return await self._load_paged(session, user_id, now, labels, scope, query)

    async def search(self, user_id: int, keyword: str, page: int, page_size: int, qq: QqFilter = ALL_QQ) -> ListPage:
        """按标题或摘要搜索该用户的事务；关键词为空时返回空结果。"""
        keyword = keyword.strip()
        if not keyword:
            return _flat_page(ListScope.ITEMS, [], 0, 1, page_size)
        now = now_millis()
        async with self._session_factory() as session:
            items, total = await item_dao.search_page(session, user_id, keyword, page, page_size, qq=qq)
            labels = await group_dao.get_group_labels(session, user_id)
            handled = await feedback_dao.list_item_ids_with_feedback(session, user_id, [item.id for item in items])
            origins = await load_item_origins(session, user_id, items, qq)
        views = [
            build_view(item, now, self._tz, labels, has_feedback=item.id in handled, origins=origins) for item in items
        ]
        return _flat_page(ListScope.ITEMS, views, total, page, page_size)

    async def neighbors(
        self, user_id: int, scope: ListScope, query: ItemQuery, item_id: int
    ) -> tuple[int | None, int | None]:
        """某条事务在分页列表页里的上一条与下一条（跨页也算）。

        Returns:
            (上一条 id, 下一条 id)；到头了、或这条已不在列表里时为 None。

        Raises:
            DAOError: 查询失败。
        """
        async with self._session_factory() as session:
            return await item_dao.get_filtered_neighbors(
                session, user_id, scoped_query(scope, query, now_millis()), item_id
            )

    async def search_neighbors(
        self, user_id: int, keyword: str, item_id: int, qq: QqFilter = ALL_QQ
    ) -> tuple[int | None, int | None]:
        """某条事务在搜索结果里的上一条与下一条，约定同 ``neighbors``；关键词为空时都是 None。"""
        keyword = keyword.strip()
        if not keyword:
            return None, None
        async with self._session_factory() as session:
            return await item_dao.get_search_neighbors(session, user_id, keyword, item_id, qq=qq)

    async def owned_item_ids(self, user_id: int, item_ids: Sequence[int]) -> set[int]:
        """这些 id 里确实属于该用户的；其余的不存在或是别人的，不区分。

        Raises:
            DAOError: 查询失败。
        """
        async with self._session_factory() as session:
            return await item_dao.list_owned_ids(session, user_id, item_ids)

    async def item_detail(self, user_id: int, item_id: int, qq: QqFilter = ALL_QQ) -> ItemDetail:
        """该用户的事务详情。

        Args:
            qq: 从哪个 QQ 视图点进来的，只决定显示哪个来源群；事务不来自所选 QQ 时照样能看。

        Raises:
            ItemNotFoundError: 事务不存在或不属于该用户（两者不区分）。
        """
        now = now_millis()
        async with self._session_factory() as session:
            item = await item_dao.get_item_with_sources(session, user_id, item_id)
            if item is None:
                raise ItemNotFoundError(f"item not found: {item_id}")
            feedbacks = await feedback_dao.list_for_item(session, user_id, item_id)
            notifications = await notification_dao.list_for_item(session, user_id, item_id)
            groups = await group_dao.list_groups(session, user_id)
            group_names = {group.group_id: group.name for group in groups}
            labels = {group.group_id: label for group in groups if (label := group_display_name(group))}
            origins = await load_item_origins(session, user_id, [item], qq)
            message_ids = [source.raw_message_id for source in item.sources]
            message_qq_seqs = await raw_message_dao.map_sources(session, user_id, message_ids)
        is_overdue = _is_overdue(item, has_feedback=bool(feedbacks), now=now)
        view = build_view(
            item, now, self._tz, labels, is_overdue=is_overdue, has_feedback=bool(feedbacks), origins=origins
        )
        week = detail_week(view, now, self._tz)
        return ItemDetail(item, feedbacks, notifications, group_names, view, week, message_qq_seqs)

    async def list_groups(self, user_id: int) -> list[GroupView]:
        """列出该用户的全部群，带最近几天的消息量与整理出的事务数。"""
        today = to_local(now_millis(), self._tz).date()
        first_day = today - timedelta(days=GROUP_ACTIVITY_DAYS - 1)
        since = from_local(local_midnight(first_day, self._tz), self._tz)
        async with self._session_factory() as session:
            groups = await group_dao.list_groups(session, user_id)
            daily = await raw_message_dao.count_daily_by_group(session, user_id, since)
            item_counts = await item_dao.count_by_group(session, user_id)
            qq_seqs = await user_qq_dao.map_group_seqs(session, user_id)
        counts_by_group = {
            group.group_id: tuple(daily.get(group.group_id, {}).get(day, 0) for day in range(GROUP_ACTIVITY_DAYS))
            for group in groups
        }
        busiest = max((count for counts in counts_by_group.values() for count in counts), default=0)
        return [
            GroupView(
                group=group,
                daily_counts=counts_by_group[group.group_id],
                bar_levels=tuple(_bar_level(count, busiest) for count in counts_by_group[group.group_id]),
                message_total=sum(counts_by_group[group.group_id]),
                item_count=item_counts.get(group.group_id, 0),
                qq_seqs=qq_seqs.get(group.group_id, ()),
            )
            for group in groups
        ]

    async def list_group_page(self, user_id: int, group_filter: GroupFilter) -> GroupListing:
        """群分级页：该用户的全部群（柱高按全部群里最忙的一天归一，筛选不改变柱高）与筛选、排序后的群。"""
        all_rows = await self.list_groups(user_id)
        matched = (row for row in all_rows if group_filter.matches(row.group, row.qq_seqs))
        rows = sorted(matched, key=GROUP_SORT_KEYS[group_filter.sort])
        return GroupListing(all_rows=all_rows, rows=rows)

    async def bulk_update_group_tiers(self, user_id: int, group_ids: Sequence[int], tier: GroupTier) -> BulkTierResult:
        """把该用户勾选的一批群设为同一分级，一个事务内完成。只要有一个群号不属于该用户，整批都不执行。

        Raises:
            TooManyGroupsError: 去重后群数超过 ``MAX_BULK_GROUPS``。
            GroupNotFoundError: 有群不存在或不属于该用户（两者不区分）。
            GroupLimitReachedError: 会超过关注的群数上限，整批都不执行。
        """
        unique_ids = set(group_ids)
        if len(unique_ids) > MAX_BULK_GROUPS:
            raise TooManyGroupsError(f"too many groups: {len(unique_ids)}")
        async with self._session_factory() as session:
            groups = [group for group in await group_dao.list_groups(session, user_id) if group.group_id in unique_ids]
            if len(groups) != len(unique_ids):
                raise GroupNotFoundError(f"groups not found: {len(unique_ids) - len(groups)}")
            updated = await _set_tiers(session, user_id, groups, tier)
            await session.commit()
        return BulkTierResult(updated=updated)

    async def bulk_update_filtered_tiers(
        self, user_id: int, group_filter: GroupFilter, tier: GroupTier
    ) -> BulkTierResult:
        """把该用户符合筛选条件的全部群设为同一分级。

        集合在同一个事务里按条件重新算出，而不是用页面上看到的那份：页面打开后群列表或分级可能已经变了，
        按旧列表改会误伤。

        Raises:
            TooManyGroupsError: 符合条件的群数超过 ``MAX_BULK_GROUPS``。
            GroupLimitReachedError: 会超过关注的群数上限，整批都不执行。
        """
        async with self._session_factory() as session:
            groups = await group_dao.list_groups(session, user_id)
            qq_seqs = await user_qq_dao.map_group_seqs(session, user_id)
            matched = [group for group in groups if group_filter.matches(group, qq_seqs.get(group.group_id, ()))]
            if len(matched) > MAX_BULK_GROUPS:
                raise TooManyGroupsError(f"too many groups: {len(matched)}")
            updated = await _set_tiers(session, user_id, matched, tier)
            await session.commit()
        return BulkTierResult(updated=updated)

    async def update_group_tier(self, user_id: int, group_id: int, tier: GroupTier) -> None:
        """修改该用户某个群的分级。

        Raises:
            InvalidInputError: 群不存在或不属于该用户（两者不区分）。
            GroupLimitReachedError: 把「忽略」的群改为关注，会超过关注的群数上限。
        """
        async with self._session_factory() as session:
            group = await group_dao.get_group(session, user_id, group_id)
            is_newly_followed = group is not None and group.tier == GroupTier.IGNORE and tier != GroupTier.IGNORE
            is_updated = await group_dao.update_tier(session, user_id, group_id, tier, now_millis())
            if not is_updated:
                raise InvalidInputError(f"group not found: {group_id}")
            if is_newly_followed:
                await ensure_group_limit(session, user_id)
            await session.commit()


async def _set_tiers(session: AsyncSession, user_id: int, groups: Sequence[GroupInfo], tier: GroupTier) -> int:
    """把该用户的这些群设为同一分级，返回改了几个；不提交。

    配额规则与单个修改一致：其中有「忽略」的群要改为关注时才检查，所以已经超过上限的用户仍可在两种关注之间切换。

    Raises:
        GroupLimitReachedError: 会超过关注的群数上限；由调用方回滚整批。
    """
    is_newly_followed = tier != GroupTier.IGNORE and any(group.tier == GroupTier.IGNORE for group in groups)
    group_ids = [group.group_id for group in groups]
    updated = await group_dao.update_tiers(session, user_id, group_ids, tier, now_millis())
    if is_newly_followed:
        await ensure_group_limit(session, user_id)
    return updated
