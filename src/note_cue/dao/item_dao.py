"""notice_item / item_source 表数据访问（按用户隔离）。

``item_source`` 不带 ``user_id``：写入时校验事务与来源消息都属于同一个用户，读取时经 ``notice_item.user_id`` 过滤。
"""

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import (
    BigInteger,
    ColumnElement,
    Select,
    UnaryExpression,
    and_,
    case,
    exists,
    func,
    literal,
    or_,
    select,
    update,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute, selectinload

from note_cue.consts.item_consts import ACTIVE_STATUSES, ItemOrigin, ItemStatus
from note_cue.consts.message_consts import PrefilterResult
from note_cue.consts.web_consts import ItemSortField
from note_cue.dao.dialect import begin_write, least
from note_cue.dao.errors import wrap_dao_errors
from note_cue.model.orm import Feedback, ItemSource, NoticeItem, RawMessage, RawMessageQq, UserQq

SORT_COLUMNS = {
    ItemSortField.CREATED: (NoticeItem.gmt_create.desc(),),
    # 两种库对 NULL 的默认次序不同：按时间排序时先按「是否没有时间」排，无时间的放最后
    ItemSortField.START: (NoticeItem.start_at.is_(None), NoticeItem.start_at.asc()),
    ItemSortField.DEADLINE: (NoticeItem.deadline_at.is_(None), NoticeItem.deadline_at.asc()),
}
"""各排序方式的 ORDER BY 表达式；同序时再按 id 新的在前。"""


type Neighbors = tuple[int | None, int | None]
"""列表里某条事务的 (上一条 id, 下一条 id)，到头的那一侧为 None。

它不在列表里时各查询返回 None 而不是一对 None，好与「列表里只有它一条」区分。"""


@dataclass(frozen=True, slots=True)
class QqFilter:
    """按来源 QQ 筛选事务。

    里面是 ``user_qq`` 的内部 id，必须已确认属于当前用户：地址参数一律经 ``UserQqService.resolve_filter`` 得到它。
    """

    user_qq_ids: tuple[int, ...] = ()
    """只看来自其中任意一个 QQ 的事务；空元组表示不限。"""

    @property
    def is_active(self) -> bool:
        """是否真的在筛选。"""
        return bool(self.user_qq_ids)


ALL_QQ = QqFilter()
"""不按 QQ 筛选（「全部 QQ」）。"""


@dataclass(frozen=True, slots=True)
class ItemQuery:
    """事务列表查询条件（Query 对象）。分页参数由 Web 层校验上限。"""

    statuses: tuple[ItemStatus, ...]
    """只看这些状态；空元组表示不限。"""
    sort: ItemSortField
    page: int
    page_size: int
    qq: QqFilter = ALL_QQ
    is_starred_only: bool = False
    """只看已加星标的。"""
    snoozed_at: int | None = None
    """只看在这一时刻延后中的，并改按到点时间升序排（忽略 ``sort``）；None 表示不限。"""


# ---------------------------------------------------------------- 未读、延后的判定
# 都在查询时按「现在」算，没有定时任务。每条规则有 SQL 与 Python 两种写法，改一处必须同时改另一处。


def unread_condition(now: int) -> ColumnElement[bool]:
    """未读：没读过，或最近一次读是在延后到点之前。"""
    is_back_unread = and_(NoticeItem.snoozed_until <= now, NoticeItem.read_at < NoticeItem.snoozed_until)
    return or_(NoticeItem.read_at.is_(None), is_back_unread)


def is_unread(item: NoticeItem, now: int) -> bool:
    """与 ``unread_condition`` 同一规则。"""
    if item.read_at is None:
        return True
    return item.snoozed_until is not None and item.read_at < item.snoozed_until <= now


def snoozed_condition(now: int) -> ColumnElement[bool]:
    """延后中：状态活跃，且还没到延后的时间。"""
    return and_(NoticeItem.status.in_(ACTIVE_STATUSES), NoticeItem.snoozed_until > now)


def is_snoozed(item: NoticeItem, now: int) -> bool:
    """与 ``snoozed_condition`` 同一规则。"""
    return item.status in ACTIVE_STATUSES and item.snoozed_until is not None and item.snoozed_until > now


def _not_snoozed(now: int) -> ColumnElement[bool]:
    """活跃事务里没有延后、或已经到点的。不用 ``NOT``：``snoozed_until`` 为空时比较结果是 NULL，取反仍不成立。"""
    return or_(NoticeItem.snoozed_until.is_(None), NoticeItem.snoozed_until <= now)


def is_resurfaced(item: NoticeItem, now: int) -> bool:
    """延后到点：状态活跃，延后的时间已经过了。"""
    return item.status in ACTIVE_STATUSES and item.snoozed_until is not None and item.snoozed_until <= now


def _is_from_message() -> ColumnElement[bool]:
    """从群消息整理出来的，不含手动新建与学习平台的。"""
    return NoticeItem.origin == ItemOrigin.GROUP


def _owned(user_id: int) -> ColumnElement[bool]:
    return NoticeItem.user_id == user_id


def _owned_from(user_id: int, qq: QqFilter) -> ColumnElement[bool]:
    """该用户的、来自所选 QQ 的事务。用 ``EXISTS`` 而不是 ``JOIN``：有多个来源的事务不会重复出现。"""
    if not qq.is_active:
        return _owned(user_id)
    has_source = (
        select(ItemSource.item_id)
        .join(RawMessageQq, RawMessageQq.raw_message_id == ItemSource.raw_message_id)
        .where(ItemSource.item_id == NoticeItem.id, RawMessageQq.user_qq_id.in_(qq.user_qq_ids))
        .correlate(NoticeItem)
        .exists()
    )
    return and_(_owned(user_id), has_source)


@wrap_dao_errors
async def insert_item(session: AsyncSession, item: NoticeItem) -> NoticeItem:
    """新增事务并刷新出 id（调用方负责提交）。调用方构造对象时必须填 ``user_id``。"""
    session.add(item)
    await session.flush()
    return item


@wrap_dao_errors
async def add_sources(
    session: AsyncSession, user_id: int, item_id: int, raw_message_ids: Sequence[int], now: int
) -> int:
    """关联来源消息；已关联的跳过。事务不属于该用户时什么也不做，别人的消息 id 一律忽略。

    Returns:
        新关联的条数。
    """
    if await session.scalar(select(NoticeItem.id).where(_owned(user_id), NoticeItem.id == item_id)) is None:
        return 0
    wanted = list(dict.fromkeys(raw_message_ids))
    if not wanted:
        return 0
    owned_messages = set(
        await session.scalars(select(RawMessage.id).where(RawMessage.user_id == user_id, RawMessage.id.in_(wanted)))
    )
    existing = set(await session.scalars(select(ItemSource.raw_message_id).where(ItemSource.item_id == item_id)))
    added = 0
    for raw_message_id in wanted:
        if raw_message_id in owned_messages and raw_message_id not in existing:
            session.add(ItemSource(item_id=item_id, raw_message_id=raw_message_id, gmt_create=now))
            added += 1
    return added


@wrap_dao_errors
async def get_item(session: AsyncSession, user_id: int, item_id: int) -> NoticeItem | None:
    """按 id 查询该用户的事务；不存在或不是该用户的都返回 None。"""
    return await session.scalar(select(NoticeItem).where(_owned(user_id), NoticeItem.id == item_id))


@wrap_dao_errors
async def lock_item(session: AsyncSession, user_id: int, item_id: int) -> bool:
    """在当前事务里锁住该用户的一条事务（``SELECT ... FOR UPDATE``），直到提交或回滚。

    「先判断状态有没有变、再写」的操作（反馈）先调它：PostgreSQL 默认读已提交，带子查询的条件 UPDATE
    在等行锁之后只重新检查目标行本身，子查询仍按语句开始时的快照，看不到对方刚提交的反馈，并发的相同反馈
    会各写一条；先拿到行锁再执行 UPDATE，语句的快照就包含了对方已提交的内容。SQLite 没有行锁，SQLAlchemy 不渲染
    ``FOR UPDATE``，改为先取整个库的写锁（见 ``begin_write``）。

    Returns:
        是否锁到了；False 表示事务不存在或不是该用户的。
    """
    await begin_write(session)
    statement = select(NoticeItem.id).where(_owned(user_id), NoticeItem.id == item_id).with_for_update()
    return await session.scalar(statement) is not None


@wrap_dao_errors
async def refresh_locked(session: AsyncSession, user_id: int, item: NoticeItem) -> None:
    """锁住该用户的这条事务，并用库里最新的内容覆盖会话里的对象，直到提交或回滚。

    合并、改期要拿原来的时间与地点算出新值再写回：对象读出来之后用户可能刚提交了纠正，不重读就会把它盖掉。
    须在修改对象之前调用。SQLite 上调用方须在 ``write_session`` 里，已经取得写锁，这里只是重读一次。
    """
    statement = (
        select(NoticeItem)
        .where(_owned(user_id), NoticeItem.id == item.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    await session.scalar(statement)


@wrap_dao_errors
async def get_item_with_sources(session: AsyncSession, user_id: int, item_id: int) -> NoticeItem | None:
    """按 id 查询该用户的事务，并加载来源消息。"""
    statement = (
        select(NoticeItem)
        .where(_owned(user_id), NoticeItem.id == item_id)
        .options(selectinload(NoticeItem.sources).selectinload(ItemSource.raw_message))
    )
    return await session.scalar(statement)


@wrap_dao_errors
async def get_latest_item_id(session: AsyncSession, user_id: int, *, qq: QqFilter = ALL_QQ) -> int | None:
    """该用户最新创建的事务 id，没有事务时为 None。"""
    return await session.scalar(
        select(NoticeItem.id).where(_owned_from(user_id, qq)).order_by(NoticeItem.id.desc()).limit(1)
    )


@wrap_dao_errors
async def list_by_fingerprint(
    session: AsyncSession, user_id: int, fingerprint: str, created_after: int
) -> list[NoticeItem]:
    """按文本指纹列出该用户近期的事务，按创建先后排序。

    包括已忽略的（抑制重复推送），不包括已过期的：每周重复的同一句通知应当是新事务。
    也不包括手动新建的与学习平台的：群消息不并进它们。
    """
    statement = (
        select(NoticeItem)
        .where(
            _owned(user_id),
            _is_from_message(),
            NoticeItem.fingerprint == fingerprint,
            NoticeItem.status != ItemStatus.EXPIRED,
            NoticeItem.gmt_create >= created_after,
        )
        .order_by(NoticeItem.id)
    )
    return list(await session.scalars(statement))


@wrap_dao_errors
async def get_first_source_sent_at(session: AsyncSession, user_id: int, item_id: int) -> int | None:
    """该用户某事务最早一条来源消息的发出时间；没有来源时为 None。"""
    statement = (
        select(func.min(RawMessage.sent_at))
        .join(ItemSource, ItemSource.raw_message_id == RawMessage.id)
        .where(ItemSource.item_id == item_id, RawMessage.user_id == user_id)
    )
    return await session.scalar(statement)


def _active_items_from_group_messages(user_id: int, group_id: int) -> Select[tuple[NoticeItem]]:
    return (
        select(NoticeItem)
        .join(ItemSource, ItemSource.item_id == NoticeItem.id)
        .join(RawMessage, RawMessage.id == ItemSource.raw_message_id)
        .where(
            _owned(user_id),
            RawMessage.user_id == user_id,
            NoticeItem.status.in_(ACTIVE_STATUSES),
            RawMessage.group_id == group_id,
        )
        .order_by(NoticeItem.id.desc())
        .limit(1)
    )


@wrap_dao_errors
async def find_active_by_source_message(
    session: AsyncSession, user_id: int, group_id: int, message_id: str
) -> NoticeItem | None:
    """来源里包含该用户某条群消息的最新活跃事务。"""
    statement = _active_items_from_group_messages(user_id, group_id).where(RawMessage.message_id == message_id)
    return await session.scalar(statement)


@wrap_dao_errors
async def find_active_by_notice_sender(
    session: AsyncSession, user_id: int, group_id: int, sender_id: int, created_after: int
) -> NoticeItem | None:
    """某人在某群发的通知（直通消息）所生成的、该用户的最新活跃事务。"""
    statement = _active_items_from_group_messages(user_id, group_id).where(
        RawMessage.sender_id == sender_id,
        RawMessage.is_announcement.is_(False),
        RawMessage.prefilter_result == PrefilterResult.DIRECT,
        NoticeItem.gmt_create >= created_after,
    )
    return await session.scalar(statement)


@wrap_dao_errors
async def list_merge_candidates(session: AsyncSession, user_id: int, created_after: int) -> list[NoticeItem]:
    """列出该用户可能与新候选合并的活跃事务，不包括手动新建的与学习平台的。"""
    statement = (
        select(NoticeItem)
        .where(
            _owned(user_id),
            _is_from_message(),
            NoticeItem.status.in_(ACTIVE_STATUSES),
            NoticeItem.gmt_create >= created_after,
        )
        .order_by(NoticeItem.id)
    )
    return list(await session.scalars(statement))


async def _count_rows(session: AsyncSession, base: Select[Any]) -> int:
    """``base`` 不分页时一共多少行。"""
    return int(await session.scalar(select(func.count()).select_from(base.subquery())) or 0)


def _filtered(user_id: int, query: ItemQuery) -> Select[tuple[NoticeItem]]:
    statement = select(NoticeItem).where(_owned_from(user_id, query.qq))
    if query.statuses:
        statement = statement.where(NoticeItem.status.in_(query.statuses))
    if query.is_starred_only:
        statement = statement.where(NoticeItem.is_starred.is_(True))
    if query.snoozed_at is not None:
        statement = statement.where(snoozed_condition(query.snoozed_at))
    return statement


def _filtered_order(query: ItemQuery) -> tuple[ColumnElement[Any] | UnaryExpression[Any], ...]:
    columns = SORT_COLUMNS[query.sort] if query.snoozed_at is None else (NoticeItem.snoozed_until.asc(),)
    return (*columns, NoticeItem.id.desc())


@wrap_dao_errors
async def list_page(session: AsyncSession, user_id: int, query: ItemQuery) -> tuple[list[NoticeItem], int]:
    """分页查询该用户的事务。

    Returns:
        (当前页事务, 符合条件的总数)。
    """
    base = _filtered(user_id, query)
    total = await _count_rows(session, base)
    statement = base.order_by(*_filtered_order(query)).offset((query.page - 1) * query.page_size).limit(query.page_size)
    return list(await session.scalars(statement)), total


def _neighbor_statement(
    base: Select[tuple[NoticeItem]], order: Sequence[ColumnElement[Any] | UnaryExpression[Any]], item_id: int
) -> Select[tuple[int | None, int | None]]:
    ranked = base.with_only_columns(
        NoticeItem.id,
        func.lag(NoticeItem.id).over(order_by=order).label("previous_id"),
        func.lead(NoticeItem.id).over(order_by=order).label("next_id"),
    ).subquery()
    return select(ranked.c.previous_id, ranked.c.next_id).where(ranked.c.id == item_id)


async def _neighbors(session: AsyncSession, statement: Select[tuple[int | None, int | None]]) -> Neighbors | None:
    row = (await session.execute(statement)).one_or_none()
    return (row.previous_id, row.next_id) if row is not None else None


@wrap_dao_errors
async def get_filtered_neighbors(
    session: AsyncSession, user_id: int, query: ItemQuery, item_id: int
) -> Neighbors | None:
    """某条事务在 ``list_page`` 同条件、同顺序的列表里的上一条与下一条（不受分页影响）。

    Returns:
        (上一条 id, 下一条 id)，到头的那一侧为 None；这条不在列表里时整个返回 None。
    """
    return await _neighbors(session, _neighbor_statement(_filtered(user_id, query), _filtered_order(query), item_id))


@wrap_dao_errors
async def count_by_status(session: AsyncSession, user_id: int, *, qq: QqFilter = ALL_QQ) -> dict[str, int]:
    """该用户各状态事务数量。"""
    statement = select(NoticeItem.status, func.count()).where(_owned_from(user_id, qq)).group_by(NoticeItem.status)
    rows = await session.execute(statement)
    return {status: count for status, count in rows}


def _all_times_before(cutoff: int) -> ColumnElement[bool]:
    """活跃、带时间、且已有的开始与截止时间都早于 cutoff。"""
    has_time = or_(NoticeItem.start_at.is_not(None), NoticeItem.deadline_at.is_not(None))
    return and_(
        NoticeItem.status.in_(ACTIVE_STATUSES),
        has_time,
        or_(NoticeItem.start_at.is_(None), NoticeItem.start_at < cutoff),
        or_(NoticeItem.deadline_at.is_(None), NoticeItem.deadline_at < cutoff),
    )


@wrap_dao_errors
async def expire_due(session: AsyncSession, user_id: int, now: int) -> int:
    """把该用户时间已全部过去的活跃事务标记为已过期（调用方负责提交）。

    用一条带条件的 UPDATE 完成判断与写入：写入时才看状态，不会把刚被人工忽略或确认的事务覆盖回去。

    Returns:
        标记为已过期的事务数。
    """
    statement = (
        update(NoticeItem)
        .where(_owned(user_id), _all_times_before(now))
        .values(status=ItemStatus.EXPIRED, gmt_modified=now)
        .execution_options(synchronize_session=False)
    )
    result = await session.execute(statement)
    return result.rowcount


def _has_feedback() -> ColumnElement[bool]:
    return exists().where(Feedback.item_id == NoticeItem.id, Feedback.user_id == NoticeItem.user_id)


def _is_judged(is_relevant: bool) -> ColumnElement[bool]:
    """已经是这个判断的结果：再判断一次不会有任何变化（``mark_relevance`` 不更新它）。"""
    target_statuses = (ItemStatus.CONFIRMED, ItemStatus.EXPIRED) if is_relevant else (ItemStatus.IGNORED,)
    return and_(
        NoticeItem.status.in_(target_statuses),
        NoticeItem.is_relevant.is_(is_relevant),
        NoticeItem.snoozed_until.is_(None),
        _has_feedback(),
    )


@wrap_dao_errors
async def mark_relevance(session: AsyncSession, user_id: int, item_id: int, *, is_relevant: bool, now: int) -> bool:
    """按人工判断更新该用户事务的状态（调用方负责提交）。

    相关：已过期的保持已过期（只记相关性），其余变为已确认（对已忽略、已完成的就是「恢复」）；无关：变为已忽略。
    状态与相关性已经是目标值、且已经有过反馈时不更新。判断与写入在同一条 UPDATE 里完成，
    并发提交时以最后写入的为准。

    延后随之清空；还带着延后的事务不算「没有变化」，再确认一次也会取消延后。

    Returns:
        是否更新了；False 表示事务不存在、不是该用户的，或状态没有变化。
    """
    if is_relevant:
        new_status = case(
            (NoticeItem.status == ItemStatus.EXPIRED, literal(ItemStatus.EXPIRED.value)),
            else_=literal(ItemStatus.CONFIRMED.value),
        )
    else:
        new_status = literal(ItemStatus.IGNORED.value)
    statement = (
        update(NoticeItem)
        .where(_owned(user_id), NoticeItem.id == item_id, ~_is_judged(is_relevant))
        .values(status=new_status, is_relevant=is_relevant, snoozed_until=None, gmt_modified=now)
        .execution_options(synchronize_session=False)
    )
    result = await session.execute(statement)
    return result.rowcount > 0


@wrap_dao_errors
async def apply_correction(
    session: AsyncSession,
    user_id: int,
    item_id: int,
    *,
    title: str,
    start_at: int | None,
    deadline_at: int | None,
    location: str | None,
    action_required: str | None,
    now: int,
) -> bool:
    """写入人工纠正后的字段，标记为已确认、相关，并清空延后（调用方负责提交）。

    已完成的保持已完成：改个标题不代表还要再做一遍，变回已确认会重新提醒。

    一条 UPDATE 写全部字段，并发纠正时以最后写入的为准。

    Returns:
        是否更新了；False 表示事务不存在或不是该用户的。
    """
    statement = (
        update(NoticeItem)
        .where(_owned(user_id), NoticeItem.id == item_id)
        .values(
            status=case(
                (NoticeItem.status == ItemStatus.DONE, literal(ItemStatus.DONE.value)),
                else_=literal(ItemStatus.CONFIRMED.value),
            ),
            is_relevant=True,
            title=title,
            start_at=start_at,
            deadline_at=deadline_at,
            location=location,
            action_required=action_required,
            snoozed_until=None,
            gmt_modified=now,
        )
        .execution_options(synchronize_session=False)
    )
    result = await session.execute(statement)
    return result.rowcount > 0


@wrap_dao_errors
async def list_due_soon(session: AsyncSession, user_id: int, now: int, until: int) -> list[NoticeItem]:
    """列出该用户开始或截止时间落在 [now, until) 内的活跃相关事务。"""
    in_window_start = NoticeItem.start_at.between(now, until - 1)
    in_window_deadline = NoticeItem.deadline_at.between(now, until - 1)
    statement = (
        select(NoticeItem)
        .where(
            _owned(user_id),
            NoticeItem.status.in_(ACTIVE_STATUSES),
            NoticeItem.is_relevant.is_(True),
            or_(in_window_start, in_window_deadline),
        )
        .order_by(NoticeItem.id)
    )
    return list(await session.scalars(statement))


def _created_between_where(user_id: int, start: int, end: int, urgencies: Sequence[str]) -> list[ColumnElement[bool]]:
    return [
        _owned(user_id),
        NoticeItem.status.in_(ACTIVE_STATUSES),
        NoticeItem.urgency.in_(urgencies),
        NoticeItem.gmt_create.between(start, end - 1),
    ]


@wrap_dao_errors
async def list_latest_created_between(
    session: AsyncSession, user_id: int, start: int, end: int, urgencies: Sequence[str], limit: int
) -> list[NoticeItem]:
    """该用户某时间段内创建、指定紧急度的活跃事务中最新的 ``limit`` 条，按创建时间升序返回（每日摘要用）。"""
    statement = (
        select(NoticeItem)
        .where(*_created_between_where(user_id, start, end, urgencies))
        .order_by(NoticeItem.gmt_create.desc(), NoticeItem.id.desc())
        .limit(limit)
    )
    return list(reversed(list(await session.scalars(statement))))


@wrap_dao_errors
async def count_created_between(
    session: AsyncSession, user_id: int, start: int, end: int, urgencies: Sequence[str]
) -> int:
    """该用户某时间段内创建、指定紧急度的活跃事务总数（每日摘要用）。"""
    statement = (
        select(func.count()).select_from(NoticeItem).where(*_created_between_where(user_id, start, end, urgencies))
    )
    return int(await session.scalar(statement) or 0)


@wrap_dao_errors
async def list_calendar_items(session: AsyncSession, user_id: int, min_confidence: float) -> list[NoticeItem]:
    """列出该用户可进日历的事务，条件见 ``calendar_export_condition``。"""
    statement = (
        select(NoticeItem).where(_owned(user_id), calendar_export_condition(min_confidence)).order_by(NoticeItem.id)
    )
    return list(await session.scalars(statement))


def calendar_export_condition(min_confidence: float) -> ColumnElement[bool]:
    """可进 ICS 日历的条件：已确认，或待确认且相关、置信度达标；必须带时间。不含用户条件，调用方另加。

    ICS 导出与详情页「日历」卡片共用这一个条件，两边的口径不会分叉。
    """
    has_time = or_(NoticeItem.start_at.is_not(None), NoticeItem.deadline_at.is_not(None))
    trusted_pending = (
        (NoticeItem.status == ItemStatus.PENDING)
        & NoticeItem.is_relevant.is_(True)
        & (NoticeItem.confidence >= min_confidence)
    )
    return and_(has_time, or_(NoticeItem.status == ItemStatus.CONFIRMED, trusted_pending))


@wrap_dao_errors
async def is_calendar_item(session: AsyncSession, user_id: int, item_id: int, min_confidence: float) -> bool:
    """该用户某条事务是否会出现在 ICS 日历里（与 ``list_calendar_items`` 同一条件）。"""
    statement = select(NoticeItem.id).where(
        _owned(user_id), NoticeItem.id == item_id, calendar_export_condition(min_confidence)
    )
    return await session.scalar(statement) is not None


def _active_where(
    user_id: int,
    statuses: Sequence[str],
    urgency: str | None,
    qq: QqFilter,
    visible_at: int | None,
    unjudged_as: bool | None = None,
) -> list[ColumnElement[bool]]:
    conditions = [_owned_from(user_id, qq), NoticeItem.status.in_(statuses)]
    if urgency is not None:
        conditions.append(NoticeItem.urgency == urgency)
    if visible_at is not None:
        conditions.append(_not_snoozed(visible_at))
    if unjudged_as is not None:
        conditions.append(~_is_judged(unjudged_as))
    return conditions


def _active_order(
    session: AsyncSession, visible_at: int | None
) -> tuple[ColumnElement[Any] | UnaryExpression[Any], ...]:
    """按时间紧迫度排。排除了延后中的之后，还带着延后时间的就是已到点的，排在最前。"""
    earliest = _earliest_time(session)
    resurfaced_first = (NoticeItem.snoozed_until.is_(None),) if visible_at is not None else ()
    return (*resurfaced_first, earliest.is_(None), earliest, NoticeItem.id.desc())


def _earliest_time(session: AsyncSession) -> ColumnElement[int]:
    """开始与截止里较早的那个（只有一个时取那一个，都没有为 NULL）。两种库遇 NULL 行为不同，先各自补齐。"""
    return least(
        session,
        func.coalesce(NoticeItem.start_at, NoticeItem.deadline_at),
        func.coalesce(NoticeItem.deadline_at, NoticeItem.start_at),
    )


@wrap_dao_errors
async def list_active(
    session: AsyncSession,
    user_id: int,
    limit: int,
    *,
    statuses: Sequence[str] = ACTIVE_STATUSES,
    urgency: str | None = None,
    qq: QqFilter = ALL_QQ,
    visible_at: int | None = None,
) -> list[NoticeItem]:
    """列出该用户的活跃事务，按时间紧迫度取前 ``limit`` 条：时间早的在前，没有时间的最后，同序时新的在前。

    Args:
        statuses: 只看这些状态，缺省为活跃（待确认、已确认）。
        urgency: 只看某个紧急度；None 表示不限。
        qq: 只看来自这些 QQ 的。
        visible_at: 「现在」；给出时排除这一刻延后中的，延后到点的排在最前。None 表示不管延后。
    """
    statement = (
        select(NoticeItem)
        .where(*_active_where(user_id, statuses, urgency, qq, visible_at))
        .order_by(*_active_order(session, visible_at))
        .limit(limit)
    )
    return list(await session.scalars(statement))


@wrap_dao_errors
async def count_active(
    session: AsyncSession,
    user_id: int,
    *,
    statuses: Sequence[str] = ACTIVE_STATUSES,
    urgency: str | None = None,
    qq: QqFilter = ALL_QQ,
    visible_at: int | None = None,
    unjudged_as: bool | None = None,
) -> int:
    """该用户的活跃事务总数，条件同 ``list_active``（不受条数上限影响）。

    Args:
        unjudged_as: 给出时只数按这个相关性判断后还会变化的，口径同 ``mark_relevance``。
    """
    conditions = _active_where(user_id, statuses, urgency, qq, visible_at, unjudged_as)
    return int(await session.scalar(select(func.count()).select_from(NoticeItem).where(*conditions)) or 0)


def _count_if(condition: ColumnElement[bool]) -> ColumnElement[int]:
    """条件计数：满足 ``condition`` 的行数。用 ``count`` 而不是 ``sum``，一行都没有时是 0 而不是 NULL。"""
    return func.count(case((condition, 1)))


@wrap_dao_errors
async def count_due_and_unread(
    session: AsyncSession,
    user_id: int,
    now: int,
    until: int,
    *,
    unread_statuses: Sequence[str],
    qq: QqFilter = ALL_QQ,
) -> tuple[int, int]:
    """该用户没有延后的活跃事务里的两个数，一条查询数完（侧边栏导航用）。

    第一个数锚点不晚于 ``until`` 的：还有时间落在 [now, until) 内，或时间已全部过去。按事务自己的时间算，与看板
    「今天」页的「已逾期」「今天」同口径（``until`` 取明天零点）；延后到点的虽然另成一组，时间在此之前的照样算。

    Args:
        unread_statuses: 第二个数只算这些状态的，须都是活跃状态。

    Returns:
        (锚点不晚于 ``until`` 的事务数, 状态在 ``unread_statuses`` 内且这一刻未读的事务数)。
    """
    is_upcoming_soon = or_(
        NoticeItem.start_at.between(now, until - 1),
        NoticeItem.deadline_at.between(now, until - 1),
    )
    is_unread_listed = and_(NoticeItem.status.in_(unread_statuses), unread_condition(now))
    statement = select(
        _count_if(or_(is_upcoming_soon, _all_times_before(now))),
        _count_if(is_unread_listed),
    ).where(*_active_where(user_id, ACTIVE_STATUSES, None, qq, now))
    due, unread = (await session.execute(statement)).one()
    return due, unread


def _expired_unhandled_where(
    user_id: int, time_after: int, urgency: str | None, qq: QqFilter
) -> list[ColumnElement[bool]]:
    conditions = [
        _owned_from(user_id, qq),
        NoticeItem.origin != ItemOrigin.MANUAL,
        NoticeItem.status == ItemStatus.EXPIRED,
        or_(NoticeItem.start_at >= time_after, NoticeItem.deadline_at >= time_after),
        ~_has_feedback(),
    ]
    if urgency is not None:
        conditions.append(NoticeItem.urgency == urgency)
    return conditions


def _expired_unhandled_statement[T](
    selected: type[T] | InstrumentedAttribute[T],
    user_id: int,
    time_after: int,
    limit: int | None,
    urgency: str | None,
    qq: QqFilter,
) -> Select[tuple[T]]:
    """取整条事务与只取 id 的两种读法共用，条件与顺序不会分叉；``limit`` 为 None 不限条数。"""
    return (
        select(selected)
        .where(*_expired_unhandled_where(user_id, time_after, urgency, qq))
        .order_by(NoticeItem.id.desc())
        .limit(limit)
    )


@wrap_dao_errors
async def list_recent_expired_unhandled(
    session: AsyncSession,
    user_id: int,
    time_after: int,
    limit: int,
    *,
    urgency: str | None = None,
    qq: QqFilter = ALL_QQ,
) -> list[NoticeItem]:
    """列出该用户自动过期、且从未收到过人工反馈的事务：开始或截止时间不早于 ``time_after``。

    这些是「时间到了但你一直没处理」的事务，看板把它们显示为已逾期；学习平台上过了截止还没交的作业也算。
    手动新建的事务本来就是确认过的，不在内。

    Args:
        urgency: 只看某个紧急度；None 表示不限。
        qq: 只看来自这些 QQ 的。
    """
    return list(
        await session.scalars(_expired_unhandled_statement(NoticeItem, user_id, time_after, limit, urgency, qq))
    )


@wrap_dao_errors
async def count_recent_expired_unhandled(
    session: AsyncSession,
    user_id: int,
    time_after: int,
    *,
    urgency: str | None = None,
    qq: QqFilter = ALL_QQ,
) -> int:
    """``list_recent_expired_unhandled`` 同口径的总数（不受条数上限影响）。"""
    conditions = _expired_unhandled_where(user_id, time_after, urgency, qq)
    return int(await session.scalar(select(func.count()).select_from(NoticeItem).where(*conditions)) or 0)


@wrap_dao_errors
async def count_recent_expired_unhandled_and_unread(
    session: AsyncSession, user_id: int, time_after: int, now: int, *, qq: QqFilter = ALL_QQ
) -> tuple[int, int]:
    """``list_recent_expired_unhandled`` 同口径、不限紧急度的总数，与其中 ``now`` 这一刻未读的数，一条查询数完。

    Returns:
        (总数, 其中未读的)。
    """
    statement = select(func.count(), _count_if(unread_condition(now))).where(
        *_expired_unhandled_where(user_id, time_after, None, qq)
    )
    total, unread = (await session.execute(statement)).one()
    return total, unread


def _matching(user_id: int, keyword: str, qq: QqFilter) -> Select[tuple[NoticeItem]]:
    lowered = keyword.lower()
    matched = or_(
        func.lower(NoticeItem.title).contains(lowered, autoescape=True),
        func.lower(NoticeItem.summary).contains(lowered, autoescape=True),
    )
    return select(NoticeItem).where(_owned_from(user_id, qq), matched)


@wrap_dao_errors
async def search_page(
    session: AsyncSession, user_id: int, keyword: str, page: int, page_size: int, *, qq: QqFilter = ALL_QQ
) -> tuple[list[NoticeItem], int]:
    """按标题或摘要包含关键词（不区分大小写）分页搜索该用户的事务，新的在前。

    关键词作为绑定参数传入，其中的 ``%`` ``_`` 由 SQLAlchemy 转义，只按字面匹配；两边都转小写后比较，
    不依赖 SQLite ``LIKE`` 默认不区分大小写的行为。

    Returns:
        (当前页事务, 符合条件的总数)。
    """
    base = _matching(user_id, keyword, qq)
    total = await _count_rows(session, base)
    statement = base.order_by(NoticeItem.id.desc()).offset((page - 1) * page_size).limit(page_size)
    return list(await session.scalars(statement)), total


@wrap_dao_errors
async def get_search_neighbors(
    session: AsyncSession, user_id: int, keyword: str, item_id: int, *, qq: QqFilter = ALL_QQ
) -> Neighbors | None:
    """某条事务在 ``search_page`` 结果里的上一条与下一条，约定同 ``get_filtered_neighbors``。"""
    return await _neighbors(
        session, _neighbor_statement(_matching(user_id, keyword, qq), (NoticeItem.id.desc(),), item_id)
    )


@wrap_dao_errors
async def list_timed_between(
    session: AsyncSession,
    user_id: int,
    range_start: int,
    range_end: int,
    statuses: Sequence[str],
    limit: int,
    *,
    qq: QqFilter = ALL_QQ,
) -> list[NoticeItem]:
    """列出该用户开始、截止或改期前的原定时间落在 [range_start, range_end) 内的事务（日历页用）。"""
    last = range_end - 1
    in_range = or_(
        NoticeItem.start_at.between(range_start, last),
        NoticeItem.deadline_at.between(range_start, last),
        NoticeItem.previous_start_at.between(range_start, last),
        NoticeItem.previous_deadline_at.between(range_start, last),
    )
    statement = (
        select(NoticeItem)
        .where(_owned_from(user_id, qq), NoticeItem.status.in_(statuses), in_range)
        .order_by(NoticeItem.id)
        .limit(limit)
    )
    return list(await session.scalars(statement))


@wrap_dao_errors
async def count_by_group(session: AsyncSession, user_id: int, *, qq: QqFilter = ALL_QQ) -> dict[int, int]:
    """该用户每个群整理出的事务数（按事务的首个来源群计，不是群消息来的不属于任何群）。"""
    statement = (
        select(NoticeItem.group_id, func.count())
        .where(_owned_from(user_id, qq), _is_from_message())
        .group_by(NoticeItem.group_id)
    )
    rows = await session.execute(statement)
    return {group_id: count for group_id, count in rows}


@wrap_dao_errors
async def list_all_for_export(session: AsyncSession, user_id: int, limit: int) -> list[NoticeItem]:
    """该用户的全部事务（导出用），按 id 升序，最多 ``limit`` 条。"""
    statement = select(NoticeItem).where(_owned(user_id)).order_by(NoticeItem.id).limit(limit)
    return list(await session.scalars(statement))


@dataclass(frozen=True, slots=True)
class ItemState:
    """事务的状态快照：批量操作记录操作前后的状态，撤销时比对。"""

    item_id: int
    status: str
    is_relevant: bool
    gmt_modified: int
    snoozed_until: int | None = None


@wrap_dao_errors
async def lock_states(session: AsyncSession, user_id: int, item_ids: Sequence[int]) -> dict[int, ItemState]:
    """锁住该用户的这些事务并读取状态快照；不存在或不是该用户的 id 不在结果里。直接读库，不取会话里可能过期的对象。

    行锁保持到提交或回滚：PostgreSQL 下快照与随后的 UPDATE 之间不会插进别的反馈（理由同 ``lock_item``），
    按 id 顺序加锁，两个批量操作不会互相死锁。SQLite 没有行锁，改为先取写锁（见 ``begin_write``）。
    """
    if not item_ids:
        return {}
    await begin_write(session)
    statement = (
        select(
            NoticeItem.id,
            NoticeItem.status,
            NoticeItem.is_relevant,
            NoticeItem.gmt_modified,
            NoticeItem.snoozed_until,
        )
        .where(_owned(user_id), NoticeItem.id.in_(item_ids))
        .order_by(NoticeItem.id)
        .with_for_update()
    )
    rows = await session.execute(statement)
    return {row.id: ItemState(row.id, row.status, row.is_relevant, row.gmt_modified, row.snoozed_until) for row in rows}


@wrap_dao_errors
async def list_fresh_items(session: AsyncSession, user_id: int, item_ids: Sequence[int]) -> list[NoticeItem]:
    """按 id 读取该用户的事务，覆盖会话里已有的旧对象（刚用带条件的 UPDATE 改过状态时用）。"""
    if not item_ids:
        return []
    statement = (
        select(NoticeItem)
        .where(_owned(user_id), NoticeItem.id.in_(item_ids))
        .order_by(NoticeItem.id)
        .execution_options(populate_existing=True)
    )
    return list(await session.scalars(statement))


@wrap_dao_errors
async def list_active_ids(
    session: AsyncSession,
    user_id: int,
    limit: int | None,
    *,
    statuses: Sequence[str],
    urgency: str | None = None,
    qq: QqFilter = ALL_QQ,
    visible_at: int | None = None,
    unjudged_as: bool | None = None,
) -> list[int]:
    """``list_active`` 同条件、同顺序的事务 id（批量操作按筛选条件重新计算集合时用）；``limit`` 为 None 不限条数。

    Args:
        unjudged_as: 同 ``count_active``。
    """
    conditions = _active_where(user_id, statuses, urgency, qq, visible_at, unjudged_as)
    statement = select(NoticeItem.id).where(*conditions).order_by(*_active_order(session, visible_at)).limit(limit)
    return list(await session.scalars(statement))


@wrap_dao_errors
async def list_recent_expired_unhandled_ids(
    session: AsyncSession,
    user_id: int,
    time_after: int,
    limit: int | None,
    *,
    urgency: str | None = None,
    qq: QqFilter = ALL_QQ,
) -> list[int]:
    """``list_recent_expired_unhandled`` 同条件、同顺序的事务 id；``limit`` 为 None 不限条数。"""
    return list(
        await session.scalars(_expired_unhandled_statement(NoticeItem.id, user_id, time_after, limit, urgency, qq))
    )


@wrap_dao_errors
async def list_filtered_ids(
    session: AsyncSession,
    user_id: int,
    query: ItemQuery,
    limit: int | None,
    *,
    unjudged_as: bool | None = None,
    is_skipping_done: bool = False,
) -> tuple[list[int], int]:
    """``list_page`` 同条件、同顺序的事务 id，从第一条起最多 ``limit`` 条（不分页）；``limit`` 为 None 不限条数。

    Args:
        unjudged_as: 同 ``count_active``。
        is_skipping_done: 不要已完成的。

    Returns:
        (事务 id, 符合条件的总数)。
    """
    base = _filtered(user_id, query)
    if unjudged_as is not None:
        base = base.where(~_is_judged(unjudged_as))
    if is_skipping_done:
        base = base.where(NoticeItem.status != ItemStatus.DONE)
    total = await _count_rows(session, base)
    statement = base.with_only_columns(NoticeItem.id).order_by(*_filtered_order(query)).limit(limit)
    return list(await session.scalars(statement)), total


@wrap_dao_errors
async def restore_if_unchanged(
    session: AsyncSession, user_id: int, applied: ItemState, previous: ItemState, now: int
) -> bool:
    """该用户事务的状态、相关性与修改时间仍是 ``applied`` 那一组时，改回 ``previous`` 的状态与相关性（调用方负责提交）。

    批量操作清空的延后时间一并恢复；之后又重新延后过的，保留新的延后时间（延后不改修改时间，上面的比对看不出来）。
    判断与写入在同一条 UPDATE 里：之后被人工改过、被过期扫描改过或并进了新消息的事务，修改时间已经变了，不会被覆盖。

    Returns:
        是否恢复了。
    """
    statement = (
        update(NoticeItem)
        .where(
            _owned(user_id),
            NoticeItem.id == applied.item_id,
            NoticeItem.status == applied.status,
            NoticeItem.is_relevant.is_(applied.is_relevant),
            NoticeItem.gmt_modified == applied.gmt_modified,
        )
        .values(
            status=previous.status,
            is_relevant=previous.is_relevant,
            snoozed_until=func.coalesce(NoticeItem.snoozed_until, literal(previous.snoozed_until, BigInteger)),
            gmt_modified=now,
        )
        .execution_options(synchronize_session=False)
    )
    result = await session.execute(statement)
    return result.rowcount > 0


# ---------------------------------------------------------------- 已读、星标、延后
# 这几个标记都不更新 gmt_modified：批量撤销靠它判断事务的内容有没有再被改过（见 restore_if_unchanged）。


async def _update_marks(
    session: AsyncSession, user_id: int, item_ids: Sequence[int], *conditions: ColumnElement[bool], **values: object
) -> int:
    """改该用户这些事务的标记，返回匹配到几条。归属条件固定加在这里，各调用方漏不掉。"""
    statement = (
        update(NoticeItem)
        .where(_owned(user_id), NoticeItem.id.in_(item_ids), *conditions)
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    return (await session.execute(statement)).rowcount


@wrap_dao_errors
async def list_owned_ids(session: AsyncSession, user_id: int, item_ids: Sequence[int]) -> set[int]:
    """这些 id 里确实属于该用户的；其余的不存在或是别人的，不区分。"""
    if not item_ids:
        return set()
    return set(await session.scalars(select(NoticeItem.id).where(_owned(user_id), NoticeItem.id.in_(item_ids))))


@wrap_dao_errors
async def mark_read(session: AsyncSession, user_id: int, item_ids: Sequence[int], now: int) -> int:
    """把该用户这些事务里未读的标为已读（调用方负责提交）；已读的不动。

    Returns:
        实际改了几条。
    """
    return await _update_marks(session, user_id, item_ids, unread_condition(now), read_at=now)


@wrap_dao_errors
async def mark_unread(session: AsyncSession, user_id: int, item_ids: Sequence[int]) -> int:
    """把该用户的这些事务标为未读（调用方负责提交），返回改了几条。"""
    return await _update_marks(session, user_id, item_ids, NoticeItem.read_at.is_not(None), read_at=None)


@wrap_dao_errors
async def set_starred(session: AsyncSession, user_id: int, item_ids: Sequence[int], *, is_starred: bool) -> int:
    """给该用户的这些事务加上或去掉星标（调用方负责提交），返回匹配到几条。"""
    return await _update_marks(session, user_id, item_ids, is_starred=is_starred)


@wrap_dao_errors
async def set_snoozed_until(session: AsyncSession, user_id: int, item_ids: Sequence[int], until: int | None) -> int:
    """设置该用户这些事务延后到什么时候，None 为取消延后（调用方负责提交）。只改活跃的，其余的不动。

    Returns:
        其中活跃的事务数。
    """
    return await _update_marks(session, user_id, item_ids, NoticeItem.status.in_(ACTIVE_STATUSES), snoozed_until=until)


# ---------------------------------------------------------------- 来源 QQ


@wrap_dao_errors
async def map_item_qq_seqs(
    session: AsyncSession, user_id: int, item_ids: Collection[int]
) -> dict[int, tuple[int, ...]]:
    """该用户这些事务各自来自哪些 QQ（账号内编号，升序），列表上标注来源用；没有来源记录的不在结果里。"""
    if not item_ids:
        return {}
    statement = (
        select(ItemSource.item_id, UserQq.seq)
        .join(NoticeItem, NoticeItem.id == ItemSource.item_id)
        .join(RawMessageQq, RawMessageQq.raw_message_id == ItemSource.raw_message_id)
        .join(UserQq, UserQq.id == RawMessageQq.user_qq_id)
        .where(_owned(user_id), UserQq.user_id == user_id, ItemSource.item_id.in_(sorted(set(item_ids))))
        .distinct()
        .order_by(ItemSource.item_id, UserQq.seq)
    )
    result: dict[int, list[int]] = {}
    for item_id, seq in await session.execute(statement):
        result.setdefault(item_id, []).append(seq)
    return {item_id: tuple(seqs) for item_id, seqs in result.items()}


@wrap_dao_errors
async def map_item_groups(
    session: AsyncSession, user_id: int, item_ids: Collection[int], qq: QqFilter
) -> dict[int, int]:
    """单独看某个 QQ 时每条事务该显示的群：所选 QQ 最早收到的那条来源所在的群。

    事务自己的 ``group_id`` 是首个来源的群，那个群可能只有另一个 QQ 在。没有来自所选 QQ 的来源的不在结果里。
    """
    if not item_ids or not qq.is_active:
        return {}
    statement = (
        select(ItemSource.item_id, RawMessage.group_id)
        .join(NoticeItem, NoticeItem.id == ItemSource.item_id)
        .join(RawMessage, RawMessage.id == ItemSource.raw_message_id)
        .join(RawMessageQq, RawMessageQq.raw_message_id == RawMessage.id)
        .where(
            _owned(user_id),
            ItemSource.item_id.in_(sorted(set(item_ids))),
            RawMessageQq.user_qq_id.in_(qq.user_qq_ids),
        )
        .order_by(ItemSource.item_id, RawMessage.sent_at, RawMessage.id)
    )
    result: dict[int, int] = {}
    for item_id, group_id in await session.execute(statement):
        result.setdefault(item_id, group_id)
    return result


def _has_source_from_outer_qq() -> ColumnElement[bool]:
    """外层的事务有来自外层那个 QQ（``UserQq``）的来源。

    从事务出发找来源，而不是把 QQ、消息、事务连接起来：SQLite 没有统计信息时，后一种写法会把该 QQ 的全部消息与
    全部事务逐对组合，耗时随「消息数 × 事务数」增长。
    """
    return (
        select(ItemSource.item_id)
        .join(RawMessageQq, RawMessageQq.raw_message_id == ItemSource.raw_message_id)
        .where(ItemSource.item_id == NoticeItem.id, RawMessageQq.user_qq_id == UserQq.id)
        .correlate(NoticeItem, UserQq)
        .exists()
    )


@wrap_dao_errors
async def count_by_qq(
    session: AsyncSession, user_id: int, *, statuses: Sequence[str], visible_at: int | None = None
) -> dict[int, int]:
    """QQ 编号 → 来自它、处于这些状态的事务数，QQ 切换器用；一条都没有的 QQ 不在结果里。

    同一条事务来自几个 QQ 就在几处各算一次，加起来可以大于总数。

    Args:
        visible_at: 「现在」；给出时不算这一刻延后中的。
    """
    visible = (_not_snoozed(visible_at),) if visible_at is not None else ()
    item_count = (
        select(func.count())
        .select_from(NoticeItem)
        .where(_owned(user_id), NoticeItem.status.in_(statuses), *visible, _has_source_from_outer_qq())
        .correlate(UserQq)
        .scalar_subquery()
    )
    statement = select(UserQq.seq, item_count).where(UserQq.user_id == user_id)
    return {seq: count for seq, count in await session.execute(statement) if count}


@wrap_dao_errors
async def list_qq_seqs_with_items(session: AsyncSession, user_id: int, seqs: Collection[int]) -> set[int]:
    """这些 QQ（账号内编号）里，名下有该用户事务（不论状态）的那些。"""
    if not seqs:
        return set()
    has_item = select(NoticeItem.id).where(_owned(user_id), _has_source_from_outer_qq()).correlate(UserQq).exists()
    statement = select(UserQq.seq).where(UserQq.user_id == user_id, UserQq.seq.in_(sorted(set(seqs))), has_item)
    return set(await session.scalars(statement))
