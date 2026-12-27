"""处理流水线：待处理消息 → 聚合 → 模型判断 → 事务整理 → 即时推送。按用户执行，每个用户一把互斥锁。"""

import asyncio
import logging
from dataclasses import asdict, dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.clock import now_millis
from note_cue.consts.item_consts import UpsertChange
from note_cue.consts.llm_consts import LLM_REQUEST_RETRY_DELAYS_SECONDS, MAX_LLM_REQUEST_ROUNDS
from note_cue.consts.message_consts import MAX_CONVERSATION_MILLIS
from note_cue.consts.time_consts import MILLIS_PER_SECOND
from note_cue.dao import group_dao, raw_message_dao
from note_cue.dao.database import SessionFactory
from note_cue.dao.errors import DAOError
from note_cue.model.orm import NoticeItem, RawMessage
from note_cue.model.schemas import Candidate, RelatedItem
from note_cue.service.aggregate_service import aggregate, collect_conversation
from note_cue.service.classify_service import ClassifyService
from note_cue.service.correction_service import find_correction_target
from note_cue.service.item_service import ItemChangeHook, ItemService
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
    deferred: int = 0
    """模型请求失败、留到后面几轮重试的候选数。"""
    notified: int = 0


class Pipeline:
    """处理流水线（单例）。同一用户同一时刻只运行一轮，不同用户互不阻塞。"""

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
        self._locks: dict[int, asyncio.Lock] = {}
        """每个用户一把锁；条目数等于跑过流水线的用户数（有上限的活跃用户），不做回收。"""

    async def run_once(self, user_id: int) -> PipelineStats:
        """处理该用户的一批待处理消息。

        Raises:
            DAOError: 数据库读写失败（已处理的候选不会回滚）。
        """
        lock = self._locks.setdefault(user_id, asyncio.Lock())
        async with lock:
            return await self._run(user_id)

    async def _run(self, user_id: int) -> PipelineStats:
        stats = PipelineStats()
        now = now_millis()
        async with self._session_factory() as session:
            messages = await raw_message_dao.list_pending(session, user_id, now, PIPELINE_BATCH_SIZE)
            if not messages:
                return stats
            groups = await group_dao.list_groups(session, user_id)
            reply_texts = await self._load_reply_texts(session, user_id, messages)
        notes = {group.group_id: group.note for group in groups}
        candidates = await self._ready_candidates(
            user_id, aggregate(messages, self._window_millis, notes, reply_texts), now
        )
        if not candidates:
            return stats
        stats.messages = sum(len(candidate.raw_message_ids) for candidate in candidates)
        stats.candidates = len(candidates)
        failures = {message.id: message.llm_request_failures for message in messages}
        for candidate in candidates:
            outcome = await self._classify.classify(user_id, candidate)
            failed_rounds = max(failures.get(raw_id, 0) for raw_id in candidate.raw_message_ids) + 1
            if outcome.is_transient and failed_rounds < MAX_LLM_REQUEST_ROUNDS:
                await self._defer(user_id, candidate, failed_rounds)
                stats.deferred += 1
                continue
            result = await self._items.upsert(user_id, candidate, outcome, self._before_commit(user_id, candidate))
            self._count(stats, result.change)
            if result.item_id is not None:
                stats.notified += await self._deliver(user_id, result.item_id)
        logger.info("pipeline round, user_id=%s, %s", user_id, asdict(stats))
        return stats

    def _before_commit(self, user_id: int, candidate: Candidate) -> ItemChangeHook:
        """与事务写入同时提交：标记消息已处理、排队要发的推送（outbox），三者要么都成功要么都不成功。"""

        async def hook(session: AsyncSession, item: NoticeItem | None, change: UpsertChange) -> None:
            await raw_message_dao.mark_processed(session, user_id, candidate.raw_message_ids, now_millis())
            await self._notify.enqueue_item_change(user_id, session, item, change)

        return hook

    async def _defer(self, user_id: int, candidate: Candidate, failed_rounds: int) -> None:
        """模型请求失败：先不降级，记下失败轮数，退避一段时间后再判断，期间不占流水线。"""
        now = now_millis()
        retry_after = now + LLM_REQUEST_RETRY_DELAYS_SECONDS[failed_rounds - 1] * MILLIS_PER_SECOND
        async with self._session_factory() as session:
            await raw_message_dao.defer_after_llm_failure(
                session, user_id, candidate.raw_message_ids, failed_rounds, retry_after, now
            )
            await session.commit()
        logger.warning("llm request failed, candidate deferred, round=%d/%d", failed_rounds, MAX_LLM_REQUEST_ROUNDS)

    async def _deliver(self, user_id: int, item_id: int) -> int:
        """发送随事务排队的推送；数据库出错时留在队列里由补发任务处理，不影响同一轮后面的候选。"""
        try:
            return await self._notify.deliver_queued(user_id, item_id)
        except DAOError as e:
            logger.error("queued notify delivery failed, item_id=%s, error_type=%s", item_id, type(e).__name__)
            return 0

    async def _ready_candidates(self, user_id: int, candidates: list[Candidate], now: int) -> list[Candidate]:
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
                    user_id,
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
                candidate.related_item = await self._related_item(session, user_id, candidate, now)
                ready.append(candidate)
        return ready

    @staticmethod
    async def _related_item(session: AsyncSession, user_id: int, candidate: Candidate, now: int) -> RelatedItem | None:
        """候选可能在修改的已有事务：交给模型时带上它，模型判定是修改的话直接更新它而不是另建一条。"""
        item = await find_correction_target(
            session,
            user_id,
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

    @staticmethod
    async def _load_reply_texts(session: AsyncSession, user_id: int, messages: list[RawMessage]) -> dict[str, str]:
        """被回复的消息 id → 正文，查不到的为空串；几个群回复了同一个 id 时，取这批消息里先出现的那个群的。"""
        group_ids: dict[str, int] = {}
        for message in messages:
            if message.reply_to_message_id:
                group_ids.setdefault(message.reply_to_message_id, message.group_id)
        texts = await raw_message_dao.map_plain_texts(session, user_id, group_ids.values(), group_ids.keys())
        return {reply_id: texts.get((group_id, reply_id), "") for reply_id, group_id in group_ids.items()}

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
