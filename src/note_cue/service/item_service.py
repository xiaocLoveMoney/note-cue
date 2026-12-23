"""事务整理：把判断结果写入事务库，处理多群转发去重、补充合并、改期与过期。"""

import hashlib
import logging
import re
import unicodedata
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from difflib import SequenceMatcher
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.clock import day_key, from_local, now_millis
from note_cue.consts.item_consts import (
    ACTIVE_STATUSES,
    FALLBACK_TITLE_LENGTH,
    FINGERPRINT_LENGTH,
    IMMEDIATE_WINDOW_HOURS,
    ITEM_TIME_MAX_DAYS_AFTER_SENT,
    ITEM_TIME_MIN_DAYS_BEFORE_SENT,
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
from note_cue.dao.dialect import begin_write
from note_cue.model.orm import NoticeItem
from note_cue.model.schemas import Candidate
from note_cue.service.aggregate_service import render_discussion
from note_cue.service.classify_service import ClassifyOutcome
from note_cue.service.correction_service import is_future_or_untimed
from note_cue.service.prefilter_service import letters_and_numbers, meaningful_length
from note_cue.service.sanitizer import mask_text

logger = logging.getLogger(__name__)

DISCUSSION_SEPARATOR = "\n--- 群内讨论 ---\n"
UNREADABLE_NOTICE_HINT = "（通知只有图片 / 文件 / 转发，内容需到群里查看原消息）"
_CHINESE_DIGITS = {**{char: value for value, char in enumerate("零一二三四五六七八九")}, "〇": 0, "两": 2}
_CHINESE_UNITS = {"十": 10, "百": 100, "千": 1000}
_CHINESE_NUMERAL = "[零〇一二两三四五六七八九十百千]+"
_ORDINAL_SUFFIX = "[次期周章节届轮批讲课号单元]"
_TITLE_NUMBER_PATTERN = re.compile(
    rf"\d+|(?<=第){_CHINESE_NUMERAL}|{_CHINESE_NUMERAL}(?={_ORDINAL_SUFFIX})",
    re.UNICODE,
)
"""标题里的数字与序号：阿拉伯数字，以及「第三」「三次」这类中文序数里的数字部分。"""

ItemChangeHook = Callable[[AsyncSession, NoticeItem | None, UpsertChange], Awaitable[None]]
"""写入事务后、提交之前的回调：和事务写在同一个数据库事务里（标记消息已处理、排队推送）。"""


@dataclass(frozen=True, slots=True)
class UpsertResult:
    """写入结果。"""

    item_id: int | None
    change: UpsertChange


def fingerprint(text: str) -> str:
    """去掉空白与标点后的文本哈希，用于识别多群转发的同一通知。

    指纹存在库里用来去重，算法不能变；去掉哪些字符见 ``letters_and_numbers``。
    """
    normalized = letters_and_numbers(text).lower()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:FINGERPRINT_LENGTH]


def parse_local_time(value: str | None, tz: ZoneInfo, sent_at: int) -> int | None:
    """解析模型输出的 ``YYYY-MM-DD HH:MM`` 本地时间。

    格式不对，或不在 [消息发出时间 - ``ITEM_TIME_MIN_DAYS_BEFORE_SENT`` 天,
    消息发出时间 + ``ITEM_TIME_MAX_DAYS_AFTER_SENT`` 天] 之内的，一律当作没有时间：
    群里有人诱导模型写出 ``0001-01-01`` 这样的时间时，不让它进库。

    Args:
        value: 模型输出的时间文本。
        tz: 本地时区。
        sent_at: 消息发出时间（毫秒时间戳），作为合理范围的参照。
    """
    if not value:
        return None
    try:
        parsed = from_local(datetime.strptime(value.strip(), LLM_DATETIME_FORMAT), tz)
    except (ValueError, OverflowError):
        return None
    earliest = sent_at - ITEM_TIME_MIN_DAYS_BEFORE_SENT * MILLIS_PER_DAY
    latest = sent_at + ITEM_TIME_MAX_DAYS_AFTER_SENT * MILLIS_PER_DAY
    return parsed if earliest <= parsed <= latest else None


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


def _chinese_to_int(numeral: str) -> int:
    """把「三」「十二」「二十」「一百零五」这类简单中文数字换成整数。"""
    total, current = 0, 0
    for char in numeral:
        if char in _CHINESE_DIGITS:
            current = _CHINESE_DIGITS[char]
            continue
        total += (current or 1) * _CHINESE_UNITS[char]
        current = 0
    return total + current


def title_numbers(title: str) -> tuple[int, ...]:
    """标题里的数字与序号，按出现顺序；全角数字、中文序数都换成整数（「第三次」与「第3次」相同）。"""
    normalized = unicodedata.normalize("NFKC", title)
    numbers: list[int] = []
    for match in _TITLE_NUMBER_PATTERN.finditer(normalized):
        token = match.group()
        numbers.append(int(token) if token.isdecimal() else _chinese_to_int(token))
    return tuple(numbers)


def differs_only_in_numbers(left: str, right: str) -> bool:
    """两个标题去掉数字后几乎一样、而数字不同：多半是同一系列里的不同几次（第 3 次与第 4 次作业），不是同一件事。

    只有一边带数字时不算（如「班会」与「班会改到 12 月 20 日」），交给其他规则判断。
    """
    left_numbers, right_numbers = title_numbers(left), title_numbers(right)
    if not left_numbers or not right_numbers or left_numbers == right_numbers:
        return False
    left_rest = _TITLE_NUMBER_PATTERN.sub("", unicodedata.normalize("NFKC", left))
    right_rest = _TITLE_NUMBER_PATTERN.sub("", unicodedata.normalize("NFKC", right))
    return title_similarity(left_rest, right_rest) >= TITLE_SIMILARITY_THRESHOLD


def is_time_compatible(item: NoticeItem, draft: NoticeItem) -> bool:
    """新判断给出的时间与已有事务不冲突：每个时间要么没给，要么与已有的相同。"""
    pairs = ((draft.start_at, item.start_at), (draft.deadline_at, item.deadline_at))
    return all(new is None or new == old for new, old in pairs)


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


class ItemService:
    """事务整理服务（单例，公开方法第一个参数是 ``user_id``；去重、合并、改期都只在该用户自己的事务里找）。"""

    def __init__(self, session_factory: SessionFactory, tz: ZoneInfo) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            tz: 解析模型输出时间所用的本地时区。
        """
        self._session_factory = session_factory
        self._tz = tz

    async def upsert(
        self,
        user_id: int,
        candidate: Candidate,
        outcome: ClassifyOutcome,
        before_commit: ItemChangeHook | None = None,
    ) -> UpsertResult:
        """把一个候选的判断结果写入该用户的事务库。

        规则：模型高置信度判为无关且非直通 → 跳过；模型判定是在修改某个已有事务 → 直接更新它；
        近期文本指纹相同 → 按时间区分（见 ``_merge_same_text``）；
        标题相似且时间一致 → 合并；标题相似但时间不同，或模型判为安排变更且地点不同 → 改期；
        标题只差数字 / 序号的不算相似；否则新建。
        模型失败时降级为待确认事务，宁滥勿缺。

        Args:
            user_id: 候选所属用户。
            candidate: 候选。
            outcome: 模型判断结果。
            before_commit: 写入后、提交前调用，与事务写入同时提交；跳过时也会调用（事务为 None）。

        Raises:
            DAOError: 数据库读写失败。
        """
        judgement = outcome.judgement
        is_confident_irrelevant = (
            judgement is not None and not judgement.is_relevant and judgement.confidence >= LOW_CONFIDENCE_THRESHOLD
        )
        now = now_millis()
        async with self._session_factory() as session:
            # 查重与合并都是先读后写，读之前就取写锁
            await begin_write(session)
            if is_confident_irrelevant and not candidate.is_direct:
                result = UpsertResult(None, UpsertChange.SKIPPED)
            else:
                draft = self._build_draft(user_id, candidate, outcome, now)
                result = await self._merge_or_create(session, user_id, candidate, draft, outcome, now)
            if before_commit is not None:
                item = await item_dao.get_item(session, user_id, result.item_id) if result.item_id is not None else None
                await before_commit(session, item, result.change)
            await session.commit()
        if result.change == UpsertChange.SKIPPED:
            return result
        logger.info("item upsert, user_id=%s, change=%s, item_id=%s", user_id, result.change, result.item_id)
        return result

    async def expire_items(self, user_id: int) -> int:
        """把该用户时间已全部过去的活跃事务标记为已过期。

        Returns:
            过期的事务数。
        """
        now = now_millis()
        async with self._session_factory() as session:
            expired_count = await item_dao.expire_due(session, user_id, now)
            await session.commit()
        return expired_count

    def _build_draft(self, user_id: int, candidate: Candidate, outcome: ClassifyOutcome, now: int) -> NoticeItem:
        judgement = outcome.judgement
        masked_text = mask_text(_source_text(candidate, self._tz))
        if judgement is None:
            return NoticeItem(
                user_id=user_id,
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
        start_at = parse_local_time(judgement.start_time, self._tz, candidate.first_sent_at)
        deadline_at = parse_local_time(judgement.deadline, self._tz, candidate.first_sent_at)
        urgency = decide_urgency(
            is_relevant=judgement.is_relevant,
            confidence=judgement.confidence,
            is_at_me=candidate.is_at_me,
            start_at=start_at,
            deadline_at=deadline_at,
            now=now,
        )
        summary = judgement.summary
        # @全体 / @我 发的纯图片、文件、转发，模型看不到内容，多半判成无关；至少进每日摘要，提醒去看原消息
        is_unreadable_notice = candidate.is_direct and not meaningful_length(candidate.text)
        if is_unreadable_notice:
            urgency = Urgency.DIGEST if urgency == Urgency.BOARD_ONLY else urgency
            summary = f"{UNREADABLE_NOTICE_HINT}{summary}"[:MAX_SUMMARY_LENGTH]
        return NoticeItem(
            user_id=user_id,
            title=judgement.title,
            summary=summary,
            category=judgement.category,
            start_at=start_at,
            deadline_at=deadline_at,
            location=judgement.location,
            action_required=judgement.action_required,
            reason=judgement.reason,
            is_relevant=judgement.is_relevant,
            is_direct=candidate.is_direct,
            confidence=judgement.confidence,
            urgency=urgency,
            status=ItemStatus.PENDING,
            fingerprint=fingerprint(candidate.text),
            source_text=masked_text,
            group_id=candidate.group_id,
            reschedule_count=0,
            gmt_create=now,
            gmt_modified=now,
        )

    async def _merge_or_create(
        self,
        session: AsyncSession,
        user_id: int,
        candidate: Candidate,
        draft: NoticeItem,
        outcome: ClassifyOutcome,
        now: int,
    ) -> UpsertResult:
        updated = await self._related_target(session, user_id, candidate, outcome)
        if updated is not None:
            return await self._apply(session, user_id, updated, candidate, draft, now, is_explicit_update=True)

        # 只有图片 / 文件 / 转发的消息文本全是占位符：指纹都一样，模型起的标题也都差不多，
        # 不能据此判定是同一条通知，一律单独成为事务
        has_text = meaningful_length(candidate.text) > 0
        if has_text:
            created_after = now - MERGE_LOOKBACK_DAYS * MILLIS_PER_DAY
            same_text = await item_dao.list_by_fingerprint(session, user_id, draft.fingerprint, created_after)
            if same_text:
                return await self._merge_same_text(session, user_id, same_text, candidate, draft, now)

        category = judgement_category(outcome)
        target = await self._find_similar(session, user_id, draft, category, now) if has_text else None
        if target is None:
            return await self._create(session, user_id, candidate, draft, now)
        return await self._apply(session, user_id, target, candidate, draft, now, is_explicit_update=False)

    async def _create(
        self, session: AsyncSession, user_id: int, candidate: Candidate, draft: NoticeItem, now: int
    ) -> UpsertResult:
        await item_dao.insert_item(session, draft)
        await self._attach(session, user_id, draft, candidate, now)
        return UpsertResult(draft.id, UpsertChange.CREATED)

    async def _merge_same_text(
        self,
        session: AsyncSession,
        user_id: int,
        same_text: list[NoticeItem],
        candidate: Candidate,
        draft: NoticeItem,
        now: int,
    ) -> UpsertResult:
        """近期有措辞相同（文本指纹相同）的事务时，按这次模型抽出的时间决定合并、改期还是新建。

        判断依据：
        1. 有任意一条同措辞事务的时间与这次兼容（这次没给时间，或给的与它相同）→ 同一条通知被转发到多个群，
           并入那一条（包括已忽略的，保持「不打扰」），不推送。
        2. 时间不兼容，且最近那条同措辞事务仍是活跃的、来源消息与这次在同一天发出 → 同一天里同一句话，
           这次读出的时间不同，说明之前读错或通知被更正了，按改期更新它并重新通知。
        3. 其余情况（隔天又发了同一句话，如两天都发「明天下午三点开班会」；或最近那条已被忽略）
           → 相对时间指向的是另一天，是另一件事，新建事务。
        """
        compatible = next((item for item in same_text if is_time_compatible(item, draft)), None)
        if compatible is not None:
            await self._attach(session, user_id, compatible, candidate, now)
            return UpsertResult(compatible.id, UpsertChange.MERGED)
        latest = same_text[-1]
        if latest.status in ACTIVE_STATUSES:
            first_sent_at = await item_dao.get_first_source_sent_at(session, user_id, latest.id)
            latest_day = day_key(first_sent_at if first_sent_at is not None else latest.gmt_create, self._tz)
            if latest_day == day_key(candidate.first_sent_at, self._tz):
                return await self._apply(session, user_id, latest, candidate, draft, now, is_explicit_update=False)
        return await self._create(session, user_id, candidate, draft, now)

    @staticmethod
    async def _related_target(
        session: AsyncSession, user_id: int, candidate: Candidate, outcome: ClassifyOutcome
    ) -> NoticeItem | None:
        """模型判定候选是在修改给它看过的那个已有事务时，返回该事务（仍需是活跃状态）。"""
        related, judgement = candidate.related_item, outcome.judgement
        if related is None or judgement is None or not judgement.is_update:
            return None
        target = await item_dao.get_item(session, user_id, related.item_id)
        return target if target is not None and target.status in ACTIVE_STATUSES else None

    async def _apply(
        self,
        session: AsyncSession,
        user_id: int,
        target: NoticeItem,
        candidate: Candidate,
        draft: NoticeItem,
        now: int,
        *,
        is_explicit_update: bool,
    ) -> UpsertResult:
        """把新判断并入已有事务：安排变了算改期，重新通知并变回未读，否则只补全空缺字段。

        Args:
            is_explicit_update: 模型明确判定这是对该事务的修改。此时地点、摘要（如取消）的变化也算变更；
                仅凭标题相似找到的事务只认时间变化，或安排变更类通知里的地点变化，
                以免同一通知在别的群被转述得略有不同就重复通知。
        """
        await item_dao.refresh_locked(session, user_id, target)
        # 新判断没给的时间沿用原值；只有合并后的时间与原来不同才算改期（只重复了原有截止不算）
        new_start_at = draft.start_at if draft.start_at is not None else target.start_at
        new_deadline_at = draft.deadline_at if draft.deadline_at is not None else target.deadline_at
        is_time_changed = (new_start_at, new_deadline_at) != (target.start_at, target.deadline_at)
        is_location_changed = bool(draft.location) and bool(target.location) and draft.location != target.location
        is_summary_changed = bool(draft.summary) and draft.summary != target.summary
        is_change_notice = draft.category == ItemCategory.SCHEDULE_CHANGE
        is_changed = (
            is_time_changed
            or (is_location_changed and (is_explicit_update or is_change_notice))
            or (is_summary_changed and is_explicit_update)
        )
        await self._attach(session, user_id, target, candidate, now)
        target.gmt_modified = now
        if not is_changed:
            target.location = target.location or draft.location
            target.action_required = target.action_required or draft.action_required
            return UpsertResult(target.id, UpsertChange.MERGED)
        # 只给真正变了的那个字段记原定时间，没变的字段不写，页面才不会出现「原时间 → 同一时间」
        if new_start_at != target.start_at:
            target.previous_start_at = target.start_at
        if new_deadline_at != target.deadline_at:
            target.previous_deadline_at = target.deadline_at
        target.start_at = new_start_at
        target.deadline_at = new_deadline_at
        target.location = draft.location or target.location
        target.action_required = draft.action_required or target.action_required
        target.summary = draft.summary or target.summary
        target.reschedule_count += 1
        target.read_at = None
        target.urgency = draft.urgency if draft.urgency != Urgency.BOARD_ONLY else target.urgency
        return UpsertResult(target.id, UpsertChange.RESCHEDULED)

    async def _find_similar(
        self, session: AsyncSession, user_id: int, draft: NoticeItem, category: ItemCategory | None, now: int
    ) -> NoticeItem | None:
        recent = await item_dao.list_merge_candidates(session, user_id, now - MERGE_LOOKBACK_DAYS * MILLIS_PER_DAY)
        is_change = category == ItemCategory.SCHEDULE_CHANGE
        best: NoticeItem | None = None
        best_score = 0.0
        for item in recent:
            if not is_future_or_untimed(item, now) or differs_only_in_numbers(item.title, draft.title):
                continue
            score = title_similarity(item.title, draft.title)
            threshold = TITLE_SIMILARITY_THRESHOLD
            if is_change and item.group_id == draft.group_id:
                score = max(score, title_containment(item.title, draft.title))
                threshold = RESCHEDULE_SIMILARITY_THRESHOLD
            if score >= threshold and score > best_score:
                best, best_score = item, score
        return best

    async def _attach(
        self, session: AsyncSession, user_id: int, item: NoticeItem, candidate: Candidate, now: int
    ) -> None:
        discussion_ids = [line.raw_message_id for line in candidate.discussion]
        await item_dao.add_sources(session, user_id, item.id, [*candidate.raw_message_ids, *discussion_ids], now)


def _source_text(candidate: Candidate, tz: ZoneInfo) -> str:
    """事务原文：候选消息，附群内讨论（反馈纠错时作为 few-shot 原文，需要看到讨论才能理解结论）。"""
    if not candidate.discussion:
        return candidate.text
    return (
        f"{candidate.text}{DISCUSSION_SEPARATOR}{render_discussion(candidate.discussion, candidate.first_sent_at, tz)}"
    )


def judgement_category(outcome: ClassifyOutcome) -> ItemCategory | None:
    """取出判断结果中的类别。"""
    return outcome.judgement.category if outcome.judgement else None
