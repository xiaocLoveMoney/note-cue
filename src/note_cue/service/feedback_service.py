"""人工反馈：更新事务状态与字段，并沉淀为 few-shot 样例。"""

import logging
from dataclasses import dataclass
from typing import Any
from zoneinfo import ZoneInfo

from note_cue.clock import now_millis, to_local
from note_cue.consts.item_consts import FeedbackVerdict, ItemStatus
from note_cue.consts.time_consts import LLM_DATETIME_FORMAT
from note_cue.dao import feedback_dao, item_dao
from note_cue.dao.database import SessionFactory
from note_cue.model.orm import Feedback, NoticeItem
from note_cue.service.errors import ItemNotFoundError

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ItemCorrection:
    """人工纠正的字段（已由 Web 层校验）；时间为毫秒时间戳，None 表示清空。"""

    title: str
    start_at: int | None
    deadline_at: int | None
    location: str | None
    action_required: str | None


def _format_time(value: int | None, tz: ZoneInfo) -> str | None:
    return to_local(value, tz).strftime(LLM_DATETIME_FORMAT) if value is not None else None


def expected_output(item: NoticeItem, tz: ZoneInfo) -> dict[str, Any]:
    """把纠正后的事务转为模型应输出的 JSON（few-shot 的「正确输出」）。"""
    return {
        "is_relevant": item.is_relevant,
        "category": item.category,
        "title": item.title,
        "start_time": _format_time(item.start_at, tz),
        "deadline": _format_time(item.deadline_at, tz),
        "location": item.location,
        "action_required": item.action_required,
    }


class FeedbackService:
    """反馈服务。"""

    def __init__(self, session_factory: SessionFactory, tz: ZoneInfo) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            tz: 本地时区。
        """
        self._session_factory = session_factory
        self._tz = tz

    async def submit(self, item_id: int, verdict: FeedbackVerdict, correction: ItemCorrection | None = None) -> None:
        """提交反馈：相关 → 已确认；无关 → 已忽略（之后相同文本的转发不再推送）；纠正 → 改字段并确认。

        Raises:
            ItemNotFoundError: 事务不存在。
            ValueError: verdict 为纠正但未提供 correction。
            DAOError: 数据库读写失败。
        """
        if verdict == FeedbackVerdict.CORRECTED and correction is None:
            raise ValueError("correction is required for corrected verdict")
        now = now_millis()
        async with self._session_factory() as session:
            item = await item_dao.get_item(session, item_id)
            if item is None:
                raise ItemNotFoundError(f"item not found: {item_id}")
            self._apply(item, verdict, correction)
            item.gmt_modified = now
            feedback = Feedback(
                item_id=item.id,
                verdict=verdict,
                source_text=item.source_text,
                expected=expected_output(item, self._tz),
                gmt_create=now,
            )
            await feedback_dao.insert_feedback(session, feedback)
            await session.commit()
        logger.info("feedback submitted, item_id=%d, verdict=%s", item_id, verdict)

    @staticmethod
    def _apply(item: NoticeItem, verdict: FeedbackVerdict, correction: ItemCorrection | None) -> None:
        match verdict:
            case FeedbackVerdict.IRRELEVANT:
                item.status = ItemStatus.IGNORED
                item.is_relevant = False
            case FeedbackVerdict.RELEVANT:
                item.status = ItemStatus.CONFIRMED
                item.is_relevant = True
            case FeedbackVerdict.CORRECTED if correction is not None:
                item.status = ItemStatus.CONFIRMED
                item.is_relevant = True
                item.title = correction.title
                item.start_at = correction.start_at
                item.deadline_at = correction.deadline_at
                item.location = correction.location
                item.action_required = correction.action_required
            case _:
                raise ValueError(f"unsupported verdict: {verdict}")
