"""事务整理：把判断结果写入事务库，处理多群转发去重、补充合并、改期与过期。"""

import hashlib
import logging
import re
from dataclasses import dataclass
from datetime import datetime
from difflib import SequenceMatcher
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.clock import from_local, now_millis
from note_cue.consts.item_consts import (
    FALLBACK_TITLE_LENGTH,
    FINGERPRINT_LENGTH,
    IMMEDIATE_WINDOW_HOURS,
    LOW_CONFIDENCE_THRESHOLD,
    MAX_SUMMARY_LENGTH,
    MERGE_LOOKBACK_DAYS,
    RESCHEDULE_SIMILARITY_THRESHOLD,
    TITLE_SIMILARITY_THRESHOLD,
    ItemCategory,
    ItemStatus,
    UpsertChange,
    Urgency,
)
from note_cue.consts.time_consts import LLM_DATETIME_FORMAT, MILLIS_PER_DAY, MILLIS_PER_HOUR
from note_cue.dao import item_dao
from note_cue.dao.database import SessionFactory
from note_cue.model.orm import NoticeItem
from note_cue.model.schemas import Candidate
from note_cue.service.aggregate_service import render_discussion
from note_cue.service.classify_service import ClassifyOutcome
from note_cue.service.sanitizer import mask_text

logger = logging.getLogger(__name__)

DISCUSSION_SEPARATOR = "\n--- 群内讨论 ---\n"
_NORMALIZE_PATTERN = re.compile(r"[\s\W_]+", re.UNICODE)


@dataclass(frozen=True, slots=True)
class UpsertResult:
    """写入结果。"""

    item_id: int | None
    change: UpsertChange


def fingerprint(text: str) -> str:
    """去掉空白与标点后的文本哈希，用于识别多群转发的同一通知。"""
    normalized = _NORMALIZE_PATTERN.sub("", text).lower()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:FINGERPRINT_LENGTH]


def parse_local_time(value: str | None, tz: ZoneInfo) -> int | None:
    """解析模型输出的 ``YYYY-MM-DD HH:MM`` 本地时间；格式不对返回 None。"""
    if not value:
        return None
    try:
        return from_local(datetime.strptime(value.strip(), LLM_DATETIME_FORMAT), tz)
    except ValueError:
        return None


def title_similarity(left: str, right: str) -> float:
    """标题相似度（difflib ratio）。"""
    return SequenceMatcher(None, left, right).ratio()


def title_containment(left: str, right: str) -> float:
    """较短标题有多大比例的字符按顺序出现在较长标题中；改期通知的标题往往很短（如「班会改期」）。"""
    shorter = min(len(left), len(right))
    if not shorter:
        return 0.0
    matched = sum(block.size for block in SequenceMatcher(None, left, right).get_matching_blocks())
    return matched / shorter


def decide_urgency(
    *, is_relevant: bool, confidence: float, is_at_me: bool, start_at: int | None, deadline_at: int | None, now: int
) -> Urgency:
    """紧急度：无关 → 只进看板；@我或 48 小时内发生/截止 → 立即推送；其余按置信度进摘要或看板。"""
    if not is_relevant:
        return Urgency.BOARD_ONLY
    times = [value for value in (start_at, deadline_at) if value is not None and value >= now]
    is_soon = bool(times) and min(times) - now <= IMMEDIATE_WINDOW_HOURS * MILLIS_PER_HOUR
    if is_at_me or is_soon:
        return Urgency.IMMEDIATE
    return Urgency.DIGEST if confidence >= LOW_CONFIDENCE_THRESHOLD else Urgency.BOARD_ONLY


def _is_future_or_untimed(item: NoticeItem, now: int) -> bool:
    times = [value for value in (item.start_at, item.deadline_at) if value is not None]
    return not times or max(times) >= now


class ItemService:
    """事务整理服务。"""

    def __init__(self, session_factory: SessionFactory, tz: ZoneInfo) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            tz: 解析模型输出时间所用的本地时区。
        """
        self._session_factory = session_factory
        self._tz = tz

    async def upsert(self, candidate: Candidate, outcome: ClassifyOutcome) -> UpsertResult:
        """把一个候选的判断结果写入事务库。

        规则：模型高置信度判为无关且非直通 → 跳过；文本指纹相同 → 合并（含已忽略事务，抑制重复推送）；
        标题相似且时间一致 → 合并；标题相似但时间不同，或模型判为安排变更 → 改期；否则新建。
        模型失败时降级为待确认事务，宁滥勿缺。

        Raises:
            DAOError: 数据库读写失败。
        """
        judgement = outcome.judgement
        is_confident_irrelevant = (
            judgement is not None and not judgement.is_relevant and judgement.confidence >= LOW_CONFIDENCE_THRESHOLD
        )
        if is_confident_irrelevant and not candidate.is_direct:
            return UpsertResult(None, UpsertChange.SKIPPED)

        now = now_millis()
        draft = self._build_draft(candidate, outcome, now)
        async with self._session_factory() as session:
            result = await self._merge_or_create(session, candidate, draft, judgement_category(outcome), now)
            await session.commit()
        logger.info("item upsert, change=%s, item_id=%s, urgency=%s", result.change, result.item_id, draft.urgency)
        return result

    async def expire_items(self) -> int:
        """把时间已全部过去的活跃事务标记为已过期。

        Returns:
            过期的事务数。
        """
        now = now_millis()
        async with self._session_factory() as session:
            items = await item_dao.list_expirable(session, now)
            for item in items:
                item.status = ItemStatus.EXPIRED
                item.gmt_modified = now
            await session.commit()
        return len(items)

    def _build_draft(self, candidate: Candidate, outcome: ClassifyOutcome, now: int) -> NoticeItem:
        judgement = outcome.judgement
        masked_text = mask_text(_source_text(candidate, self._tz))
        if judgement is None:
            return NoticeItem(
                title=masked_text[:FALLBACK_TITLE_LENGTH] or "（无文本）",
                summary=masked_text[:MAX_SUMMARY_LENGTH],
                category=ItemCategory.OTHER,
                reason=outcome.failure_reason,
                is_relevant=True,
                is_direct=candidate.is_direct,
                confidence=0.0,
                urgency=Urgency.DIGEST if candidate.is_direct else Urgency.BOARD_ONLY,
                status=ItemStatus.PENDING,
                fingerprint=fingerprint(candidate.text),
                source_text=masked_text,
                group_id=candidate.group_id,
                reschedule_count=0,
                gmt_create=now,
                gmt_modified=now,
            )
        start_at = parse_local_time(judgement.start_time, self._tz)
        deadline_at = parse_local_time(judgement.deadline, self._tz)
        return NoticeItem(
            title=judgement.title,
            summary=judgement.summary,
            category=judgement.category,
            start_at=start_at,
            deadline_at=deadline_at,
            location=judgement.location,
            action_required=judgement.action_required,
            reason=judgement.reason,
            is_relevant=judgement.is_relevant,
            is_direct=candidate.is_direct,
            confidence=judgement.confidence,
            urgency=decide_urgency(
                is_relevant=judgement.is_relevant,
                confidence=judgement.confidence,
                is_at_me=candidate.is_at_me,
                start_at=start_at,
                deadline_at=deadline_at,
                now=now,
            ),
            status=ItemStatus.PENDING,
            fingerprint=fingerprint(candidate.text),
            source_text=masked_text,
            group_id=candidate.group_id,
            reschedule_count=0,
            gmt_create=now,
            gmt_modified=now,
        )

    async def _merge_or_create(
        self, session: AsyncSession, candidate: Candidate, draft: NoticeItem, category: ItemCategory | None, now: int
    ) -> UpsertResult:
        same_text = await item_dao.find_by_fingerprint(session, draft.fingerprint)
        if same_text is not None:
            await self._attach(session, same_text, candidate, now)
            return UpsertResult(same_text.id, UpsertChange.MERGED)

        target = await self._find_similar(session, draft, category, now)
        if target is None:
            await item_dao.insert_item(session, draft)
            await self._attach(session, draft, candidate, now)
            return UpsertResult(draft.id, UpsertChange.CREATED)

        has_new_time = draft.start_at is not None or draft.deadline_at is not None
        is_time_changed = has_new_time and (draft.start_at, draft.deadline_at) != (target.start_at, target.deadline_at)
        await self._attach(session, target, candidate, now)
        if not is_time_changed:
            target.location = target.location or draft.location
            target.action_required = target.action_required or draft.action_required
            target.gmt_modified = now
            return UpsertResult(target.id, UpsertChange.MERGED)
        target.start_at = draft.start_at if draft.start_at is not None else target.start_at
        target.deadline_at = draft.deadline_at if draft.deadline_at is not None else target.deadline_at
        target.location = draft.location or target.location
        target.summary = draft.summary or target.summary
        target.reschedule_count += 1
        target.urgency = draft.urgency if draft.urgency != Urgency.BOARD_ONLY else target.urgency
        target.gmt_modified = now
        return UpsertResult(target.id, UpsertChange.RESCHEDULED)

    async def _find_similar(
        self, session: AsyncSession, draft: NoticeItem, category: ItemCategory | None, now: int
    ) -> NoticeItem | None:
        recent = await item_dao.list_merge_candidates(session, now - MERGE_LOOKBACK_DAYS * MILLIS_PER_DAY)
        is_change = category == ItemCategory.SCHEDULE_CHANGE
        best: NoticeItem | None = None
        best_score = 0.0
        for item in recent:
            if not _is_future_or_untimed(item, now):
                continue
            score = title_similarity(item.title, draft.title)
            threshold = TITLE_SIMILARITY_THRESHOLD
            if is_change and item.group_id == draft.group_id:
                score = max(score, title_containment(item.title, draft.title))
                threshold = RESCHEDULE_SIMILARITY_THRESHOLD
            if score >= threshold and score > best_score:
                best, best_score = item, score
        return best

    async def _attach(self, session: AsyncSession, item: NoticeItem, candidate: Candidate, now: int) -> None:
        discussion_ids = [line.raw_message_id for line in candidate.discussion]
        for raw_id in [*candidate.raw_message_ids, *discussion_ids]:
            await item_dao.add_source(session, item.id, raw_id, now)


def _source_text(candidate: Candidate, tz: ZoneInfo) -> str:
    """事务原文：候选消息，附群内讨论（反馈纠错时作为 few-shot 原文，需要看到讨论才能理解结论）。"""
    if not candidate.discussion:
        return candidate.text
    return f"{candidate.text}{DISCUSSION_SEPARATOR}{render_discussion(candidate.discussion, tz)}"


def judgement_category(outcome: ClassifyOutcome) -> ItemCategory | None:
    """取出判断结果中的类别。"""
    return outcome.judgement.category if outcome.judgement else None
