"""看板可修改的运行设置：模型、邮件、Bark。

每个设置项的生效值：看板上保存过的值优先，否则用环境变量（``.env``）里的初始值。
密钥类设置项加密后入库，读取时解密；页面只显示来源，不显示内容。
"""

import logging
import secrets
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from note_cue.clock import now_millis
from note_cue.config import Settings
from note_cue.consts.llbot_consts import WEBUI_PASSWORD_BYTES
from note_cue.consts.notify_consts import MAIL_LOG_LIMIT, NotifyChannel, SmtpSecurity
from note_cue.consts.setting_consts import SETTING_FALSE, SETTING_TRUE, SecretSource, SettingKey
from note_cue.dao import app_setting_dao, notification_dao
from note_cue.dao.database import SessionFactory
from note_cue.manager.llm_client import LlmConfig
from note_cue.manager.notifier import BarkConfig, SmtpConfig
from note_cue.manager.secret_box import SecretBox, SecretDecryptError
from note_cue.model.orm import NotificationLog

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class MailSettings:
    """邮件收件设置。"""

    mail_to: str
    is_enabled: bool


@dataclass(frozen=True, slots=True)
class SecretUpdate:
    """密钥类字段的修改。

    ``should_clear`` 为真则清空，之后也不再回退到环境变量；否则 ``value`` 非空时替换，为空时保持不变。
    """

    value: str = ""
    should_clear: bool = False


@dataclass(frozen=True, slots=True)
class LlmSettingsUpdate:
    """模型设置的修改（已由 Web 层校验）。"""

    base_url: str
    model: str
    daily_budget_usd: Decimal
    api_key: SecretUpdate


@dataclass(frozen=True, slots=True)
class SmtpSettingsUpdate:
    """SMTP 设置的修改（已由 Web 层校验）。主机为空表示不发邮件。"""

    host: str
    port: int
    security: SmtpSecurity
    user: str
    password: SecretUpdate


@dataclass(frozen=True, slots=True)
class BarkSettingsUpdate:
    """Bark 设置的修改（已由 Web 层校验）。"""

    server: str
    device_key: SecretUpdate


@dataclass(frozen=True, slots=True)
class SettingsOverview:
    """设置页展示用的数据：普通字段给生效值，密钥字段只给来源。"""

    llm_base_url: str
    llm_model: str
    llm_daily_budget_usd: Decimal
    llm_api_key_source: SecretSource
    smtp_host: str
    smtp_port: int
    smtp_security: SmtpSecurity
    smtp_user: str
    smtp_auth_code_origin: SecretSource
    is_smtp_ready: bool
    mail: MailSettings
    bark_server: str
    bark_key_source: SecretSource


class _ResolvedSettings:
    """一次读库得到的全部设置项，按「看板优先、环境变量兜底」解析。"""

    def __init__(self, stored: dict[str, str], env: Settings, box: SecretBox) -> None:
        self._stored = stored
        self._env = env
        self._box = box

    def text(self, key: SettingKey, default: str) -> str:
        return self._stored.get(key, default)

    def secret(self, key: SettingKey, default: str) -> tuple[str, SecretSource]:
        if key not in self._stored:
            return (default, SecretSource.ENV) if default else ("", SecretSource.UNSET)
        token = self._stored[key]
        if not token:
            return "", SecretSource.UNSET
        try:
            return self._box.decrypt(token), SecretSource.DASHBOARD
        except SecretDecryptError:
            logger.warning("stored secret cannot be decrypted, key=%s; re-enter it on the settings page", key)
            return "", SecretSource.UNREADABLE

    def port(self) -> int:
        value = self._stored.get(SettingKey.SMTP_PORT)
        if value is None:
            return self._env.smtp_port
        try:
            return int(value)
        except ValueError:
            logger.warning("invalid stored smtp port, falling back to environment value")
            return self._env.smtp_port

    def security(self) -> SmtpSecurity:
        value = self._stored.get(SettingKey.SMTP_SECURITY)
        if value is None:
            return self._env.smtp_security
        try:
            return SmtpSecurity(value)
        except ValueError:
            logger.warning("invalid stored smtp security, falling back to environment value")
            return self._env.smtp_security

    def budget(self) -> Decimal:
        value = self._stored.get(SettingKey.LLM_DAILY_BUDGET_USD)
        if value is None:
            return self._env.llm_daily_budget_usd
        try:
            return Decimal(value)
        except InvalidOperation:
            logger.warning("invalid stored llm budget, falling back to environment value")
            return self._env.llm_daily_budget_usd

    def mail(self) -> MailSettings:
        return MailSettings(
            mail_to=self.text(SettingKey.MAIL_TO, self._env.mail_to),
            is_enabled=self._stored.get(SettingKey.MAIL_ENABLED) != SETTING_FALSE,
        )


class SettingsService:
    """运行设置服务。读取方法每次都查库，看板上的修改无需重启即生效。"""

    def __init__(self, session_factory: SessionFactory, env: Settings, box: SecretBox) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            env: 环境变量配置，作为各设置项的初始值。
            box: 密钥加解密器。
        """
        self._session_factory = session_factory
        self._env = env
        self._box = box

    async def _resolve(self) -> _ResolvedSettings:
        async with self._session_factory() as session:
            stored = await app_setting_dao.list_values(session)
        return _ResolvedSettings(stored, self._env, self._box)

    async def get_llm_config(self) -> LlmConfig:
        """当前模型配置；API Key 可能为空串（未配置）。"""
        resolved = await self._resolve()
        api_key, _ = resolved.secret(SettingKey.LLM_API_KEY, self._env.deepseek_api_key.get_secret_value())
        return LlmConfig(
            api_key=api_key,
            base_url=resolved.text(SettingKey.LLM_BASE_URL, self._env.deepseek_base_url),
            model=resolved.text(SettingKey.LLM_MODEL, self._env.deepseek_model),
        )

    async def get_daily_budget(self) -> Decimal:
        """当前每日模型费用上限（美元）。"""
        return (await self._resolve()).budget()

    async def get_smtp_config(self) -> SmtpConfig | None:
        """当前 SMTP 配置；主机或发件账号为空时返回 None。"""
        return self._smtp_config(await self._resolve())

    def _smtp_config(self, resolved: _ResolvedSettings) -> SmtpConfig | None:
        host = resolved.text(SettingKey.SMTP_HOST, self._env.smtp_host)
        user = resolved.text(SettingKey.SMTP_USER, self._env.smtp_user)
        if not host or not user:
            return None
        password, _ = resolved.secret(SettingKey.SMTP_PASSWORD, self._env.smtp_password.get_secret_value())
        return SmtpConfig(host=host, port=resolved.port(), user=user, password=password, security=resolved.security())

    async def get_bark_config(self) -> BarkConfig | None:
        """当前 Bark 配置；未配置设备 key 时返回 None。"""
        resolved = await self._resolve()
        device_key, _ = resolved.secret(SettingKey.BARK_KEY, self._env.bark_key.get_secret_value())
        if not device_key:
            return None
        return BarkConfig(server=resolved.text(SettingKey.BARK_SERVER, self._env.bark_server), device_key=device_key)

    async def get_mail_settings(self) -> MailSettings:
        """当前邮件收件设置。"""
        return (await self._resolve()).mail()

    async def current_recipient(self) -> str | None:
        """当前应发往的收件地址；未配置或已关闭时返回 None。"""
        mail = await self.get_mail_settings()
        if not mail.is_enabled or not mail.mail_to:
            return None
        return mail.mail_to

    async def overview(self) -> SettingsOverview:
        """设置页展示数据，不含任何密钥明文。"""
        resolved = await self._resolve()
        env = self._env
        _, llm_key_source = resolved.secret(SettingKey.LLM_API_KEY, env.deepseek_api_key.get_secret_value())
        _, smtp_auth_code_origin = resolved.secret(SettingKey.SMTP_PASSWORD, env.smtp_password.get_secret_value())
        _, bark_key_source = resolved.secret(SettingKey.BARK_KEY, env.bark_key.get_secret_value())
        return SettingsOverview(
            llm_base_url=resolved.text(SettingKey.LLM_BASE_URL, env.deepseek_base_url),
            llm_model=resolved.text(SettingKey.LLM_MODEL, env.deepseek_model),
            llm_daily_budget_usd=resolved.budget(),
            llm_api_key_source=llm_key_source,
            smtp_host=resolved.text(SettingKey.SMTP_HOST, env.smtp_host),
            smtp_port=resolved.port(),
            smtp_security=resolved.security(),
            smtp_user=resolved.text(SettingKey.SMTP_USER, env.smtp_user),
            smtp_auth_code_origin=smtp_auth_code_origin,
            is_smtp_ready=self._smtp_config(resolved) is not None,
            mail=resolved.mail(),
            bark_server=resolved.text(SettingKey.BARK_SERVER, env.bark_server),
            bark_key_source=bark_key_source,
        )

    async def update_mail_settings(self, mail_to: str, is_enabled: bool) -> None:
        """保存收件设置。

        Args:
            mail_to: 已由 Web 层校验过格式的收件地址，空串表示清空。
            is_enabled: 是否发送邮件。
        """
        await self._save(
            {SettingKey.MAIL_TO: mail_to, SettingKey.MAIL_ENABLED: SETTING_TRUE if is_enabled else SETTING_FALSE},
            {},
        )

    async def update_llm_settings(self, update: LlmSettingsUpdate) -> None:
        """保存模型设置。"""
        values = {
            SettingKey.LLM_BASE_URL: update.base_url,
            SettingKey.LLM_MODEL: update.model,
            SettingKey.LLM_DAILY_BUDGET_USD: str(update.daily_budget_usd),
        }
        await self._save(values, {SettingKey.LLM_API_KEY: update.api_key})

    async def update_smtp_settings(self, update: SmtpSettingsUpdate) -> None:
        """保存 SMTP 设置。"""
        values = {
            SettingKey.SMTP_HOST: update.host,
            SettingKey.SMTP_PORT: str(update.port),
            SettingKey.SMTP_SECURITY: update.security.value,
            SettingKey.SMTP_USER: update.user,
        }
        await self._save(values, {SettingKey.SMTP_PASSWORD: update.password})

    async def get_mail_template(self) -> str:
        """看板上保存的 HTML 邮件模板；空串表示使用默认模板。"""
        return (await self._resolve()).text(SettingKey.MAIL_HTML_TEMPLATE, "")

    async def update_mail_template(self, source: str) -> None:
        """保存 HTML 邮件模板（调用方已校验能渲染），空串表示恢复默认。"""
        await self._save({SettingKey.MAIL_HTML_TEMPLATE: source}, {})

    async def get_llbot_password(self) -> str:
        """note-cue 保管的 LLBot WebUI 口令；尚未生成时随机生成并加密入库。"""
        resolved = await self._resolve()
        password, _ = resolved.secret(SettingKey.LLBOT_WEBUI_PASSWORD, "")
        if password:
            return password
        password = secrets.token_urlsafe(WEBUI_PASSWORD_BYTES)
        await self._save({}, {SettingKey.LLBOT_WEBUI_PASSWORD: SecretUpdate(password)})
        return password

    async def update_llbot_password(self, password: str) -> None:
        """改用用户在看板上填写的 LLBot WebUI 口令（LLBot 此前已被设置过其他口令时使用）。"""
        await self._save({}, {SettingKey.LLBOT_WEBUI_PASSWORD: SecretUpdate(password)})

    async def update_bark_settings(self, update: BarkSettingsUpdate) -> None:
        """保存 Bark 设置。"""
        await self._save({SettingKey.BARK_SERVER: update.server}, {SettingKey.BARK_KEY: update.device_key})

    async def _save(self, values: dict[SettingKey, str], secrets: dict[SettingKey, SecretUpdate]) -> None:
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
        logger.info("settings updated, keys=%s, secrets_changed=%s", [str(key) for key in values], changed_secrets)

    async def list_recent_mail_logs(self) -> list[NotificationLog]:
        """最近的邮件发送记录，新的在前。"""
        async with self._session_factory() as session:
            return await notification_dao.list_recent_by_channel(session, NotifyChannel.EMAIL, MAIL_LOG_LIMIT)
