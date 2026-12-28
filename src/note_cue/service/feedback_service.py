"""人工反馈：更新事务状态与字段，并沉淀为 few-shot 样例。"""

import logging
from dataclasses import dataclass
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.clock import now_millis, to_local
from note_cue.consts.item_consts import FeedbackVerdict
from note_cue.consts.time_consts import LLM_DATETIME_FORMAT
from note_cue.dao import feedback_dao, item_dao
from note_cue.dao.database import SessionFactory, write_session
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

    async def submit(
        self, user_id: int, item_id: int, verdict: FeedbackVerdict, correction: ItemCorrection | None = None
    ) -> bool:
        """该用户对自己的事务提交反馈：相关 → 已确认（已过期的保持已过期，只记为相关）；无关 → 已忽略
        （之后相同文本的转发不再推送）；纠正 → 改字段并确认（已完成的保持已完成）。三种都取消延后。
        对已忽略、已完成的事务记相关就是「恢复」，改回已确认。

        手动新建的与学习平台的事务照常记反馈，但没有群消息原文，不进 few-shot（见 ``feedback_dao.list_recent``）。

        状态写入用带条件的 UPDATE，与反馈记录在同一事务里提交，并发提交时最终状态与最后一条反馈一致。
        状态没有变化（如对已确认事务再点确认）时不写重复反馈。

        Returns:
            是否记了这条反馈；False 表示状态没有变化，未记录。

        Raises:
            ItemNotFoundError: 事务不存在或不属于该用户（两者不区分，都不写任何东西）。
            ValueError: verdict 为纠正但未提供 correction，或 verdict 不受支持。
            DAOError: 数据库读写失败。
        """
        if verdict == FeedbackVerdict.CORRECTED and correction is None:
            raise ValueError("correction is required for corrected verdict")
        now = now_millis()
        async with write_session(self._session_factory) as session:
            # 先锁住这条事务再做带条件的 UPDATE：PostgreSQL 上并发的反馈依次执行，「状态没变」的判断能看到
            # 前一条已提交的反馈（见 item_dao.lock_item）
            if not await item_dao.lock_item(session, user_id, item_id):
                raise ItemNotFoundError(f"item not found: {item_id}")
            is_updated = await self._apply(session, user_id, item_id, verdict, correction, now)
            # 先写后读：样例里的内容就是这次写入后的状态
            item = await item_dao.get_item(session, user_id, item_id)
            if item is None:
                raise ItemNotFoundError(f"item not found: {item_id}")
            if not is_updated:
                logger.info(
                    "feedback skipped, state unchanged, user_id=%d, item_id=%d, verdict=%s", user_id, item_id, verdict
                )
                return False
            feedback = Feedback(
                user_id=user_id,
                item_id=item.id,
                verdict=verdict,
                source_text=item.source_text,
                expected=expected_output(item, self._tz),
                gmt_create=now,
            )
            await feedback_dao.insert_feedback(session, feedback)
        logger.info("feedback submitted, user_id=%d, item_id=%d, verdict=%s", user_id, item_id, verdict)
        return True

    @staticmethod
    async def _apply(
        session: AsyncSession,
        user_id: int,
        item_id: int,
        verdict: FeedbackVerdict,
        correction: ItemCorrection | None,
        now: int,
    ) -> bool:
        match verdict:
            case FeedbackVerdict.IRRELEVANT:
                return await item_dao.mark_relevance(session, user_id, item_id, is_relevant=False, now=now)
            case FeedbackVerdict.RELEVANT:
                return await item_dao.mark_relevance(session, user_id, item_id, is_relevant=True, now=now)
            case FeedbackVerdict.CORRECTED if correction is not None:
                return await item_dao.apply_correction(
                    session,
                    user_id,
                    item_id,
                    title=correction.title,
                    start_at=correction.start_at,
                    deadline_at=correction.deadline_at,
                    location=correction.location,
                    action_required=correction.action_required,
                    now=now,
                )
            case _:
                raise ValueError(f"unsupported verdict: {verdict}")
