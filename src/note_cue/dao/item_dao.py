"""notice_item / item_source 表数据访问。"""

from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import Select, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from note_cue.consts.item_consts import ACTIVE_STATUSES, ItemStatus
from note_cue.consts.message_consts import PrefilterResult
from note_cue.consts.web_consts import ItemSortField
from note_cue.dao.errors import wrap_dao_errors
from note_cue.model.orm import ItemSource, NoticeItem, RawMessage

SORT_COLUMNS = {
    ItemSortField.CREATED: NoticeItem.gmt_create.desc(),
    ItemSortField.START: NoticeItem.start_at.asc(),
    ItemSortField.DEADLINE: NoticeItem.deadline_at.asc(),
}


@dataclass(frozen=True, slots=True)
class ItemQuery:
    """事务列表查询条件（Query 对象）。分页参数由 Web 层校验上限。"""

    status: ItemStatus | None
    sort: ItemSortField
    page: int
    page_size: int


@wrap_dao_errors
async def insert_item(session: AsyncSession, item: NoticeItem) -> NoticeItem:
    """新增事务并刷新出 id（调用方负责提交）。"""
    session.add(item)
    await session.flush()
    return item


@wrap_dao_errors
async def add_sources(session: AsyncSession, item_id: int, raw_message_ids: Sequence[int], now: int) -> None:
    """关联来源消息；已关联的跳过。"""
    statement = select(ItemSource.raw_message_id).where(ItemSource.item_id == item_id)
    existing = set(await session.scalars(statement))
    for raw_message_id in dict.fromkeys(raw_message_ids):
        if raw_message_id not in existing:
            session.add(ItemSource(item_id=item_id, raw_message_id=raw_message_id, gmt_create=now))


@wrap_dao_errors
async def get_item(session: AsyncSession, item_id: int) -> NoticeItem | None:
    """按 id 查询事务。"""
    return await session.get(NoticeItem, item_id)


@wrap_dao_errors
async def get_item_with_sources(session: AsyncSession, item_id: int) -> NoticeItem | None:
    """按 id 查询事务，并加载来源消息。"""
    statement = (
        select(NoticeItem)
        .where(NoticeItem.id == item_id)
        .options(selectinload(NoticeItem.sources).selectinload(ItemSource.raw_message))
    )
    return await session.scalar(statement)


@wrap_dao_errors
async def get_latest_item_id(session: AsyncSession) -> int | None:
    """最新创建的事务 id，没有事务时为 None。"""
    return await session.scalar(select(NoticeItem.id).order_by(NoticeItem.id.desc()).limit(1))


@wrap_dao_errors
async def find_by_fingerprint(session: AsyncSession, fingerprint: str, created_after: int) -> NoticeItem | None:
    """按文本指纹查找近期最早的事务。

    包括已忽略的（抑制重复推送），不包括已过期的：每周重复的同一句通知应当是新事务。
    """
    statement = (
        select(NoticeItem)
        .where(
            NoticeItem.fingerprint == fingerprint,
            NoticeItem.status != ItemStatus.EXPIRED,
            NoticeItem.gmt_create >= created_after,
        )
        .order_by(NoticeItem.id)
        .limit(1)
    )
    return await session.scalar(statement)


def _active_items_from_group_messages(group_id: int) -> Select[tuple[NoticeItem]]:
    return (
        select(NoticeItem)
        .join(ItemSource, ItemSource.item_id == NoticeItem.id)
        .join(RawMessage, RawMessage.id == ItemSource.raw_message_id)
        .where(NoticeItem.status.in_(ACTIVE_STATUSES), RawMessage.group_id == group_id)
        .order_by(NoticeItem.id.desc())
        .limit(1)
    )


@wrap_dao_errors
async def find_active_by_source_message(session: AsyncSession, group_id: int, message_id: str) -> NoticeItem | None:
    """来源里包含某条群消息的最新活跃事务。"""
    statement = _active_items_from_group_messages(group_id).where(RawMessage.message_id == message_id)
    return await session.scalar(statement)


@wrap_dao_errors
async def find_active_by_notice_sender(
    session: AsyncSession, group_id: int, sender_id: int, created_after: int
) -> NoticeItem | None:
    """某人在某群发的通知（直通消息）所生成的最新活跃事务。"""
    statement = _active_items_from_group_messages(group_id).where(
        RawMessage.sender_id == sender_id,
        RawMessage.is_announcement.is_(False),
        RawMessage.prefilter_result == PrefilterResult.DIRECT,
        NoticeItem.gmt_create >= created_after,
    )
    return await session.scalar(statement)


@wrap_dao_errors
async def list_merge_candidates(session: AsyncSession, created_after: int) -> list[NoticeItem]:
    """列出可能与新候选合并的活跃事务。"""
    statement = select(NoticeItem).where(NoticeItem.status.in_(ACTIVE_STATUSES), NoticeItem.gmt_create >= created_after)
    return list(await session.scalars(statement))


def _filtered(query: ItemQuery) -> Select[tuple[NoticeItem]]:
    statement = select(NoticeItem)
    if query.status is not None:
        statement = statement.where(NoticeItem.status == query.status)
    return statement


@wrap_dao_errors
async def list_page(session: AsyncSession, query: ItemQuery) -> tuple[list[NoticeItem], int]:
    """分页查询事务。

    Returns:
        (当前页事务, 符合条件的总数)。
    """
    base = _filtered(query)
    total = int(await session.scalar(select(func.count()).select_from(base.subquery())) or 0)
    statement = (
        base.order_by(SORT_COLUMNS[query.sort], NoticeItem.id.desc())
        .offset((query.page - 1) * query.page_size)
        .limit(query.page_size)
    )
    return list(await session.scalars(statement)), total


@wrap_dao_errors
async def count_by_status(session: AsyncSession) -> dict[str, int]:
    """各状态事务数量。"""
    rows = await session.execute(select(NoticeItem.status, func.count()).group_by(NoticeItem.status))
    return {status: count for status, count in rows}


def _time_until(cutoff: int) -> Select[tuple[NoticeItem]]:
    """带时间、且已有的开始与截止时间都早于 cutoff 的活跃事务。"""
    has_time = or_(NoticeItem.start_at.is_not(None), NoticeItem.deadline_at.is_not(None))
    return select(NoticeItem).where(
        NoticeItem.status.in_(ACTIVE_STATUSES),
        has_time,
        or_(NoticeItem.start_at.is_(None), NoticeItem.start_at < cutoff),
        or_(NoticeItem.deadline_at.is_(None), NoticeItem.deadline_at < cutoff),
    )


@wrap_dao_errors
async def list_expirable(session: AsyncSession, now: int) -> list[NoticeItem]:
    """列出时间已全部过去的活跃事务。"""
    return list(await session.scalars(_time_until(now)))


@wrap_dao_errors
async def list_due_soon(session: AsyncSession, now: int, until: int) -> list[NoticeItem]:
    """列出开始或截止时间落在 [now, until) 内的活跃相关事务。"""
    in_window_start = NoticeItem.start_at.between(now, until - 1)
    in_window_deadline = NoticeItem.deadline_at.between(now, until - 1)
    statement = select(NoticeItem).where(
        NoticeItem.status.in_(ACTIVE_STATUSES),
        NoticeItem.is_relevant.is_(True),
        or_(in_window_start, in_window_deadline),
    )
    return list(await session.scalars(statement))


@wrap_dao_errors
async def list_created_between(
    session: AsyncSession, start: int, end: int, urgencies: Sequence[str], limit: int
) -> list[NoticeItem]:
    """列出某时间段内创建、指定紧急度的活跃事务（每日摘要用）。"""
    statement = (
        select(NoticeItem)
        .where(
            NoticeItem.status.in_(ACTIVE_STATUSES),
            NoticeItem.urgency.in_(urgencies),
            NoticeItem.gmt_create.between(start, end - 1),
        )
        .order_by(NoticeItem.gmt_create)
        .limit(limit)
    )
    return list(await session.scalars(statement))


@wrap_dao_errors
async def list_calendar_items(session: AsyncSession, min_confidence: float) -> list[NoticeItem]:
    """列出可进日历的事务：已确认，或待确认且相关、置信度达标；必须带时间。"""
    has_time = or_(NoticeItem.start_at.is_not(None), NoticeItem.deadline_at.is_not(None))
    trusted_pending = (
        (NoticeItem.status == ItemStatus.PENDING)
        & NoticeItem.is_relevant.is_(True)
        & (NoticeItem.confidence >= min_confidence)
    )
    statement = select(NoticeItem).where(has_time, or_(NoticeItem.status == ItemStatus.CONFIRMED, trusted_pending))
    return list(await session.scalars(statement))


@wrap_dao_errors
async def list_source_texts(session: AsyncSession, item_id: int) -> list[str]:
    """按时间顺序列出事务来源消息的文本。"""
    statement = (
        select(RawMessage.plain_text)
        .join(ItemSource, ItemSource.raw_message_id == RawMessage.id)
        .where(ItemSource.item_id == item_id)
        .order_by(RawMessage.sent_at)
    )
    return list(await session.scalars(statement))
