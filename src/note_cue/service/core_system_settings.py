"""系统设置的公共部分：系统 SMTP 与注册开关，事务前台与管理后台共用。只有 ``system.settings`` 权限能改。

系统 SMTP 的初始值来自环境变量 ``SMTP_*``；页面上保存过之后以库里的值为准。密钥用全局 ``SecretBox`` 加密。
账号类邮件（验证、找回、审批结果）只用系统 SMTP，永远不走用户的出口代理。
"""

import logging
from collections.abc import Collection
from dataclasses import dataclass

from note_cue.clock import now_millis
from note_cue.config_base import WebSettings
from note_cue.consts.notify_consts import SmtpSecurity
from note_cue.consts.setting_consts import (
    SETTING_FALSE,
    SETTING_TRUE,
    SYSTEM_SMTP_SETTING_KEYS,
    SecretSource,
    SystemSettingKey,
)
from note_cue.dao import app_setting_dao
from note_cue.dao.database import SessionFactory
from note_cue.manager.mailer import SmtpConfig
from note_cue.manager.secret_box import SecretBox
from note_cue.service.setting_values import SecretUpdate, SmtpSettingsUpdate, StoredSettings, require_reentry

logger = logging.getLogger(__name__)

DEFAULT_REGISTRATION_OPEN = True
"""没保存过时注册是否开放。注册本身必须有邀请码并经审批，默认开放不等于任何人都能进来。"""
SYSTEM_PAGE_SETTING_KEYS = SYSTEM_SMTP_SETTING_KEYS | {SystemSettingKey.REGISTRATION_OPEN}


@dataclass(frozen=True, slots=True)
class SystemSettingsOverview:
    """管理端「系统设置」页的展示数据，密钥只给来源。"""

    smtp_host: str
    smtp_port: int
    smtp_security: SmtpSecurity
    smtp_user: str
    smtp_auth_code_origin: SecretSource
    mail_from_name: str
    is_smtp_ready: bool
    is_registration_open: bool


class CoreSystemSettingsService:
    """系统设置服务的公共部分（单例）：SMTP 与注册开关。各应用自己的设置项由子类用 ``_resolve`` / ``_save`` 加。"""

    def __init__(self, session_factory: SessionFactory, env: WebSettings, box: SecretBox) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            env: 环境变量配置；``SMTP_*`` 是系统 SMTP 的初始值。
            box: 全局 ``SecretBox``。
        """
        self._session_factory = session_factory
        self._env = env
        self._box = box

    async def _resolve(self, keys: Collection[str]) -> StoredSettings:
        async with self._session_factory() as session:
            stored = await app_setting_dao.list_values(session, keys)
        return StoredSettings(stored, self._box)

    def _smtp_port(self, stored: StoredSettings) -> int:
        return stored.integer(SystemSettingKey.SYSTEM_SMTP_PORT, self._env.smtp_port)

    def _smtp_security(self, stored: StoredSettings) -> SmtpSecurity:
        return stored.choice(SystemSettingKey.SYSTEM_SMTP_SECURITY, SmtpSecurity, self._env.smtp_security)

    def _smtp_code(self, stored: StoredSettings) -> tuple[str, SecretSource]:
        return stored.secret(SystemSettingKey.SYSTEM_SMTP_AUTH_CODE, self._env.smtp_password.get_secret_value())

    def _smtp_config(self, stored: StoredSettings) -> SmtpConfig | None:
        host = stored.text(SystemSettingKey.SYSTEM_SMTP_HOST, self._env.smtp_host)
        user = stored.text(SystemSettingKey.SYSTEM_SMTP_USER, self._env.smtp_user)
        if not host or not user:
            return None
        code, _ = self._smtp_code(stored)
        from_name = stored.text(SystemSettingKey.SYSTEM_MAIL_FROM_NAME, "")
        return SmtpConfig(host, self._smtp_port(stored), user, code, self._smtp_security(stored), from_name)

    async def get_smtp_config(self) -> SmtpConfig | None:
        """系统 SMTP；主机或发件账号为空时返回 None（此时不发账号邮件）。"""
        return self._smtp_config(await self._resolve(SYSTEM_SMTP_SETTING_KEYS))

    async def is_registration_open(self) -> bool:
        """注册是否开放；为假时注册页显示「暂未开放注册」。"""
        stored = await self._resolve({SystemSettingKey.REGISTRATION_OPEN})
        return stored.flag(SystemSettingKey.REGISTRATION_OPEN, DEFAULT_REGISTRATION_OPEN)

    async def overview(self) -> SystemSettingsOverview:
        """系统设置页展示数据，不含密钥明文。"""
        stored = await self._resolve(SYSTEM_PAGE_SETTING_KEYS)
        _, code_origin = self._smtp_code(stored)
        return SystemSettingsOverview(
            smtp_host=stored.text(SystemSettingKey.SYSTEM_SMTP_HOST, self._env.smtp_host),
            smtp_port=self._smtp_port(stored),
            smtp_security=self._smtp_security(stored),
            smtp_user=stored.text(SystemSettingKey.SYSTEM_SMTP_USER, self._env.smtp_user),
            smtp_auth_code_origin=code_origin,
            mail_from_name=stored.text(SystemSettingKey.SYSTEM_MAIL_FROM_NAME, ""),
            is_smtp_ready=self._smtp_config(stored) is not None,
            is_registration_open=stored.flag(SystemSettingKey.REGISTRATION_OPEN, DEFAULT_REGISTRATION_OPEN),
        )

    async def update_smtp_settings(self, update: SmtpSettingsUpdate, mail_from_name: str) -> None:
        """保存系统 SMTP（系统地址由管理员填写，不做内网限制）。

        Args:
            update: SMTP 字段（已由 Web 层校验格式）。
            mail_from_name: 发件人显示名，空串表示不带显示名。

        Raises:
            SecretReentryRequiredError: 主机、端口变了或加密方式降为明文，而授权码留空。
        """
        stored = await self._resolve(SYSTEM_SMTP_SETTING_KEYS)
        current_code, _ = self._smtp_code(stored)
        current_host = stored.text(SystemSettingKey.SYSTEM_SMTP_HOST, self._env.smtp_host)
        current_security = self._smtp_security(stored)
        is_downgraded = update.security == SmtpSecurity.PLAIN and current_security != SmtpSecurity.PLAIN
        is_moved = update.host.lower() != current_host.lower() or update.port != self._smtp_port(stored)
        require_reentry(is_moved or is_downgraded, current_code, update.password)
        values = {
            SystemSettingKey.SYSTEM_SMTP_HOST: update.host,
            SystemSettingKey.SYSTEM_SMTP_PORT: str(update.port),
            SystemSettingKey.SYSTEM_SMTP_SECURITY: update.security.value,
            SystemSettingKey.SYSTEM_SMTP_USER: update.user,
            SystemSettingKey.SYSTEM_MAIL_FROM_NAME: mail_from_name,
        }
        await self._save(values, {SystemSettingKey.SYSTEM_SMTP_AUTH_CODE: update.password})

    async def set_registration_open(self, is_open: bool) -> None:
        """开放或关闭注册。"""
        await self._save({SystemSettingKey.REGISTRATION_OPEN: SETTING_TRUE if is_open else SETTING_FALSE}, {})

    async def _save(self, values: dict[str, str], secrets: dict[str, SecretUpdate]) -> None:
        now = now_millis()
        changed_secrets: list[str] = []
        async with self._session_factory() as session:
            for key, value in values.items():
                await app_setting_dao.upsert_value(session, key, value, now)
            for key, secret in secrets.items():
                if secret.should_clear:
                    await app_setting_dao.upsert_value(session, key, "", now)
                elif secret.value:
                    await app_setting_dao.upsert_value(session, key, self._box.encrypt(secret.value), now)
                else:
                    continue
                changed_secrets.append(key)
            await session.commit()
        # 只记录改了哪些项，不记录任何值
        logger.info(
            "system settings updated, keys=%s, secrets_changed=%s", [str(key) for key in values], changed_secrets
        )
