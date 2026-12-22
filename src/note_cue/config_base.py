"""两个 Web 应用（事务前台、管理后台）共用的配置：数据库、会话密钥、来源地址、对外地址、系统 SMTP 与 owner 初始账号。

``config.Settings`` 与管理后台的配置都继承 ``WebSettings``，字段名与环境变量名一致。
"""

from functools import cached_property
from ipaddress import IPv4Network, IPv6Network, ip_network
from typing import Self
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from note_cue.consts.notify_consts import DEFAULT_SMTP_PORT, SmtpSecurity
from note_cue.consts.time_consts import DEFAULT_TIMEZONE
from note_cue.consts.web_consts import CLIENT_IP_HEADER_NAME_PATTERN

DEFAULT_DATABASE_URL = "sqlite+aiosqlite:///data/note_cue.db"
DEFAULT_WEB_HOST = "127.0.0.1"
DEFAULT_WEB_PORT = 8000
MAX_PORT = 65535
PUBLIC_BASE_URL_ENV_VAR = "PUBLIC_BASE_URL"
PUBLIC_BASE_URL_SCHEMES = frozenset({"http", "https"})
MAX_PUBLIC_BASE_URL_LENGTH = 512
URL_PATH_SEPARATOR = "/"
CIDR_SEPARATOR = ","


class MissingConfigError(Exception):
    """缺少必需配置。"""


def normalize_url(text: str, *, schemes: frozenset[str], max_length: int, hint: str) -> str:
    """校验配置里的网址并去掉末尾斜杠：协议在允许的范围内、有主机，不带账号口令、查询串与片段。

    Args:
        text: 已去掉首尾空白的网址。
        schemes: 允许的协议，小写。
        max_length: 最大长度。
        hint: 不合规时的错误信息，说明应有的写法。

    Raises:
        ValueError: 网址不合规。
    """
    if len(text) > max_length:
        raise ValueError(hint)
    try:
        parts = urlsplit(text)
        _ = parts.port  # 端口非数字或越界时在这里抛 ValueError
    except ValueError as e:
        raise ValueError(hint) from e
    has_userinfo = parts.username is not None or parts.password is not None
    has_extra = "?" in text or "#" in text
    if parts.scheme not in schemes or not parts.hostname or has_userinfo or has_extra:
        raise ValueError(hint)
    return text.rstrip(URL_PATH_SEPARATOR)


class WebSettings(BaseSettings):
    """Web 应用的公共配置。密钥类字段一律为 ``SecretStr``，打印配置对象时不会泄露。

    Attributes:
        database_url: SQLAlchemy 异步数据库地址。
        timezone: 解析与展示时间所用时区。
        smtp_*: 系统 SMTP 的初始值；在系统设置页保存过之后以数据库里的值为准。
        dashboard_password / session_secret: 看板口令、会话签名密钥。``dashboard_password`` 只用于首次启动时生成
            owner 的口令哈希，在 owner 尚未设置口令时导入一次（``service/owner_bootstrap.py``）。
        owner_username / owner_email: owner 账号的用户名与邮箱；迁移插入的是占位值，启动时用它们覆盖，
            空串表示保留占位值。
        public_base_url: 对外的根地址（如 ``https://note.example.com``），用于拼邮件里的绝对链接；
            不能取请求的 Host 头（伪造 Host 会把重置令牌引到别人的域名）。空串表示不发带链接的邮件。
        client_ip_header: 反向代理写入真实客户端 IP 的请求头名（如 EdgeOne 的 ``EO-Connecting-IP``），
            全部按来源的频控与审计都用它；留空（默认）表示不读任何请求头，一律用 socket 对端地址。
        trusted_proxy_cidrs: 受信任的反向代理来源网段，逗号分隔的 CIDR；只有 socket 对端地址落在其中时
            才读取 ``client_ip_header``，防止直连的客户端自己伪造这个头。默认空。
    """

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    database_url: str = DEFAULT_DATABASE_URL
    timezone: str = DEFAULT_TIMEZONE

    smtp_host: str = ""
    smtp_port: int = Field(DEFAULT_SMTP_PORT, ge=1, le=MAX_PORT)
    smtp_user: str = ""
    smtp_password: SecretStr = SecretStr("")
    smtp_security: SmtpSecurity = SmtpSecurity.SSL

    web_host: str = DEFAULT_WEB_HOST
    web_port: int = Field(DEFAULT_WEB_PORT, ge=1, le=MAX_PORT)
    web_https_only: bool = False
    dashboard_password: SecretStr = SecretStr("")
    session_secret: SecretStr = SecretStr("")
    owner_username: str = ""
    owner_email: str = ""
    public_base_url: str = ""
    client_ip_header: str = ""
    trusted_proxy_cidrs: str = ""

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
        return normalize_url(text, schemes=PUBLIC_BASE_URL_SCHEMES, max_length=MAX_PUBLIC_BASE_URL_LENGTH, hint=hint)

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
    def _check_client_ip_pair(self) -> Self:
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
