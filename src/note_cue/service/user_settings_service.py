"""按用户的看板设置：模型、邮件、Bark、个人 SMTP、外观、邮件模板、出口代理、日历订阅 token。

生效值：该用户在看板上保存过的值优先；没保存过时，owner 回落到环境变量（``.env``）里的初始值，
其他用户回落到内置默认值、密钥为空（环境变量里的个人配置只对 owner 生效）。
密钥类设置项用 ``SecretBox.for_user(user_id)`` 加密后入库；页面只显示来源，不显示内容。
用户可填的服务地址保存前过 ``EgressPolicy``（owner 不受内网限制）。
"""

import logging
from collections.abc import Collection
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import TYPE_CHECKING, TypeVar
from urllib.parse import urlsplit

from note_cue.clock import now_millis
from note_cue.config import Settings
from note_cue.consts.auth_consts import CALENDAR_TOKEN_BYTES, Role
from note_cue.consts.egress_consts import INVALID_PROXY_MASK, EgressDenyReason
from note_cue.consts.llm_consts import DEFAULT_DAILY_BUDGET_USD, DEFAULT_LLM_BASE_URL, DEFAULT_LLM_MODEL
from note_cue.consts.notify_consts import (
    DEFAULT_BARK_SERVER,
    DEFAULT_SMTP_PORT,
    MAIL_LOG_LIMIT,
    NotifyChannel,
    SmtpSecurity,
)
from note_cue.consts.setting_consts import (
    BARK_SETTING_KEYS,
    LLM_SETTING_KEYS,
    MAIL_SETTING_KEYS,
    SETTING_FALSE,
    SETTING_TRUE,
    SMTP_SETTING_KEYS,
    UI_SETTING_KEYS,
    SecretSource,
    UserSettingKey,
)
from note_cue.consts.web_consts import DEFAULT_HOME_PAGE, DEFAULT_UI_LAYOUT, HomePage, UiLayout
from note_cue.dao import app_setting_dao, notification_dao, qq_slot_dao, user_dao, user_setting_dao
from note_cue.dao.database import SessionFactory
from note_cue.manager.egress import (
    EgressDeniedError,
    EgressPolicy,
    EgressProfile,
    InvalidProxyError,
    mask_proxy_url,
    parse_proxy_url,
)
from note_cue.manager.egress_sidecar import check_sidecar_compatible
from note_cue.manager.llm_client import LlmConfig
from note_cue.manager.mailer import MailRoute, SmtpConfig
from note_cue.manager.notifier import BarkConfig
from note_cue.manager.password_hasher import new_token, token_digest
from note_cue.manager.secret_box import SecretBox, SecretDecryptError
from note_cue.model.orm import NotificationLog
from note_cue.service.errors import InvalidInputError

if TYPE_CHECKING:
    from note_cue.service.slot_egress_service import ProxyChangeListener
    from note_cue.service.system_settings_service import SystemSettingsService

logger = logging.getLogger(__name__)

PAGE_SETTING_KEYS = frozenset(UserSettingKey)
"""设置页一次读出的设置项。"""
GROUPS_PAGE_SETTING_KEYS = UI_SETTING_KEYS | {UserSettingKey.LLM_DAILY_BUDGET_USD}
EnumT = TypeVar("EnumT", bound=StrEnum)


class SecretReentryRequiredError(InvalidInputError):
    """服务地址变了而密钥栏留空：旧密钥不能跟着发往新地址，需要重新填写。"""


def origin_of(url: str) -> tuple[str, str]:
    """地址的协议与主机端口部分；同源换路径不算换地址。"""
    parts = urlsplit(url)
    return parts.scheme.lower(), parts.netloc.lower()


def require_reentry(is_endpoint_changed: bool, current_secret: str, update: "SecretUpdate") -> None:
    """地址变了、原来有密钥、这次既没填新密钥也没勾选清除时拒绝保存。

    Raises:
        SecretReentryRequiredError: 需要重新填写密钥。
    """
    if is_endpoint_changed and current_secret and not update.value and not update.should_clear:
        raise SecretReentryRequiredError("endpoint changed, secret must be re-entered")


@dataclass(frozen=True, slots=True)
class MailSettings:
    """邮件收件设置。"""

    mail_to: str
    is_enabled: bool


@dataclass(frozen=True, slots=True)
class UiPreferences:
    """看板外观偏好。主题与强调色只影响浏览器显示，存在浏览器本地，不在这里。"""

    layout: UiLayout = DEFAULT_UI_LAYOUT
    default_home: HomePage = DEFAULT_HOME_PAGE
    is_calendar_showing_ignored: bool = False
    """日历页是否也显示已忽略的事务。"""


@dataclass(frozen=True, slots=True)
class SecretUpdate:
    """密钥类字段的修改。

    ``should_clear`` 为真则清空，之后也不再回退到环境变量；否则 ``value`` 非空时替换，为空时保持不变。
    """

    value: str = ""
    should_clear: bool = False


KeyEdit = SecretUpdate
"""``SecretUpdate`` 的短别名，仅用于字段注解（避免被提交前的密钥扫描误判）。"""


@dataclass(frozen=True, slots=True)
class LlmSettingsUpdate:
    """模型设置的修改（已由 Web 层校验格式）。"""

    base_url: str
    model: str
    daily_budget_usd: Decimal
    api_key: KeyEdit


@dataclass(frozen=True, slots=True)
class SmtpSettingsUpdate:
    """SMTP 设置的修改（已由 Web 层校验格式）。主机为空表示不用这套 SMTP。"""

    host: str
    port: int
    security: SmtpSecurity
    user: str
    password: KeyEdit


@dataclass(frozen=True, slots=True)
class BarkSettingsUpdate:
    """Bark 设置的修改（已由 Web 层校验格式）。"""

    server: str
    device_key: KeyEdit


@dataclass(frozen=True, slots=True)
class SettingsOverview:
    """设置页展示用的数据：普通字段给生效值，密钥字段只给来源。

    ``smtp_*`` 是该用户的个人 SMTP；``is_smtp_ready`` 表示个人 SMTP 是否完整（不完整时发信用系统 SMTP）。
    """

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
    is_system_smtp_ready: bool
    mail: MailSettings
    bark_server: str
    bark_key_source: SecretSource
    ui: UiPreferences
    mail_template: str
    """看板上保存的 HTML 邮件模板；空串表示使用默认模板。"""
    proxy_masked: str
    """脱敏后的出口代理（``协议://主机:端口``），空串表示未配置。"""
    is_trusted: bool
    """是否 owner：服务地址不受内网限制，环境变量里的个人配置对其生效。"""
    has_calendar_token: bool = False
    """是否已生成日历订阅 token（明文不保存，只在重置那次显示）。"""


@dataclass(frozen=True, slots=True)
class GroupsPageSettings:
    """群分级页要用的设置：外观偏好与每日模型预算，一次读出。"""

    ui: UiPreferences
    daily_budget_usd: Decimal


@dataclass(frozen=True, slots=True)
class _UserDefaults:
    """没保存过时的回落值：初始 owner（部署者本人）取环境变量，其他用户取内置默认值、密钥为空。"""

    llm_key: str
    llm_base_url: str
    llm_model: str
    llm_daily_budget_usd: Decimal
    bark_key: str
    bark_server: str
    mail_to: str


MAIL_ROUTE_SETTING_KEYS = SMTP_SETTING_KEYS | MAIL_SETTING_KEYS
"""决定提醒邮件去向要读的设置项。"""
NON_OWNER_DEFAULTS = _UserDefaults(
    "", DEFAULT_LLM_BASE_URL, DEFAULT_LLM_MODEL, DEFAULT_DAILY_BUDGET_USD, "", DEFAULT_BARK_SERVER, ""
)


class StoredSettings:
    """一次读库得到的设置项；取值时给出回落值。系统设置与个人设置共用。"""

    def __init__(self, stored: dict[str, str], box: SecretBox) -> None:
        """
        Args:
            stored: 键到库里原值的映射（密钥是密文）。
            box: 解密用的 ``SecretBox``（个人设置用 ``for_user`` 派生的）。
        """
        self._stored = stored
        self._box = box

    def text(self, key: str, default: str) -> str:
        """普通设置项的生效值；没保存过时用 ``default``。"""
        return self._stored.get(key, default)

    def flag(self, key: str, default: bool) -> bool:
        """布尔设置项；没保存过时用 ``default``。"""
        value = self._stored.get(key)
        return default if value is None else value == SETTING_TRUE

    def secret(self, key: str, default: str) -> tuple[str, SecretSource]:
        """密钥类设置项的明文与来源；库里的密文解不开时按未设置处理并记警告。"""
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

    def integer(self, key: str, default: int) -> int:
        """整数设置项；库里的值无效时回落 ``default``。"""
        value = self._stored.get(key)
        if value is None:
            return default
        try:
            return int(value)
        except ValueError:
            logger.warning("invalid stored integer setting, key=%s, falling back", key)
            return default

    def decimal(self, key: str, default: Decimal) -> Decimal:
        """小数设置项；库里的值无效时回落 ``default``。"""
        value = self._stored.get(key)
        if value is None:
            return default
        try:
            return Decimal(value)
        except InvalidOperation:
            logger.warning("invalid stored decimal setting, key=%s, falling back", key)
            return default

    def choice(self, key: str, enum_type: type[EnumT], default: EnumT) -> EnumT:
        """枚举设置项；库里的值无效时回落 ``default``。"""
        value = self._stored.get(key)
        if value is None:
            return default
        try:
            return enum_type(value)
        except ValueError:
            logger.warning("invalid stored enum setting, key=%s, falling back", key)
            return default


class _UserResolved:
    """某个用户的一次读库结果，按「看板优先、回落值兜底」解析。"""

    def __init__(
        self,
        stored: StoredSettings,
        defaults: _UserDefaults,
        is_trusted: bool,
        *,
        has_calendar_token: bool,
        verified_email: str = "",
    ) -> None:
        self.stored = stored
        self.defaults = defaults
        self.is_trusted = is_trusted
        self.has_calendar_token = has_calendar_token
        self.verified_email = verified_email
        """已验证的注册邮箱；没验证过为空串。走系统 SMTP 时只发到它。"""

    def llm(self) -> LlmConfig:
        key, _ = self.stored.secret(UserSettingKey.LLM_KEY, self.defaults.llm_key)
        url = self.stored.text(UserSettingKey.LLM_BASE_URL, self.defaults.llm_base_url)
        return LlmConfig(key, url, self.stored.text(UserSettingKey.LLM_MODEL, self.defaults.llm_model))

    def budget(self) -> Decimal:
        return self.stored.decimal(UserSettingKey.LLM_DAILY_BUDGET_USD, self.defaults.llm_daily_budget_usd)

    def smtp_port(self) -> int:
        return self.stored.integer(UserSettingKey.SMTP_PORT, DEFAULT_SMTP_PORT)

    def smtp_security(self) -> SmtpSecurity:
        return self.stored.choice(UserSettingKey.SMTP_SECURITY, SmtpSecurity, SmtpSecurity.SSL)

    def personal_smtp(self) -> SmtpConfig | None:
        """个人 SMTP 完整（主机、账号、授权码都有）才返回，否则发信改用系统 SMTP。"""
        host = self.stored.text(UserSettingKey.SMTP_HOST, "")
        user = self.stored.text(UserSettingKey.SMTP_USER, "")
        code, _ = self.stored.secret(UserSettingKey.SMTP_AUTH_CODE, "")
        if not host or not user or not code:
            return None
        return SmtpConfig(host, self.smtp_port(), user, code, self.smtp_security())

    def bark_server(self) -> str:
        return self.stored.text(UserSettingKey.BARK_SERVER, self.defaults.bark_server)

    def ui(self) -> UiPreferences:
        return UiPreferences(
            layout=self.stored.choice(UserSettingKey.UI_LAYOUT, UiLayout, DEFAULT_UI_LAYOUT),
            default_home=self.stored.choice(UserSettingKey.UI_DEFAULT_HOME, HomePage, DEFAULT_HOME_PAGE),
            is_calendar_showing_ignored=self.stored.flag(UserSettingKey.CALENDAR_SHOW_IGNORED, False),
        )

    def mail(self) -> MailSettings:
        return MailSettings(
            mail_to=self.stored.text(UserSettingKey.MAIL_TO, self.defaults.mail_to),
            is_enabled=self.stored.flag(UserSettingKey.MAIL_ENABLED, True),
        )

    def proxy_url(self) -> str:
        """代理地址明文，没配为空串。密文解不开时报错：当作没配会让请求改走直连。"""
        plain, source = self.stored.secret(UserSettingKey.PROXY_URL, "")
        if source == SecretSource.UNREADABLE:
            raise InvalidProxyError()
        return plain

    def proxy_masked(self) -> str:
        try:
            return mask_proxy_url(self.proxy_url())
        except InvalidProxyError:
            return INVALID_PROXY_MASK


class UserSettingsService:
    """按用户的设置服务（单例）。读取方法每次查库，修改无需重启即生效。"""

    def __init__(
        self,
        session_factory: SessionFactory,
        env: Settings,
        box: SecretBox,
        system_settings: "SystemSettingsService",
        egress_policy: EgressPolicy,
    ) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            env: 环境变量配置；其中的个人项只作为初始 owner（``app_setting.initial_owner_id``）的回落值。
            box: 全局 ``SecretBox``，按用户加解密时用 ``box.for_user(user_id)``。
            system_settings: 系统设置，个人 SMTP 不完整时回落系统 SMTP。
            egress_policy: 出站地址校验。
        """
        self._session_factory = session_factory
        self._env = env
        self._box = box
        self._system_settings = system_settings
        self._egress = egress_policy
        self._proxy_listeners: list[ProxyChangeListener] = []

    def add_proxy_listener(self, listener: "ProxyChangeListener") -> None:
        """登记代理变化的监听器：``update_proxy`` / ``clear_proxy`` 提交之后按登记顺序调用。"""
        self._proxy_listeners.append(listener)

    def _operator_defaults(self) -> _UserDefaults:
        env = self._env
        return _UserDefaults(
            env.deepseek_api_key.get_secret_value(),
            env.deepseek_base_url,
            env.deepseek_model,
            env.llm_daily_budget_usd,
            env.bark_key.get_secret_value(),
            env.bark_server,
            env.mail_to,
        )

    async def _resolve(self, user_id: int, keys: Collection[str]) -> _UserResolved:
        """读出该用户的指定设置项与是否 owner。调用方只能取 ``keys`` 里的项。"""
        async with self._session_factory() as session:
            user = await user_dao.get_user(session, user_id)
            stored = await user_setting_dao.list_values(session, user_id, keys)
            initial_owner_id = await app_setting_dao.get_initial_owner_id(session)
        is_owner = user is not None and user.role == Role.OWNER
        # 环境变量里的个人项是部署者本人的：只给初始 owner，不跟着 owner 角色转让
        is_operator = user is not None and user.id == initial_owner_id
        defaults = self._operator_defaults() if is_operator else NON_OWNER_DEFAULTS
        has_calendar_token = user is not None and bool(user.calendar_token_hash)
        verified_email = user.email if user is not None and user.is_email_verified else ""
        box = self._box.for_user(user_id)
        return _UserResolved(
            StoredSettings(stored, box),
            defaults,
            is_owner,
            has_calendar_token=has_calendar_token,
            verified_email=verified_email,
        )

    async def is_trusted(self, user_id: int) -> bool:
        """该用户是否 owner（服务地址不受内网限制）。"""
        async with self._session_factory() as session:
            user = await user_dao.get_user(session, user_id)
        return user is not None and user.role == Role.OWNER

    async def get_llm_config(self, user_id: int) -> LlmConfig:
        """该用户当前的模型配置；API Key 可能为空串（未配置）。"""
        return (await self._resolve(user_id, LLM_SETTING_KEYS)).llm()

    async def get_daily_budget(self, user_id: int) -> Decimal:
        """该用户的每日模型费用上限（美元）。"""
        return (await self._resolve(user_id, {UserSettingKey.LLM_DAILY_BUDGET_USD})).budget()

    async def get_smtp_config(self, user_id: int) -> SmtpConfig | None:
        """事务提醒发信用的 SMTP：个人 SMTP 完整就用它，否则用系统 SMTP；都没有返回 None。"""
        personal = (await self._resolve(user_id, SMTP_SETTING_KEYS)).personal_smtp()
        return personal or await self._system_settings.get_smtp_config()

    async def get_mail_route(self, user_id: int) -> MailRoute | None:
        """事务提醒邮件怎么发：

        - 个人 SMTP 完整：用它，发到自己填的收件地址；非 owner 的主机每次发信前重新解析并校验，按校验通过的 IP
          连接（防 DNS 重绑定，TLS 仍按原主机名校验证书）；
        - 否则用系统 SMTP，收件地址固定为该账号已验证的注册邮箱（不能借站点邮箱给任意地址发信）。owner 例外，
          仍发到自己填的收件地址：系统 SMTP 本来就由 owner 配置，借它发信没有越权；单用户部署里 owner 的注册邮箱
          是 ``OWNER_EMAIL``，没有走过验证流程，按「只发已验证邮箱」处理会让部署者收不到提醒；
        - 提醒邮件关闭、没有可用的收件地址或两种 SMTP 都没有时返回 None。

        Raises:
            EgressDeniedError: 个人 SMTP 主机现在解析到受限网段或解析失败。
        """
        resolved = await self._resolve(user_id, MAIL_ROUTE_SETTING_KEYS)
        mail = resolved.mail()
        if not mail.is_enabled:
            return None
        personal = resolved.personal_smtp()
        if personal is not None:
            if not mail.mail_to:
                return None
            address = await self._egress.resolve_allowed(personal.host, personal.port, is_trusted=resolved.is_trusted)
            pinned = replace(personal, connect_address="" if resolved.is_trusted else address)
            return MailRoute(pinned, mail.mail_to, is_system=False)
        system = await self._system_settings.get_smtp_config()
        recipient = (mail.mail_to or resolved.verified_email) if resolved.is_trusted else resolved.verified_email
        if system is None or not recipient:
            return None
        return MailRoute(system, recipient, is_system=True)

    async def get_bark_config(self, user_id: int) -> BarkConfig | None:
        """该用户的 Bark 配置；未配置设备 key 时返回 None。"""
        resolved = await self._resolve(user_id, BARK_SETTING_KEYS)
        device_key, _ = resolved.stored.secret(UserSettingKey.BARK_KEY, resolved.defaults.bark_key)
        if not device_key:
            return None
        return BarkConfig(resolved.bark_server(), device_key)

    async def get_mail_settings(self, user_id: int) -> MailSettings:
        """该用户的邮件收件设置。"""
        return (await self._resolve(user_id, MAIL_SETTING_KEYS)).mail()

    async def current_recipient(self, user_id: int) -> str | None:
        """该用户当前应发往的收件地址；未配置或已关闭时返回 None。"""
        mail = await self.get_mail_settings(user_id)
        if not mail.is_enabled or not mail.mail_to:
            return None
        return mail.mail_to

    async def overview(self, user_id: int) -> SettingsOverview:
        """设置页展示数据（一次查询读出），不含任何密钥明文。"""
        resolved = await self._resolve(user_id, PAGE_SETTING_KEYS)
        stored, defaults = resolved.stored, resolved.defaults
        _, llm_key_source = stored.secret(UserSettingKey.LLM_KEY, defaults.llm_key)
        _, smtp_auth_code_origin = stored.secret(UserSettingKey.SMTP_AUTH_CODE, "")
        _, bark_key_source = stored.secret(UserSettingKey.BARK_KEY, defaults.bark_key)
        llm = resolved.llm()
        return SettingsOverview(
            llm_base_url=llm.base_url,
            llm_model=llm.model,
            llm_daily_budget_usd=resolved.budget(),
            llm_api_key_source=llm_key_source,
            smtp_host=stored.text(UserSettingKey.SMTP_HOST, ""),
            smtp_port=resolved.smtp_port(),
            smtp_security=resolved.smtp_security(),
            smtp_user=stored.text(UserSettingKey.SMTP_USER, ""),
            smtp_auth_code_origin=smtp_auth_code_origin,
            is_smtp_ready=resolved.personal_smtp() is not None,
            is_system_smtp_ready=await self._system_settings.get_smtp_config() is not None,
            mail=resolved.mail(),
            bark_server=resolved.bark_server(),
            bark_key_source=bark_key_source,
            ui=resolved.ui(),
            mail_template=stored.text(UserSettingKey.MAIL_HTML_TEMPLATE, ""),
            proxy_masked=resolved.proxy_masked(),
            is_trusted=resolved.is_trusted,
            has_calendar_token=resolved.has_calendar_token,
        )

    async def get_groups_page_settings(self, user_id: int) -> GroupsPageSettings:
        """群分级页要用的外观偏好与每日预算，一次查询读出。"""
        resolved = await self._resolve(user_id, GROUPS_PAGE_SETTING_KEYS)
        return GroupsPageSettings(ui=resolved.ui(), daily_budget_usd=resolved.budget())

    async def update_mail_settings(self, user_id: int, mail_to: str, is_enabled: bool) -> None:
        """保存收件设置。

        Args:
            user_id: 当前用户。
            mail_to: 已由 Web 层校验过格式的收件地址，空串表示清空。
            is_enabled: 是否发送邮件。
        """
        flag = SETTING_TRUE if is_enabled else SETTING_FALSE
        await self._save(user_id, {UserSettingKey.MAIL_TO: mail_to, UserSettingKey.MAIL_ENABLED: flag}, {})

    async def get_ui_preferences(self, user_id: int) -> UiPreferences:
        """该用户的外观偏好；没保存过或存的值无效时用默认值。"""
        return (await self._resolve(user_id, UI_SETTING_KEYS)).ui()

    async def update_ui_preferences(self, user_id: int, preferences: UiPreferences) -> None:
        """保存外观偏好（已由 Web 层校验为合法枚举值）。"""
        is_showing = preferences.is_calendar_showing_ignored
        values = {
            UserSettingKey.UI_LAYOUT: preferences.layout.value,
            UserSettingKey.UI_DEFAULT_HOME: preferences.default_home.value,
            UserSettingKey.CALENDAR_SHOW_IGNORED: SETTING_TRUE if is_showing else SETTING_FALSE,
        }
        await self._save(user_id, values, {})

    async def update_llm_settings(self, user_id: int, update: LlmSettingsUpdate) -> None:
        """保存模型设置。

        Raises:
            EgressDeniedError: 非 owner 把接口地址填成内网等受限地址。
            SecretReentryRequiredError: 接口地址换了源而 API Key 留空（旧 Key 不能跟着发往新地址）。
        """
        current = await self._resolve(user_id, LLM_SETTING_KEYS)
        await self._egress.check_url(update.base_url, is_trusted=current.is_trusted)
        config = current.llm()
        require_reentry(origin_of(config.base_url) != origin_of(update.base_url), config.api_key, update.api_key)
        values = {
            UserSettingKey.LLM_BASE_URL: update.base_url,
            UserSettingKey.LLM_MODEL: update.model,
            UserSettingKey.LLM_DAILY_BUDGET_USD: str(update.daily_budget_usd),
        }
        await self._save(user_id, values, {UserSettingKey.LLM_KEY: update.api_key})

    async def update_smtp_settings(self, user_id: int, update: SmtpSettingsUpdate) -> None:
        """保存个人 SMTP 设置（主机为空表示改用系统 SMTP）。

        Raises:
            EgressDeniedError: 非 owner 把主机填成内网等受限地址。
            SecretReentryRequiredError: 主机、端口变了或加密方式降为明文，而授权码留空。
        """
        current = await self._resolve(user_id, SMTP_SETTING_KEYS)
        if update.host:
            await self._egress.check_host(update.host, update.port, is_trusted=current.is_trusted)
        current_code, _ = current.stored.secret(UserSettingKey.SMTP_AUTH_CODE, "")
        current_host = current.stored.text(UserSettingKey.SMTP_HOST, "")
        is_downgraded = update.security == SmtpSecurity.PLAIN and current.smtp_security() != SmtpSecurity.PLAIN
        is_moved = update.host.lower() != current_host.lower() or update.port != current.smtp_port()
        require_reentry(is_moved or is_downgraded, current_code, update.password)
        values = {
            UserSettingKey.SMTP_HOST: update.host,
            UserSettingKey.SMTP_PORT: str(update.port),
            UserSettingKey.SMTP_SECURITY: update.security.value,
            UserSettingKey.SMTP_USER: update.user,
        }
        await self._save(user_id, values, {UserSettingKey.SMTP_AUTH_CODE: update.password})

    async def update_bark_settings(self, user_id: int, update: BarkSettingsUpdate) -> None:
        """保存 Bark 设置。

        Raises:
            EgressDeniedError: 非 owner 把服务地址填成内网等受限地址。
            SecretReentryRequiredError: 服务地址换了源而设备 key 留空。
        """
        current = await self._resolve(user_id, BARK_SETTING_KEYS)
        await self._egress.check_url(update.server, is_trusted=current.is_trusted)
        current_key, _ = current.stored.secret(UserSettingKey.BARK_KEY, current.defaults.bark_key)
        is_moved = origin_of(current.bark_server()) != origin_of(update.server)
        require_reentry(is_moved, current_key, update.device_key)
        await self._save(
            user_id, {UserSettingKey.BARK_SERVER: update.server}, {UserSettingKey.BARK_KEY: update.device_key}
        )

    async def get_mail_template(self, user_id: int) -> str:
        """该用户保存的 HTML 邮件模板；空串表示使用默认模板。"""
        resolved = await self._resolve(user_id, {UserSettingKey.MAIL_HTML_TEMPLATE})
        return resolved.stored.text(UserSettingKey.MAIL_HTML_TEMPLATE, "")

    async def update_mail_template(self, user_id: int, source: str) -> None:
        """保存 HTML 邮件模板（调用方已校验能渲染），空串表示恢复默认。"""
        await self._save(user_id, {UserSettingKey.MAIL_HTML_TEMPLATE: source}, {})

    async def get_proxy_masked(self, user_id: int) -> str:
        """脱敏后的出口代理；未配置为空串。"""
        return (await self._resolve(user_id, {UserSettingKey.PROXY_URL})).proxy_masked()

    async def update_proxy(self, user_id: int, raw: str) -> str:
        """保存出口代理（整条地址加密存），再通知监听器同步到槽位。

        同步失败不影响保存，由监听器标记待同步，页面据此提示。

        Args:
            user_id: 当前用户。
            raw: 用户填写的代理地址，可带账号口令。

        Returns:
            脱敏后的地址，供页面提示。

        Raises:
            InvalidProxyError: 协议、端口等语法不合法。
            SidecarConfigError: 用户有槽位或在排队，而槽位的出口用不了这个地址；``str(e)`` 可直接展示。
            EgressDeniedError: 非 owner 的代理主机指向受限网段。
        """
        config = parse_proxy_url(raw)
        if await self._needs_sidecar_compatible(user_id):
            check_sidecar_compatible(config)
        await self._egress.check_proxy(config, is_trusted=await self.is_trusted(user_id))
        await self._save(user_id, {}, {UserSettingKey.PROXY_URL: SecretUpdate(raw.strip())})
        logger.info("proxy updated, user_id=%s, proxy=%s", user_id, config.masked)
        await self._notify_proxy_changed(user_id)
        return config.masked

    async def clear_proxy(self, user_id: int) -> None:
        """清除出口代理，之后该用户的请求直连；同步到槽位的规则同 ``update_proxy``。"""
        await self._save(user_id, {}, {UserSettingKey.PROXY_URL: SecretUpdate(should_clear=True)})
        await self._notify_proxy_changed(user_id)

    async def _needs_sidecar_compatible(self, user_id: int) -> bool:
        async with self._session_factory() as session:
            if await qq_slot_dao.get_by_user(session, user_id) is not None:
                return True
            return await qq_slot_dao.queue_position(session, user_id) is not None

    async def _notify_proxy_changed(self, user_id: int) -> None:
        for listener in self._proxy_listeners:
            try:
                await listener.on_proxy_changed(user_id)
            except Exception:
                # 设置已经保存，监听器自己善后；这里不能让页面以为没保存
                logger.exception("proxy listener failed, user_id=%s", user_id)

    async def get_egress_profile(self, user_id: int) -> EgressProfile:
        """``UserHttpClients`` 的提供者：该用户解密后的代理地址与是否 owner。

        Raises:
            InvalidProxyError: 配了代理但密文解不开（例如换过 ``SESSION_SECRET``）；不能当作没配而直连。
        """
        resolved = await self._resolve(user_id, {UserSettingKey.PROXY_URL})
        return EgressProfile(resolved.proxy_url(), resolved.is_trusted)

    async def get_allowed_proxy(self, user_id: int) -> EgressProfile:
        """取要写给槽位的代理设置，写之前再校验一次代理主机；没配代理时地址为空串。

        主机名暂时解析不了不算拒绝：边车自己解析，解析不了或解析到受限网段都会断网。

        Raises:
            InvalidProxyError: 配了代理但读不出来。
            EgressDeniedError: 非 owner 的代理主机指向受限网段。
        """
        profile = await self.get_egress_profile(user_id)
        if profile.proxy_url:
            try:
                await self._egress.check_proxy(parse_proxy_url(profile.proxy_url), is_trusted=profile.is_trusted)
            except EgressDeniedError as e:
                if e.reason != EgressDenyReason.RESOLVE:
                    raise
                logger.warning("proxy host cannot be resolved now, user_id=%s", user_id)
        return profile

    async def reset_calendar_token(self, user_id: int) -> str:
        """生成新的日历订阅 token，旧订阅地址立即失效。库里只存摘要。

        Returns:
            token 明文，只在这一次返回给页面，之后无法再取回。

        Raises:
            InvalidInputError: 账号不存在（会话里的用户已被删除）。
        """
        token = new_token(CALENDAR_TOKEN_BYTES)
        async with self._session_factory() as session:
            is_updated = await user_dao.set_calendar_token_hash(session, user_id, token_digest(token), now_millis())
            if not is_updated:
                raise InvalidInputError("user not found")
            await session.commit()
        logger.info("calendar token reset, user_id=%s", user_id)
        return token

    async def list_recent_mail_logs(self, user_id: int) -> list[NotificationLog]:
        """该用户最近的邮件发送记录，新的在前。"""
        async with self._session_factory() as session:
            return await notification_dao.list_recent_by_channel(session, user_id, NotifyChannel.EMAIL, MAIL_LOG_LIMIT)

    async def _save(self, user_id: int, values: dict[str, str], secrets: dict[str, SecretUpdate]) -> None:
        now = now_millis()
        box = self._box.for_user(user_id)
        changed_secrets: list[str] = []
        async with self._session_factory() as session:
            for key, value in values.items():
                await user_setting_dao.upsert_value(session, user_id, key, value, now)
            for key, secret in secrets.items():
                if secret.should_clear:
                    await user_setting_dao.upsert_value(session, user_id, key, "", now)
                elif secret.value:
                    await user_setting_dao.upsert_value(session, user_id, key, box.encrypt(secret.value), now)
                else:
                    continue
                changed_secrets.append(key)
            await session.commit()
        # 只记录改了哪些项，不记录任何值
        logger.info(
            "user settings updated, user_id=%s, keys=%s, secrets_changed=%s",
            user_id,
            [str(key) for key in values],
            changed_secrets,
        )
