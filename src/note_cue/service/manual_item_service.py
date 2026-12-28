"""手动新建事务：用户自己写下的事，没有来源群与来源消息，建好就是已确认、已读。"""

import logging
from dataclasses import dataclass

from note_cue.clock import now_millis
from note_cue.consts.compose_consts import MANUAL_CONFIDENCE, MANUAL_FINGERPRINT
from note_cue.consts.item_consts import ItemCategory, ItemOrigin, ItemStatus, Urgency
from note_cue.dao import item_dao
from note_cue.dao.database import SessionFactory
from note_cue.model.orm import NoticeItem

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ManualItemDraft:
    """要新建的事务（已由 Web 层校验）；时间为毫秒时间戳，None 表示没有。"""

    title: str
    category: ItemCategory
    urgency: Urgency
    start_at: int | None
    deadline_at: int | None
    location: str | None
    action_required: str | None
    summary: str


class ManualItemService:
    """手动新建事务的服务（单例）。"""

    def __init__(self, session_factory: SessionFactory) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
        """
        self._session_factory = session_factory

    async def create(self, user_id: int, draft: ManualItemDraft) -> int:
        """在该用户名下新建一条事务，不排队任何推送；日历、ICS 与临近提醒照常按时间取到它。

        Args:
            user_id: 事务归属的用户。
            draft: 事务内容。

        Returns:
            新事务的 id。

        Raises:
            DAOError: 写入失败。
        """
        now = now_millis()
        item = NoticeItem(
            user_id=user_id,
            title=draft.title,
            summary=draft.summary,
            category=draft.category,
            start_at=draft.start_at,
            deadline_at=draft.deadline_at,
            location=draft.location,
            action_required=draft.action_required,
            is_relevant=True,
            confidence=MANUAL_CONFIDENCE,
            urgency=draft.urgency,
            status=ItemStatus.CONFIRMED,
            fingerprint=MANUAL_FINGERPRINT,
            origin=ItemOrigin.MANUAL,
            group_id=None,
            read_at=now,
            gmt_create=now,
            gmt_modified=now,
        )
        async with self._session_factory() as session:
            item_id = (await item_dao.insert_item(session, item)).id
            await session.commit()
        logger.info("manual item created, user_id=%d, item_id=%d", user_id, item_id)
        return item_id
