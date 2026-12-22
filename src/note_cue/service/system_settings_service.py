"""系统设置：系统 SMTP、注册开关、LLBot WebUI 口令。只有 ``system.settings`` 权限能改。

系统 SMTP 的初始值来自环境变量 ``SMTP_*``；看板上保存过之后以库里的值为准。密钥用全局 ``SecretBox`` 加密。
账号类邮件（验证、找回、审批结果）只用系统 SMTP，永远不走用户的出口代理。
"""

import hashlib
import hmac
import logging
from collections.abc import Collection, Mapping
from dataclasses import dataclass

from note_cue.clock import now_millis
from note_cue.config import Settings
from note_cue.consts.llbot_consts import WEBUI_PASSWORD_FINGERPRINT_CONTEXT, WebuiPasswordSlot, WebuiPasswordSource
from note_cue.consts.notify_consts import SmtpSecurity
from note_cue.consts.setting_consts import (
    LLBOT_SETTING_KEYS,
    SETTING_FALSE,
    SETTING_TRUE,
    SYSTEM_SMTP_SETTING_KEYS,
    SecretSource,
    SystemSettingKey,
)
from note_cue.dao import app_setting_dao
from note_cue.dao.database import SessionFactory
from note_cue.manager.llbot_client import StoredWebuiPassword
from note_cue.manager.mailer import SmtpConfig
from note_cue.manager.secret_box import SecretBox
from note_cue.service.user_settings_service import (
    SecretUpdate,
    SmtpSettingsUpdate,
    StoredSettings,
    require_reentry,
)

logger = logging.getLogger(__name__)

DEFAULT_REGISTRATION_OPEN = True
"""没保存过时注册是否开放。注册本身必须有邀请码并经审批，默认开放不等于任何人都能进来。"""
STORED_LLBOT_PASSWORD_KEY = SystemSettingKey.LLBOT_WEBUI_PASSWORD_ENC
LLBOT_REJECTION_KEYS: dict[WebuiPasswordSlot, SystemSettingKey] = {
    WebuiPasswordSlot.STORED: SystemSettingKey.LLBOT_REJECTED_STORED_FINGERPRINT,
    WebuiPasswordSlot.FILE: SystemSettingKey.LLBOT_REJECTED_FILE_FINGERPRINT,
}
"""各来源位置的被拒指纹存在哪个设置项。"""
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


class SystemSettingsService:
    """系统设置服务（单例）。同时实现 ``LlbotClient`` 需要的 ``WebuiPasswordStore`` 协议。"""

    def __init__(self, session_factory: SessionFactory, env: Settings, box: SecretBox) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            env: 环境变量配置；``SMTP_*`` 是系统 SMTP 的初始值，``SESSION_SECRET`` 用于口令指纹。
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

    async def load_llbot_password(self) -> StoredWebuiPassword:
        """库里的 LLBot 管理口令、来历与被拒指纹。

        密文解不开（``SESSION_SECRET`` 换过）时 ``is_unreadable`` 为真、``value`` 为空串；密文原样保留，
        只有用户在看板上重新填写才会覆盖。早期版本没有记录来历的口令按 note-cue 生成处理。
        """
        stored = await self._resolve(LLBOT_SETTING_KEYS)
        plain, origin = stored.secret(STORED_LLBOT_PASSWORD_KEY, "")
        rejected = {slot: value for slot, key in LLBOT_REJECTION_KEYS.items() if (value := stored.text(key, ""))}
        if not plain:
            return StoredWebuiPassword(is_unreadable=origin == SecretSource.UNREADABLE, rejected=rejected)
        marker = stored.text(SystemSettingKey.LLBOT_WEBUI_PASSWORD_ORIGIN, "")
        is_dashboard = marker == WebuiPasswordSource.DASHBOARD
        source = WebuiPasswordSource.DASHBOARD if is_dashboard else WebuiPasswordSource.GENERATED
        return StoredWebuiPassword(value=plain, source=source, rejected=rejected)

    def fingerprint_llbot_password(self, plain: str) -> str:
        """被拒口令的指纹：以会话密钥为键的 HMAC-SHA256。

        不能直接存 SHA-256(口令)——那正是发给 LLBot 的认证凭据；HMAC 没有会话密钥就既不能认证也不能离线比对。
        """
        key = self._env.session_secret.get_secret_value().encode("utf-8")
        message = WEBUI_PASSWORD_FINGERPRINT_CONTEXT + plain.encode("utf-8")
        return hmac.new(key, message, hashlib.sha256).hexdigest()

    async def save_generated_llbot_password(self, plain: str) -> bool:
        """保存 note-cue 生成的口令（LLBot 尚未设置口令时）；库里已有密文（包括解不开的）时不覆盖，返回 False。"""
        async with self._session_factory() as session:
            existing = await app_setting_dao.get_value(session, STORED_LLBOT_PASSWORD_KEY)
        if existing:
            logger.warning("llbot webui password already stored; generated password discarded")
            return False
        await self._save(
            {SystemSettingKey.LLBOT_WEBUI_PASSWORD_ORIGIN: WebuiPasswordSource.GENERATED.value},
            {STORED_LLBOT_PASSWORD_KEY: SecretUpdate(plain)},
        )
        return True

    async def save_llbot_rejections(self, rejected: Mapping[WebuiPasswordSlot, str]) -> None:
        """覆盖保存各来源位置的被拒口令指纹；位置不在映射里表示清除。"""
        await self._save({key: rejected.get(slot, "") for slot, key in LLBOT_REJECTION_KEYS.items()}, {})

    async def update_llbot_password(self, plain: str) -> None:
        """改用用户在看板上填写的 LLBot 管理口令（覆盖库里原有的，包括解不开的密文）。

        用户重新填写就是要求再试一次，所以同时清除库里口令的被拒记录。
        """
        await self._save(
            {
                SystemSettingKey.LLBOT_WEBUI_PASSWORD_ORIGIN: WebuiPasswordSource.DASHBOARD.value,
                SystemSettingKey.LLBOT_REJECTED_STORED_FINGERPRINT: "",
            },
            {STORED_LLBOT_PASSWORD_KEY: SecretUpdate(plain)},
        )

    async def clear_llbot_password(self) -> None:
        """清除看板保存的口令（包括解不开的密文），改用自动读取的口令文件。"""
        await self._save(
            {
                SystemSettingKey.LLBOT_WEBUI_PASSWORD_ORIGIN: "",
                SystemSettingKey.LLBOT_REJECTED_STORED_FINGERPRINT: "",
            },
            {STORED_LLBOT_PASSWORD_KEY: SecretUpdate(should_clear=True)},
        )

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
