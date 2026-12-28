"""事务列表的批量处理（按用户隔离）：勾选多条一次确认 / 忽略，限时撤销；或一次改已读、星标、延后。

只复用单条反馈已有的状态流转（``item_dao.mark_relevance``）：确认相关 → 已确认（已过期的保持已过期），
忽略 → 已忽略。归档页的「恢复」就是确认相关，把已忽略、已完成的事务改回已确认；不新增「改回待确认」之类的语义。
已读、星标、延后只是标记，不建批次、不记反馈，再点一次就能改回来。
"""

import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.clock import now_millis
from note_cue.consts.bulk_consts import (
    BULK_STATE_CHUNK_SIZE,
    BULK_UNDO_WINDOW_SECONDS,
    BULK_VERDICTS,
    MAX_BULK_ITEMS,
    BulkAction,
    FeedbackSource,
)
from note_cue.consts.item_consts import FeedbackVerdict, ItemStatus, Urgency
from note_cue.consts.time_consts import MILLIS_PER_SECOND
from note_cue.consts.web_consts import ItemSortField, ListScope
from note_cue.dao import bulk_dao, feedback_dao, item_dao
from note_cue.dao.database import SessionFactory, write_session
from note_cue.dao.item_dao import ALL_QQ, ItemQuery, ItemState, QqFilter
from note_cue.model.orm import BulkBatch, BulkBatchItem, Feedback
from note_cue.service.dashboard_service import AGENDA_SCOPES, agenda_statuses, overdue_after, scoped_query
from note_cue.service.errors import (
    BulkBatchNotFoundError,
    BulkLimitError,
    BulkUndoUnavailableError,
    InvalidInputError,
    ItemNotFoundError,
)
from note_cue.service.feedback_service import expected_output

logger = logging.getLogger(__name__)

UNDO_WINDOW_MILLIS = BULK_UNDO_WINDOW_SECONDS * MILLIS_PER_SECOND
FIRST_PAGE = 1


@dataclass(frozen=True, slots=True)
class BulkCriteria:
    """「选择全部符合条件的」提交的筛选条件，与列表页的查询参数同口径（已由 Web 层校验）。"""

    scope: ListScope
    status: ItemStatus | None = None
    """只对「全部事务」有效。"""
    urgency: Urgency | None = None
    """只对「收件箱」有效。"""
    sort: ItemSortField = ItemSortField.CREATED
    """只对「全部事务」有效：超过单次上限时按这个顺序取前面的。"""
    qq: QqFilter = ALL_QQ
    """只处理来自这些 QQ 的事务；已确认属于当前用户。漏掉它会误伤页面上看不见的事务。"""


@dataclass(frozen=True, slots=True)
class BulkStateChange:
    """不建批次的批量操作：标为已读 / 未读、加 / 去星标、延后。"""

    action: BulkAction
    snooze_until: int | None = None
    """只对延后有效：到点的毫秒时间戳，已由 ``resolve_snooze_time`` 校验；None 为取消延后。"""


@dataclass(frozen=True, slots=True)
class BulkBatchSummary:
    """一次批量操作的结果，列表页顶部的提示用。"""

    batch_id: int
    verdict: FeedbackVerdict
    changed_count: int
    remaining_count: int
    is_undone: bool
    restored_count: int
    can_undo: bool
    """还能撤销：没撤销过、有实际改动、且没过撤销时限。"""


class BulkService:
    """批量处理服务。"""

    def __init__(self, session_factory: SessionFactory, tz: ZoneInfo) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            tz: 本地时区（反馈样例里的时间按它格式化）。
        """
        self._session_factory = session_factory
        self._tz = tz

    async def apply_to_ids(self, user_id: int, verdict: FeedbackVerdict, item_ids: Sequence[int]) -> BulkBatchSummary:
        """对逐条勾选的事务执行批量反馈。只要有一个 id 不存在或不是该用户的，整批都不执行。

        Args:
            user_id: 当前用户。
            verdict: 确认相关或忽略。
            item_ids: 勾选的事务 id（已由 Web 层校验范围），重复的只算一次。

        Raises:
            InvalidInputError: verdict 不支持批量，或没有勾选任何事务。
            BulkLimitError: 勾选的事务超过 ``MAX_BULK_ITEMS``。
            ItemNotFoundError: 有事务不存在或不属于该用户（两者不区分）。
            DAOError: 数据库读写失败。
        """
        unique_ids = _checked_ids(item_ids)
        _check_verdict(verdict)
        now = now_millis()
        async with write_session(self._session_factory) as session:
            return await self._apply(session, user_id, verdict, unique_ids, 0, now)

    async def apply_to_matching(
        self, user_id: int, verdict: FeedbackVerdict, criteria: BulkCriteria
    ) -> BulkBatchSummary:
        """对该用户全部符合筛选条件的事务执行批量反馈：集合在服务端按条件重新计算，不信任页面上的勾选。

        页面载入之后新进来、或已被别处处理掉的事务都以执行这一刻的库为准，避免过期页面误改。
        已经是目标状态、再处理一次也不会变的不算在内：它们处理后仍符合条件，算进来会一直占着前面的名额。
        确认时一般也不含已完成的（见 ``_is_skipping_done``）。
        超过 ``MAX_BULK_ITEMS`` 时按页面同样的先后顺序只处理前面的，``remaining_count`` 报出还剩多少条。

        Raises:
            InvalidInputError: verdict 不支持批量。
            DAOError: 数据库读写失败。
        """
        _check_verdict(verdict)
        now = now_millis()
        async with write_session(self._session_factory) as session:
            item_ids, total = await self._matching_ids(
                session,
                user_id,
                criteria,
                now,
                MAX_BULK_ITEMS,
                unjudged_as=verdict == FeedbackVerdict.RELEVANT,
                is_skipping_done=_is_skipping_done(verdict, criteria),
            )
            return await self._apply(session, user_id, verdict, item_ids, max(0, total - len(item_ids)), now)

    async def change_state_of_ids(self, user_id: int, change: BulkStateChange, item_ids: Sequence[int]) -> int:
        """给逐条勾选的事务改已读、星标或延后。只要有一个 id 不存在或不是该用户的，整批都不执行。

        Returns:
            处理了几条；延后时只算其中活跃的（已完成、已忽略、已过期的不能延后，跳过）。

        Raises:
            InvalidInputError: 没有勾选任何事务，或 ``change.action`` 不是改标记的操作。
            BulkLimitError: 勾选的事务超过 ``MAX_BULK_ITEMS``。
            ItemNotFoundError: 有事务不存在或不属于该用户（两者不区分）。
            DAOError: 数据库读写失败。
        """
        unique_ids = _checked_ids(item_ids)
        async with self._session_factory() as session:
            owned = await item_dao.list_owned_ids(session, user_id, unique_ids)
            if len(owned) != len(unique_ids):
                raise ItemNotFoundError(f"items not found: {len(unique_ids) - len(owned)}")
            changed = await _change_state(session, user_id, change, unique_ids)
            await session.commit()
        return changed

    async def change_state_of_matching(self, user_id: int, change: BulkStateChange, criteria: BulkCriteria) -> int:
        """给该用户全部符合筛选条件的事务改已读、星标或延后，不受 ``MAX_BULK_ITEMS`` 限制。

        改完之后这些事务多半仍符合条件，分批提交会一直停在第一批上，所以一次做完。

        Returns:
            同 ``change_state_of_ids``。

        Raises:
            InvalidInputError: ``change.action`` 不是改标记的操作。
            DAOError: 数据库读写失败。
        """
        async with self._session_factory() as session:
            item_ids, _ = await self._matching_ids(session, user_id, criteria, now_millis(), None)
            changed = await _change_state(session, user_id, change, item_ids)
            await session.commit()
        return changed

    async def undo(self, user_id: int, batch_id: int) -> BulkBatchSummary:
        """撤销该用户的一次批量操作：只恢复之后没再被改过的事务，并删掉这次记下的反馈。

        Raises:
            BulkBatchNotFoundError: 批次不存在（含已清理）或不属于该用户（不区分）。
            BulkUndoUnavailableError: 已撤销过或已过撤销时限。
            DAOError: 数据库读写失败。
        """
        now = now_millis()
        async with self._session_factory() as session:
            if await bulk_dao.get_batch(session, user_id, batch_id) is None:
                raise BulkBatchNotFoundError(f"batch not found: {batch_id}")
            if not await bulk_dao.claim_undo(session, user_id, batch_id, now - UNDO_WINDOW_MILLIS, now):
                raise BulkUndoUnavailableError(f"batch not undoable: {batch_id}")
            restored_feedback_ids: list[int] = []
            restored_count = 0
            for entry in await bulk_dao.list_entries(session, user_id, batch_id):
                applied = ItemState(
                    entry.item_id, entry.applied_status, entry.applied_is_relevant, entry.applied_modified
                )
                previous = ItemState(
                    entry.item_id, entry.previous_status, entry.previous_is_relevant, now, entry.previous_snoozed_until
                )
                if not await item_dao.restore_if_unchanged(session, user_id, applied, previous, now):
                    continue
                restored_count += 1
                if entry.feedback_id is not None:
                    restored_feedback_ids.append(entry.feedback_id)
            await feedback_dao.delete_by_ids(session, user_id, restored_feedback_ids)
            await bulk_dao.set_restored_count(session, user_id, batch_id, restored_count)
            await session.commit()
            batch = await bulk_dao.get_batch(session, user_id, batch_id)
            if batch is None:
                raise BulkBatchNotFoundError(f"batch vanished: {batch_id}")
            summary = _summarize(batch, now)
        logger.info("bulk undone, user_id=%d, batch_id=%d, restored=%d", user_id, batch_id, restored_count)
        return summary

    async def batch_summary(self, user_id: int, batch_id: int) -> BulkBatchSummary | None:
        """该用户某次批量操作的结果；批次不存在（或已清理）、不是该用户的时返回 None。

        Raises:
            DAOError: 查询失败。
        """
        async with self._session_factory() as session:
            batch = await bulk_dao.get_batch(session, user_id, batch_id)
            return _summarize(batch, now_millis()) if batch is not None else None

    async def _matching_ids(
        self,
        session: AsyncSession,
        user_id: int,
        criteria: BulkCriteria,
        now: int,
        limit: int | None,
        *,
        unjudged_as: bool | None = None,
        is_skipping_done: bool = False,
    ) -> tuple[list[int], int]:
        """按列表页同样的条件算出事务 id（最多 ``limit`` 条，None 不限）与总数。

        Args:
            unjudged_as: 给出时只算按这个相关性判断后还会变化的。
            is_skipping_done: 不要已完成的；日程类列表页本来就没有。
        """
        scope = criteria.scope
        if scope in AGENDA_SCOPES:
            # 与看板快照同口径：没有延后的活跃事务（收件箱只看待确认）加上最近自动过期、从未处理过的；已逾期的排在前面。
            # 从未处理过的一定会变化，不用再按 unjudged_as 筛
            statuses = agenda_statuses(scope)
            urgency = criteria.urgency if scope == ListScope.INBOX else None
            time_after = overdue_after(now)
            overdue = await item_dao.list_recent_expired_unhandled_ids(
                session, user_id, time_after, limit, urgency=urgency, qq=criteria.qq
            )
            active = await item_dao.list_active_ids(
                session,
                user_id,
                limit,
                statuses=statuses,
                urgency=urgency,
                qq=criteria.qq,
                visible_at=now,
                unjudged_as=unjudged_as,
            )
            if limit is None:
                return [*overdue, *active], len(overdue) + len(active)
            total = await item_dao.count_active(
                session,
                user_id,
                statuses=statuses,
                urgency=urgency,
                qq=criteria.qq,
                visible_at=now,
                unjudged_as=unjudged_as,
            )
            total += await item_dao.count_recent_expired_unhandled(
                session, user_id, time_after, urgency=urgency, qq=criteria.qq
            )
            return [*overdue, *active][:limit], total
        statuses = (criteria.status,) if criteria.status is not None else ()
        query = ItemQuery(statuses, criteria.sort, FIRST_PAGE, MAX_BULK_ITEMS, criteria.qq)
        return await item_dao.list_filtered_ids(
            session,
            user_id,
            scoped_query(scope, query, now),
            limit,
            unjudged_as=unjudged_as,
            is_skipping_done=is_skipping_done,
        )

    async def _apply(
        self,
        session: AsyncSession,
        user_id: int,
        verdict: FeedbackVerdict,
        item_ids: list[int],
        remaining: int,
        now: int,
    ) -> BulkBatchSummary:
        """在调用方的事务里逐条改状态（与单条反馈同一条带条件的 UPDATE）、记反馈与撤销明细。

        Raises:
            ItemNotFoundError: 有事务不存在或不属于该用户；此时还没有写入任何东西。
        """
        is_relevant = verdict == FeedbackVerdict.RELEVANT
        before = await item_dao.lock_states(session, user_id, item_ids)
        if len(before) != len(item_ids):
            raise ItemNotFoundError(f"items not found: {len(item_ids) - len(before)}")
        changed_ids: list[int] = []
        for item_id in item_ids:
            if await item_dao.mark_relevance(session, user_id, item_id, is_relevant=is_relevant, now=now):
                changed_ids.append(item_id)
        items = await item_dao.list_fresh_items(session, user_id, changed_ids)
        feedbacks = [
            Feedback(
                user_id=user_id,
                item_id=item.id,
                verdict=verdict,
                source_text=item.source_text,
                expected=expected_output(item, self._tz),
                source=FeedbackSource.BULK,
                gmt_create=now,
            )
            for item in items
        ]
        await feedback_dao.insert_feedbacks(session, feedbacks)
        entries = [
            BulkBatchItem(
                item_id=item.id,
                previous_status=before[item.id].status,
                previous_is_relevant=before[item.id].is_relevant,
                previous_snoozed_until=before[item.id].snoozed_until,
                applied_status=item.status,
                applied_is_relevant=item.is_relevant,
                applied_modified=item.gmt_modified,
                feedback_id=feedback.id,
            )
            for item, feedback in zip(items, feedbacks, strict=True)
        ]
        # 顺手清掉已过撤销时限的旧批次，表不会无限增长
        await bulk_dao.delete_created_before(session, user_id, now - UNDO_WINDOW_MILLIS)
        batch = BulkBatch(
            user_id=user_id,
            verdict=verdict,
            changed_count=len(entries),
            remaining_count=remaining,
            restored_count=0,
            gmt_create=now,
            gmt_modified=now,
        )
        batch = await bulk_dao.insert_batch(session, batch, entries)
        logger.info(
            "bulk applied, user_id=%d, verdict=%s, requested=%d, changed=%d, remaining=%d, batch_id=%d",
            user_id,
            verdict,
            len(item_ids),
            len(entries),
            remaining,
            batch.id,
        )
        return _summarize(batch, now)


def _checked_ids(item_ids: Sequence[int]) -> list[int]:
    """去重后的勾选 id。

    Raises:
        InvalidInputError: 没有勾选任何事务。
        BulkLimitError: 超过 ``MAX_BULK_ITEMS``。
    """
    unique_ids = list(dict.fromkeys(item_ids))
    if not unique_ids:
        raise InvalidInputError("no item selected")
    if len(unique_ids) > MAX_BULK_ITEMS:
        raise BulkLimitError(f"too many items: {len(unique_ids)}")
    return unique_ids


async def _change_state(session: AsyncSession, user_id: int, change: BulkStateChange, item_ids: Sequence[int]) -> int:
    """分块改标记，不提交；返回处理了几条。"""
    apply = _state_updater(session, user_id, change)
    changed = 0
    for start in range(0, len(item_ids), BULK_STATE_CHUNK_SIZE):
        changed += await apply(item_ids[start : start + BULK_STATE_CHUNK_SIZE])
    logger.info("bulk state changed, user_id=%d, action=%s, items=%d", user_id, change.action, changed)
    return changed


def _state_updater(
    session: AsyncSession, user_id: int, change: BulkStateChange
) -> Callable[[Sequence[int]], Awaitable[int]]:
    match change.action:
        case BulkAction.READ:
            now = now_millis()
            return lambda ids: item_dao.mark_read(session, user_id, ids, now)
        case BulkAction.UNREAD:
            return lambda ids: item_dao.mark_unread(session, user_id, ids)
        case BulkAction.STAR | BulkAction.UNSTAR:
            is_starred = change.action == BulkAction.STAR
            return lambda ids: item_dao.set_starred(session, user_id, ids, is_starred=is_starred)
        case BulkAction.SNOOZE:
            return lambda ids: item_dao.set_snoozed_until(session, user_id, ids, change.snooze_until)
        case _:
            raise InvalidInputError(f"not a state action: {change.action}")


def _check_verdict(verdict: FeedbackVerdict) -> None:
    if verdict not in BULK_VERDICTS.values():
        raise InvalidInputError(f"verdict not supported in bulk: {verdict}")


def _is_skipping_done(verdict: FeedbackVerdict, criteria: BulkCriteria) -> bool:
    """对「全部符合条件的」点确认时，要不要跳过已完成的事务。

    在「全部事务」「已加星标」里点确认，指的是还没处理的那些；把交过的作业一起改回已确认，会重新提醒。
    在「已归档」里点的是「恢复」，或者专门筛出已完成的，才包括它们。
    """
    if verdict != FeedbackVerdict.RELEVANT:
        return False
    return criteria.scope != ListScope.ARCHIVE and criteria.status != ItemStatus.DONE


def _summarize(batch: BulkBatch, now: int) -> BulkBatchSummary:
    is_undone = batch.undone_at is not None
    is_within_window = now - batch.gmt_create < UNDO_WINDOW_MILLIS
    return BulkBatchSummary(
        batch_id=batch.id,
        verdict=FeedbackVerdict(batch.verdict),
        changed_count=batch.changed_count,
        remaining_count=batch.remaining_count,
        is_undone=is_undone,
        restored_count=batch.restored_count,
        can_undo=not is_undone and batch.changed_count > 0 and is_within_window,
    )
