"""事务前台的系统设置：在公共部分（SMTP、注册开关，见 ``core_system_settings``）之上加槽位不活跃策略与托管开关。"""

import logging
from dataclasses import dataclass

from note_cue.config import Settings
from note_cue.consts.setting_consts import SETTING_FALSE, SETTING_TRUE, SLOT_POLICY_SETTING_KEYS, SystemSettingKey
from note_cue.consts.slot_consts import (
    DEFAULT_HOSTED_SLOTS_ENABLED,
    DEFAULT_SLOT_IDLE_DAYS,
    DEFAULT_SLOT_RECLAIM_DAYS,
    MAX_SLOT_DAYS,
    MIN_SLOT_IDLE_DAYS,
    SLOT_POLICY_OFF,
)
from note_cue.dao.database import SessionFactory
from note_cue.manager.secret_box import SecretBox
from note_cue.service.core_system_settings import CoreSystemSettingsService
from note_cue.service.core_system_settings import SystemSettingsOverview as SystemSettingsOverview
from note_cue.service.errors import InvalidInputError

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class SlotPolicy:
    """槽位不活跃策略；两个天数为 0 都表示关闭对应的一步。

    Attributes:
        idle_days: 多少天既没登录看板、QQ 也没在线就暂停。
        reclaim_days: 暂停多少天后回收。
    """

    idle_days: int
    reclaim_days: int


class SystemSettingsService(CoreSystemSettingsService):
    """事务前台的系统设置服务（单例）。"""

    def __init__(self, session_factory: SessionFactory, settings: Settings, box: SecretBox) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            settings: 系统 SMTP 的初始值与是否节点模式。
            box: 系统级 ``SecretBox``。
        """
        super().__init__(session_factory, settings, box)
        self._is_node_mode = settings.node_mode

    async def is_hosted_slots_enabled(self) -> bool:
        """管理员是否允许用户申请托管槽位，默认关；只反映开关本身，不看是否节点模式。"""
        stored = await self._resolve({SystemSettingKey.HOSTED_SLOTS_ENABLED})
        return stored.flag(SystemSettingKey.HOSTED_SLOTS_ENABLED, DEFAULT_HOSTED_SLOTS_ENABLED)

    async def set_hosted_slots_enabled(self, is_enabled: bool) -> None:
        """打开或关闭托管槽位的申请；已有的槽位不受影响。"""
        await self._save({SystemSettingKey.HOSTED_SLOTS_ENABLED: SETTING_TRUE if is_enabled else SETTING_FALSE}, {})

    async def is_slot_request_open(self) -> bool:
        """用户现在能不能申请槽位：节点模式忽略托管开关，总是可以。"""
        return self._is_node_mode or await self.is_hosted_slots_enabled()

    async def get_slot_policy(self) -> SlotPolicy:
        """槽位不活跃策略。库里的值越界时（例如会话有效期后来调长了）按边界算，并记 WARNING。"""
        stored = await self._resolve(SLOT_POLICY_SETTING_KEYS)
        idle_days = stored.integer(SystemSettingKey.SLOT_IDLE_DAYS, DEFAULT_SLOT_IDLE_DAYS)
        reclaim_days = stored.integer(SystemSettingKey.SLOT_RECLAIM_DAYS, DEFAULT_SLOT_RECLAIM_DAYS)
        policy = SlotPolicy(
            idle_days=idle_days
            if idle_days == SLOT_POLICY_OFF
            else min(max(idle_days, MIN_SLOT_IDLE_DAYS), MAX_SLOT_DAYS),
            reclaim_days=min(max(reclaim_days, SLOT_POLICY_OFF), MAX_SLOT_DAYS),
        )
        if policy != SlotPolicy(idle_days, reclaim_days):
            logger.warning(
                "stored slot policy out of range, idle_days=%d, reclaim_days=%d; using idle_days=%d, reclaim_days=%d",
                idle_days,
                reclaim_days,
                policy.idle_days,
                policy.reclaim_days,
            )
        return policy

    async def set_slot_policy(self, idle_days: int, reclaim_days: int) -> None:
        """保存槽位不活跃策略。

        Args:
            idle_days: 0，或 ``MIN_SLOT_IDLE_DAYS``–``MAX_SLOT_DAYS``。
            reclaim_days: 0–``MAX_SLOT_DAYS``。

        Raises:
            InvalidInputError: 天数越界。
        """
        is_idle_valid = idle_days == SLOT_POLICY_OFF or MIN_SLOT_IDLE_DAYS <= idle_days <= MAX_SLOT_DAYS
        if not is_idle_valid or not SLOT_POLICY_OFF <= reclaim_days <= MAX_SLOT_DAYS:
            raise InvalidInputError("slot policy days out of range")
        await self._save(
            {SystemSettingKey.SLOT_IDLE_DAYS: str(idle_days), SystemSettingKey.SLOT_RECLAIM_DAYS: str(reclaim_days)},
            {},
        )
