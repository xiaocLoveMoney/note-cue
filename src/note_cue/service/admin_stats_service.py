"""管理端统计：只出元数据（群数、消息数、事务数、当日模型调用与费用、QQ 槽位状态），不出任何内容。

跨用户查询走 ``admin_stats_dao``；调用方（管理端路由）已经过 ``user.view_meta`` 校验，这里再校验一次操作者。
"""

from collections.abc import Collection
from dataclasses import dataclass
from zoneinfo import ZoneInfo

from note_cue.clock import day_key, now_millis
from note_cue.consts.auth_consts import Permission
from note_cue.consts.slot_consts import SlotState
from note_cue.dao import admin_stats_dao
from note_cue.dao.database import SessionFactory
from note_cue.service.slot_service import SlotService, UserSlotMeta
from note_cue.service.tenant_runtime import TenantRegistry
from note_cue.service.user_admin_service import AdminActor, load_actor


@dataclass(frozen=True, slots=True)
class UserStats:
    """某个用户的统计数。"""

    group_count: int = 0
    message_count: int = 0
    item_count: int = 0
    llm_calls_today: int = 0
    llm_cost_today_micro_usd: int = 0


@dataclass(frozen=True, slots=True)
class UserSlotStatus:
    """某个用户的 QQ 槽位元数据（硬约束 25：不含 QQ 号、代理地址等）。"""

    has_slot: bool = False
    slot_id: int | None = None
    state: SlotState | None = None
    has_fault: bool = False
    is_qq_online: bool = False
    qq_last_online_at: int | None = None


class AdminStatsService:
    """管理端统计服务（单例）。"""

    def __init__(
        self, session_factory: SessionFactory, tz: ZoneInfo, slots: SlotService, registry: TenantRegistry
    ) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            tz: 时区，决定「当日」模型调用按哪一天统计（与记账时的 ``day_key`` 一致）。
            slots: 取用户的槽位元数据。
            registry: 取 QQ 是否在线。
        """
        self._session_factory = session_factory
        self._tz = tz
        self._slots = slots
        self._registry = registry

    async def stats_for_users(self, actor: AdminActor, user_ids: Collection[int]) -> dict[int, UserStats]:
        """按用户汇总计数；没有任何数据的用户得到全零。

        Raises:
            AdminForbiddenError: 操作者没有 ``user.view_meta``。
        """
        await load_actor(self._session_factory, actor.id, Permission.USER_VIEW_META)
        ids = sorted(set(user_ids))
        if not ids:
            return {}
        today = day_key(now_millis(), self._tz)
        async with self._session_factory() as session:
            groups = await admin_stats_dao.count_groups_by_user(session, ids)
            messages = await admin_stats_dao.count_messages_by_user(session, ids)
            items = await admin_stats_dao.count_items_by_user(session, ids)
            usage = await admin_stats_dao.usage_by_user(session, ids, today)
        stats: dict[int, UserStats] = {}
        for user_id in ids:
            daily = usage.get(user_id)
            stats[user_id] = UserStats(
                group_count=groups.get(user_id, 0),
                message_count=messages.get(user_id, 0),
                item_count=items.get(user_id, 0),
                llm_calls_today=daily.calls if daily else 0,
                llm_cost_today_micro_usd=daily.cost_micro_usd if daily else 0,
            )
        return stats

    async def slots_for_users(self, actor: AdminActor, user_ids: Collection[int]) -> dict[int, UserSlotStatus]:
        """按用户给出 QQ 槽位状态；没有槽位的用户 ``has_slot`` 为假。

        Raises:
            AdminForbiddenError: 操作者没有 ``user.view_meta``。
        """
        await load_actor(self._session_factory, actor.id, Permission.USER_VIEW_META)
        ids = sorted(set(user_ids))
        meta = await self._slots.slot_meta(ids)
        return {user_id: self._slot_status(user_id, meta.get(user_id, UserSlotMeta())) for user_id in ids}

    def _slot_status(self, user_id: int, meta: UserSlotMeta) -> UserSlotStatus:
        return UserSlotStatus(
            has_slot=meta.has_slot,
            slot_id=meta.slot_id,
            state=meta.state,
            has_fault=meta.fault is not None,
            is_qq_online=self._registry.is_online(user_id),
            qq_last_online_at=meta.qq_last_online_at,
        )
