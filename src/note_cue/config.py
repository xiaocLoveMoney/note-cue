"""运行配置：全部来自环境变量或项目根目录的 .env 文件。"""

from decimal import Decimal
from functools import cached_property
from ipaddress import IPv4Network, IPv6Network, ip_network
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from note_cue.consts.app_consts import APP_ENV_VAR, DEFAULT_APP_ENV, AppEnv
from note_cue.consts.llbot_consts import (
    DEFAULT_LLBOT_INSTANCE,
    DEFAULT_LLBOT_WEBUI_PASSWORD_FILE,
    DEFAULT_LLBOT_WEBUI_URL,
)
from note_cue.consts.llm_consts import DEFAULT_DAILY_BUDGET_USD, DEFAULT_LLM_BASE_URL, DEFAULT_LLM_MODEL
from note_cue.consts.notify_consts import DEFAULT_BARK_SERVER, DEFAULT_DIGEST_HOUR, DEFAULT_SMTP_PORT, SmtpSecurity
from note_cue.consts.time_consts import DEFAULT_TIMEZONE
from note_cue.consts.web_consts import CLIENT_IP_HEADER_NAME_PATTERN

DEFAULT_ONEBOT_WS_URL = "ws://127.0.0.1:3001"
DEFAULT_RECORD_DIR = Path("data/records")
DEFAULT_SLOT_DATA_ROOT = Path("data/llbot-slots")
DEFAULT_EGRESS_DATA_ROOT = Path("data/proxy-slots")
DEFAULT_DATABASE_URL = "sqlite+aiosqlite:///data/note_cue.db"
DEFAULT_PROFILE_PATH = Path("config/profile.yaml")
DEFAULT_GROUPS_PATH = Path("config/groups.yaml")
DEFAULT_WEB_HOST = "127.0.0.1"
DEFAULT_WEB_PORT = 8000
DEFAULT_AGGREGATE_WINDOW_SECONDS = 90
MAX_AGGREGATE_WINDOW_SECONDS = 3600
MAX_HOUR_OF_DAY = 23
MAX_PORT = 65535
PUBLIC_BASE_URL_ENV_VAR = "PUBLIC_BASE_URL"
PUBLIC_BASE_URL_SCHEMES = frozenset({"http", "https"})
MAX_PUBLIC_BASE_URL_LENGTH = 512
URL_PATH_SEPARATOR = "/"
CIDR_SEPARATOR = ","


class Settings(BaseSettings):
    """应用配置。密钥类字段一律为 ``SecretStr``，打印配置对象时不会泄露。

    Attributes:
        app_env: 运行环境（``dev`` / ``prod``），只用于在邮件主题与正文里标注 DEV / PROD。
        onebot_ws_url: OneBot 11 正向 WebSocket 地址。
        onebot_token: OneBot access token，为空表示 OneBot 实现未启用鉴权。
        llbot_webui_url: LLBot WebUI 地址，看板「QQ 接入」页经它完成 Auth Token 录入与扫码登录。
        llbot_instance: LLBot 实例名。
        LLBot 管理口令所在的文件（字段 llbot_webui_password_file），看板上没有保存口令时自动读取它。
        slot_manifest_path: 槽位清单（``deploy/gen_slots.py`` 生成的 JSON）；空串表示只有 0 号槽位。
        slot_data_root / egress_data_root: 清单里各槽位的 LLBot 数据目录、边车配置目录必须在它们之下。
        record_dir: M0 原始事件录制目录（含隐私数据，已被 .gitignore 忽略）。
        database_url: SQLAlchemy 异步数据库地址。
        profile_path / groups_path: 个人画像与群分级配置文件。
        timezone: 解析与展示时间所用时区。
        aggregate_window_seconds: 同一发送者连续消息的聚合窗口；消息至少静置这么久才进入判断。
        deepseek_*: 模型调用配置；``llm_daily_budget_usd`` 为每日费用上限，超出后熔断降级。
        bark_* / smtp_* / qq_push_*: 推送渠道；未配置的渠道自动禁用，QQ 私聊默认关闭。
        mail_to: 初始收件地址；在看板设置页保存过之后以数据库里的值为准。
        dashboard_password / session_secret / calendar_token: 看板口令、会话签名密钥、日历订阅 token。
            多用户后 ``dashboard_password`` 只用于首次启动时生成 owner 的口令哈希，``calendar_token`` 只用于
            保留 owner 现有的订阅地址；两者都由 ``BootstrapService`` 在 owner 尚未设置时导入一次。
        owner_username / owner_email: owner 账号的用户名与邮箱；迁移插入的是占位值，启动时用它们覆盖，
            空串表示保留占位值。
        public_base_url: 看板对外的根地址（如 ``https://note.example.com``），用于拼邮件里的绝对链接；
            不能取请求的 Host 头（伪造 Host 会把重置令牌引到别人的域名）。空串表示不发带链接的邮件。
        client_ip_header: 反向代理写入真实客户端 IP 的请求头名（如 EdgeOne 的 ``EO-Connecting-IP``），
            全部按来源的频控与审计都用它；留空（默认）表示不读任何请求头，一律用 socket 对端地址。
        trusted_proxy_cidrs: 受信任的反向代理来源网段，逗号分隔的 CIDR；只有 socket 对端地址落在其中时
            才读取 ``client_ip_header``，防止直连的客户端自己伪造这个头。默认空。
    """

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_env: AppEnv = DEFAULT_APP_ENV
    onebot_ws_url: str = DEFAULT_ONEBOT_WS_URL
    onebot_token: SecretStr = SecretStr("")
    llbot_webui_url: str = DEFAULT_LLBOT_WEBUI_URL
    llbot_instance: str = Field(DEFAULT_LLBOT_INSTANCE, pattern=r"^[A-Za-z0-9_-]{1,32}$")
    llbot_webui_password_file: Path = Path(DEFAULT_LLBOT_WEBUI_PASSWORD_FILE)
    slot_manifest_path: str = ""
    slot_data_root: Path = DEFAULT_SLOT_DATA_ROOT
    egress_data_root: Path = DEFAULT_EGRESS_DATA_ROOT
    record_dir: Path = DEFAULT_RECORD_DIR

    database_url: str = DEFAULT_DATABASE_URL
    profile_path: Path = DEFAULT_PROFILE_PATH
    groups_path: Path = DEFAULT_GROUPS_PATH
    timezone: str = DEFAULT_TIMEZONE
    aggregate_window_seconds: int = Field(DEFAULT_AGGREGATE_WINDOW_SECONDS, ge=0, le=MAX_AGGREGATE_WINDOW_SECONDS)

    deepseek_api_key: SecretStr = SecretStr("")
    deepseek_base_url: str = DEFAULT_LLM_BASE_URL
    deepseek_model: str = DEFAULT_LLM_MODEL
    llm_daily_budget_usd: Decimal = Field(DEFAULT_DAILY_BUDGET_USD, ge=0)

    bark_key: SecretStr = SecretStr("")
    bark_server: str = DEFAULT_BARK_SERVER
    smtp_host: str = ""
    smtp_port: int = Field(DEFAULT_SMTP_PORT, ge=1, le=MAX_PORT)
    smtp_user: str = ""
    smtp_password: SecretStr = SecretStr("")
    smtp_security: SmtpSecurity = SmtpSecurity.SSL
    mail_to: str = ""
    qq_push_enabled: bool = False
    qq_push_user_id: int | None = None
    digest_hour: int = Field(DEFAULT_DIGEST_HOUR, ge=0, le=MAX_HOUR_OF_DAY)

    web_host: str = DEFAULT_WEB_HOST
    web_port: int = Field(DEFAULT_WEB_PORT, ge=1, le=MAX_PORT)
    web_https_only: bool = False
    dashboard_password: SecretStr = SecretStr("")
    session_secret: SecretStr = SecretStr("")
    calendar_token: SecretStr = SecretStr("")
    owner_username: str = ""
    owner_email: str = ""
    public_base_url: str = ""
    client_ip_header: str = ""
    trusted_proxy_cidrs: str = ""

    @field_validator("app_env", mode="before")
    @classmethod
    def _check_app_env(cls, value: Any) -> Any:
        """非法的 ``APP_ENV`` 在启动时给出带合法取值的明确错误，而不是默默按开发环境运行。

        Raises:
            ValueError: 取值不在 ``AppEnv`` 之内。
        """
        allowed = [env.value for env in AppEnv]
        if value not in allowed:
            raise ValueError(f"{APP_ENV_VAR} 只能是 {' / '.join(allowed)}，当前值：{value!r}")
        return value

    @field_validator("qq_push_user_id", mode="before")
    @classmethod
    def _blank_push_user_id_is_unset(cls, value: Any) -> Any:
        """``QQ_PUSH_USER_ID`` 留空（``.env.example`` 的写法）等同于没设置，不挡住启动。"""
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("public_base_url", mode="after")
    @classmethod
    def _check_public_base_url(cls, value: str) -> str:
        """校验并规范化对外根地址：只能是 http / https，必须有主机，不许带账号口令、查询串与片段，去掉末尾斜杠。

        Raises:
            ValueError: 地址不合规，错误信息说明应有的写法。
        """
        text = value.strip()
        if not text:
            return ""
        hint = f"{PUBLIC_BASE_URL_ENV_VAR} 需形如 https://note.example.com（http/https、带主机、不带查询串）"
        if len(text) > MAX_PUBLIC_BASE_URL_LENGTH:
            raise ValueError(hint)
        try:
            parts = urlsplit(text)
            _ = parts.port  # 端口非数字或越界时在这里抛 ValueError
        except ValueError as e:
            raise ValueError(hint) from e
        has_userinfo = parts.username is not None or parts.password is not None
        is_invalid = parts.scheme.lower() not in PUBLIC_BASE_URL_SCHEMES or not parts.hostname
        if is_invalid or has_userinfo or parts.query or parts.fragment or text.endswith("?") or text.endswith("#"):
            raise ValueError(hint)
        return text.rstrip(URL_PATH_SEPARATOR)

    @field_validator("client_ip_header")
    @classmethod
    def _check_client_ip_header(cls, value: str) -> str:
        """请求头名只允许字母、数字、连字符，最长 64 个字符。

        Raises:
            ValueError: 头名格式非法。
        """
        value = value.strip()
        if not CLIENT_IP_HEADER_NAME_PATTERN.fullmatch(value):
            raise ValueError("CLIENT_IP_HEADER 只能包含字母、数字和连字符，且不超过 64 个字符")
        return value

    @field_validator("trusted_proxy_cidrs")
    @classmethod
    def _check_trusted_proxy_cidrs(cls, value: str) -> str:
        """启动时就校验每个网段，写错的 CIDR（含主机位不为 0，如 ``172.16.0.1/12``）直接拒绝启动。

        Raises:
            ValueError: 某一项不是合法的 IPv4 / IPv6 网段。
        """
        for item in _split_cidrs(value):
            try:
                ip_network(item)
            except ValueError as e:
                raise ValueError(f"TRUSTED_PROXY_CIDRS 中的网段不合法：{item!r}") from e
        return value

    @model_validator(mode="after")
    def _check_client_ip_pair(self) -> "Settings":
        """配了请求头却没配受信网段时，请求头永远不会被读取，属于配置失误，启动时直接指出。

        Raises:
            ValueError: ``CLIENT_IP_HEADER`` 非空而 ``TRUSTED_PROXY_CIDRS`` 为空。
        """
        if self.client_ip_header and not _split_cidrs(self.trusted_proxy_cidrs):
            raise ValueError("设置了 CLIENT_IP_HEADER 时必须同时设置 TRUSTED_PROXY_CIDRS")
        return self

    @cached_property
    def trusted_proxy_networks(self) -> tuple[IPv4Network | IPv6Network, ...]:
        """解析后的受信任代理网段；已在校验阶段保证每一项合法。"""
        return tuple(ip_network(item) for item in _split_cidrs(self.trusted_proxy_cidrs))

    @property
    def tz(self) -> ZoneInfo:
        """配置的时区对象。"""
        return ZoneInfo(self.timezone)


def _split_cidrs(value: str) -> list[str]:
    """把逗号分隔的网段列表拆开，去掉空白与空项。"""
    return [item.strip() for item in value.split(CIDR_SEPARATOR) if item.strip()]
