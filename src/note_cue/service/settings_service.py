"""看板可修改的运行设置：邮件收件地址与开关。"""

import logging
from dataclasses import dataclass

from note_cue.clock import now_millis
from note_cue.consts.notify_consts import MAIL_LOG_LIMIT, NotifyChannel
from note_cue.consts.setting_consts import SETTING_FALSE, SETTING_TRUE, SettingKey
from note_cue.dao import app_setting_dao, notification_dao
from note_cue.dao.database import SessionFactory
from note_cue.model.orm import NotificationLog

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class MailSettings:
    """邮件设置。"""

    mail_to: str
    is_enabled: bool


class SettingsService:
    """运行设置服务。数据库里没有保存过时，收件地址回退到环境变量 ``MAIL_TO``。"""

    def __init__(self, session_factory: SessionFactory, default_mail_to: str) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            default_mail_to: 环境变量里的初始收件地址。
        """
        self._session_factory = session_factory
        self._default_mail_to = default_mail_to

    async def get_mail_settings(self) -> MailSettings:
        """当前邮件设置。"""
        async with self._session_factory() as session:
            mail_to = await app_setting_dao.get_value(session, SettingKey.MAIL_TO)
            enabled = await app_setting_dao.get_value(session, SettingKey.MAIL_ENABLED)
        return MailSettings(
            mail_to=self._default_mail_to if mail_to is None else mail_to,
            is_enabled=enabled != SETTING_FALSE,
        )

    async def update_mail_settings(self, mail_to: str, is_enabled: bool) -> None:
        """保存邮件设置。

        Args:
            mail_to: 已由 Web 层校验过格式的收件地址，空串表示清空。
            is_enabled: 是否发送邮件。
        """
        now = now_millis()
        async with self._session_factory() as session:
            await app_setting_dao.upsert_value(session, SettingKey.MAIL_TO, mail_to, now)
            await app_setting_dao.upsert_value(
                session, SettingKey.MAIL_ENABLED, SETTING_TRUE if is_enabled else SETTING_FALSE, now
            )
            await session.commit()
        logger.info("mail settings updated, has_recipient=%s, enabled=%s", bool(mail_to), is_enabled)

    async def current_recipient(self) -> str | None:
        """当前应发往的收件地址；未配置或已关闭时返回 None。"""
        settings = await self.get_mail_settings()
        if not settings.is_enabled or not settings.mail_to:
            return None
        return settings.mail_to

    async def list_recent_mail_logs(self) -> list[NotificationLog]:
        """最近的邮件发送记录，新的在前。"""
        async with self._session_factory() as session:
            return await notification_dao.list_recent_by_channel(session, NotifyChannel.EMAIL, MAIL_LOG_LIMIT)
