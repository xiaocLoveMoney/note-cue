"""处理流水线：待处理消息 → 聚合 → 模型判断 → 事务整理 → 即时推送。"""

import asyncio
import logging
from dataclasses import asdict, dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.clock import now_millis
from note_cue.consts.item_consts import LOW_CONFIDENCE_THRESHOLD, UpsertChange, Urgency
from note_cue.consts.message_consts import MAX_CONVERSATION_MILLIS
from note_cue.consts.notify_consts import EVERY_ITEM_CHANNELS, NotifyKind
from note_cue.dao import group_dao, item_dao, raw_message_dao
from note_cue.dao.database import SessionFactory
from note_cue.model.orm import RawMessage
from note_cue.model.schemas import Candidate, RelatedItem
from note_cue.service.aggregate_service import aggregate, collect_conversation
from note_cue.service.classify_service import ClassifyService
from note_cue.service.correction_service import find_correction_target
from note_cue.service.item_service import ItemService
from note_cue.service.notify_service import NotifyService

logger = logging.getLogger(__name__)

PIPELINE_BATCH_SIZE = 200
CONVERSATION_MESSAGE_LIMIT = 500


@dataclass(slots=True)
class PipelineStats:
    """一轮处理的统计。"""

    messages: int = 0
    candidates: int = 0
    created: int = 0
    merged: int = 0
    rescheduled: int = 0
    skipped: int = 0
    notified: int = 0


class Pipeline:
    """处理流水线。同一时刻只运行一轮。"""

    def __init__(
        self,
        session_factory: SessionFactory,
        classify: ClassifyService,
        items: ItemService,
        notify: NotifyService,
        window_millis: int,
    ) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            classify / items / notify: 各环节服务。
            window_millis: 聚合窗口；消息至少静置这么久才处理，以便合并连续消息。
        """
        self._session_factory = session_factory
        self._classify = classify
        self._items = items
        self._notify = notify
        self._window_millis = window_millis
        self._lock = asyncio.Lock()

    async def run_once(self) -> PipelineStats:
        """处理一批待处理消息。

        Raises:
            DAOError: 数据库读写失败（已处理的候选不会回滚）。
        """
        async with self._lock:
            return await self._run()

    async def _run(self) -> PipelineStats:
        stats = PipelineStats()
        now = now_millis()
        async with self._session_factory() as session:
            messages = await raw_message_dao.list_pending(session, now, PIPELINE_BATCH_SIZE)
            groups = await group_dao.list_groups(session)
            reply_texts = await self._load_reply_texts(session, messages)
        if not messages:
            return stats
        notes = {group.group_id: group.note for group in groups}
        candidates = await self._ready_candidates(aggregate(messages, self._window_millis, notes, reply_texts), now)
        if not candidates:
            return stats
        stats.messages = sum(len(candidate.raw_message_ids) for candidate in candidates)
        stats.candidates = len(candidates)
        for candidate in candidates:
            outcome = await self._classify.classify(candidate)
            result = await self._items.upsert(candidate, outcome)
            async with self._session_factory() as session:
                await raw_message_dao.mark_processed(session, candidate.raw_message_ids, now_millis())
                await session.commit()
            self._count(stats, result.change)
            if result.item_id is not None:
                stats.notified += await self._notify_change(result.item_id, result.change)
        logger.info("pipeline round, %s", asdict(stats))
        return stats

    async def _ready_candidates(self, candidates: list[Candidate], now: int) -> list[Candidate]:
        """筛出讨论已结束的候选并附上群内讨论。

        讨论窗口滑动计时：每来一条和通知有关的发言（发起人发言、回复、@发起人）就重新计时，安静满一个窗口才处理，
        避免讨论还没完就把通知发出去；
        从首条消息起超过 ``MAX_CONVERSATION_MILLIS`` 仍有人在说，也照常处理。
        """
        cutoff = now - self._window_millis
        ready: list[Candidate] = []
        async with self._session_factory() as session:
            for candidate in candidates:
                has_waited_too_long = now - candidate.first_sent_at >= MAX_CONVERSATION_MILLIS
                if candidate.last_sent_at > cutoff and not has_waited_too_long:
                    # 候选自己的最后一条消息都还在窗口内，对话不可能已经安静，省掉这次查询
                    continue
                group_messages = await raw_message_dao.list_group_messages_between(
                    session,
                    candidate.group_id,
                    candidate.first_sent_at,
                    candidate.first_sent_at + MAX_CONVERSATION_MILLIS,
                    CONVERSATION_MESSAGE_LIMIT,
                )
                conversation = collect_conversation(candidate, group_messages, self._window_millis)
                is_quiet = conversation.end_at <= cutoff
                if not (is_quiet or has_waited_too_long):
                    continue
                candidate.discussion = conversation.discussion
                candidate.related_item = await self._related_item(session, candidate, now)
                ready.append(candidate)
        return ready

    @staticmethod
    async def _related_item(session: AsyncSession, candidate: Candidate, now: int) -> RelatedItem | None:
        """候选可能在修改的已有事务：交给模型时带上它，模型判定是修改的话直接更新它而不是另建一条。"""
        item = await find_correction_target(
            session,
            group_id=candidate.group_id,
            sender_id=candidate.sender_id,
            reply_to_message_id=candidate.reply_to_message_id,
            text=candidate.text,
            is_wording_trusted=not candidate.is_direct,
            now=now,
        )
        if item is None:
            return None
        return RelatedItem(item.id, item.title, item.summary or "", item.start_at, item.deadline_at, item.location)

    async def _notify_change(self, item_id: int, change: UpsertChange) -> int:
        if change == UpsertChange.RESCHEDULED:
            return await self._notify.notify_item(item_id, NotifyKind.RESCHEDULED)
        if change != UpsertChange.CREATED:
            return 0
        async with self._session_factory() as session:
            item = await item_dao.get_item(session, item_id)
        if item is None:
            return 0
        if item.urgency == Urgency.IMMEDIATE:
            return await self._notify.notify_item(item_id, NotifyKind.IMMEDIATE)
        # 非紧急事务只发给邮件这类「全量」渠道；模型没判出来的降级事务留给每日摘要，不即时打扰
        is_trusted = item.urgency == Urgency.DIGEST and item.confidence >= LOW_CONFIDENCE_THRESHOLD
        if not is_trusted:
            return 0
        return await self._notify.notify_item(item_id, NotifyKind.IMMEDIATE, EVERY_ITEM_CHANNELS)

    @staticmethod
    async def _load_reply_texts(session: AsyncSession, messages: list[RawMessage]) -> dict[str, str]:
        texts: dict[str, str] = {}
        for message in messages:
            reply_id = message.reply_to_message_id
            if reply_id and reply_id not in texts:
                replied = await raw_message_dao.get_by_message_id(session, message.group_id, reply_id)
                texts[reply_id] = replied.plain_text if replied else ""
        return texts

    @staticmethod
    def _count(stats: PipelineStats, change: UpsertChange) -> None:
        match change:
            case UpsertChange.CREATED:
                stats.created += 1
            case UpsertChange.MERGED:
                stats.merged += 1
            case UpsertChange.RESCHEDULED:
                stats.rescheduled += 1
            case _:
                stats.skipped += 1
