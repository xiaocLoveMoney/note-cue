"""看板查询与群分级管理。"""

from dataclasses import dataclass
from zoneinfo import ZoneInfo

from note_cue.clock import day_key, now_millis
from note_cue.consts.group_consts import GroupTier
from note_cue.dao import feedback_dao, group_dao, item_dao, llm_usage_dao, notification_dao, raw_message_dao
from note_cue.dao.database import SessionFactory
from note_cue.dao.item_dao import ItemQuery
from note_cue.dao.llm_usage_dao import UsageSummary
from note_cue.model.orm import Feedback, GroupInfo, NoticeItem, NotificationLog
from note_cue.service.errors import InvalidInputError, ItemNotFoundError


@dataclass(frozen=True, slots=True)
class DashboardStats:
    """看板顶部统计。"""

    status_counts: dict[str, int]
    message_count: int
    usage_today: UsageSummary


@dataclass(frozen=True, slots=True)
class ItemDetail:
    """事务详情：事务本身、来源消息、反馈与推送记录。"""

    item: NoticeItem
    feedbacks: list[Feedback]
    notifications: list[NotificationLog]
    group_names: dict[int, str]
    """群号到群名，来源消息展示用。"""


class DashboardService:
    """看板服务。"""

    def __init__(self, session_factory: SessionFactory, tz: ZoneInfo) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            tz: 本地时区（统计「今天」用）。
        """
        self._session_factory = session_factory
        self._tz = tz

    async def stats(self) -> DashboardStats:
        """统计数据。"""
        async with self._session_factory() as session:
            return DashboardStats(
                status_counts=await item_dao.count_by_status(session),
                message_count=await raw_message_dao.count_messages(session),
                usage_today=await llm_usage_dao.summarize_day(session, day_key(now_millis(), self._tz)),
            )

    async def list_items(self, query: ItemQuery) -> tuple[list[NoticeItem], int]:
        """分页列出事务。"""
        async with self._session_factory() as session:
            return await item_dao.list_page(session, query)

    async def item_detail(self, item_id: int) -> ItemDetail:
        """事务详情。

        Raises:
            ItemNotFoundError: 事务不存在。
        """
        async with self._session_factory() as session:
            item = await item_dao.get_item_with_sources(session, item_id)
            if item is None:
                raise ItemNotFoundError(f"item not found: {item_id}")
            feedbacks = await feedback_dao.list_for_item(session, item_id)
            notifications = await notification_dao.list_for_item(session, item_id)
            groups = await group_dao.list_groups(session)
        return ItemDetail(item, feedbacks, notifications, {group.group_id: group.name for group in groups})

    async def list_groups(self) -> list[GroupInfo]:
        """列出全部群。"""
        async with self._session_factory() as session:
            return await group_dao.list_groups(session)

    async def update_group_tier(self, group_id: int, tier: GroupTier) -> None:
        """修改群分级（配置文件中列出的群在重启后会恢复为配置值）。

        Raises:
            InvalidInputError: 群不存在。
        """
        async with self._session_factory() as session:
            group = await group_dao.get_group(session, group_id)
            if group is None:
                raise InvalidInputError(f"group not found: {group_id}")
            group.tier = tier
            group.gmt_modified = now_millis()
            await session.commit()
