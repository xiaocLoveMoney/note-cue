"""SMTP 发信：事务提醒（``EmailNotifier``）与账号邮件（验证、找回、审批结果）共用。

``smtplib`` 是阻塞库，发送放在线程池里执行；它也不支持代理，个人 SMTP 不走用户的出口代理。

个人 SMTP 防 DNS 重绑定：调用方先用 ``EgressPolicy.resolve_allowed`` 解析并校验，把 IP 填进
``SmtpConfig.connect_address``；这里按这个 IP 建 TCP 连接，TLS（SSL 与 STARTTLS）的 ``server_hostname``
仍用原主机名，证书照常按主机名校验。
"""

import asyncio
import re
import smtplib
import ssl
from dataclasses import dataclass, field
from email.headerregistry import Address
from email.message import EmailMessage

from note_cue.consts.notify_consts import MAX_MAIL_SUBJECT_LENGTH, SMTP_TIMEOUT_SECONDS, SmtpSecurity

WHITESPACE_PATTERN = re.compile(r"\s+")


class MailError(Exception):
    """连接、登录或发送失败，或地址不合法。消息里不带口令与收件人。"""


@dataclass(frozen=True, slots=True)
class SmtpConfig:
    """SMTP 连接参数。口令不参与 repr，打印对象不会泄露。

    字段：``host`` / ``port`` / ``security`` 是服务器地址与加密方式；``user`` 是登录账号，同时作为发件地址；
    ``password`` 是口令或授权码，空串表示不登录；``from_name`` 是发件人显示名，空串表示不带显示名。
    """

    host: str
    port: int
    user: str
    password: str = field(repr=False)
    security: SmtpSecurity = SmtpSecurity.SSL
    from_name: str = ""
    connect_address: str = ""
    """已校验的连接地址（IP）；空串表示按 ``host`` 正常解析（系统 SMTP、owner 的个人 SMTP）。"""


@dataclass(frozen=True, slots=True)
class MailRoute:
    """一封提醒邮件怎么发：用哪个 SMTP、发给谁。

    Attributes:
        config: SMTP 配置（个人 SMTP 已钉住连接地址）。
        mail_to: 收件地址。走系统 SMTP 时固定为该账号已验证的注册邮箱。
        is_system: 是否走系统 SMTP。
    """

    config: SmtpConfig
    mail_to: str
    is_system: bool


def single_line(text: str, limit: int = MAX_MAIL_SUBJECT_LENGTH) -> str:
    """压掉换行等空白并截断，用于邮件主题等头部字段，避免邮件头注入。"""
    return WHITESPACE_PATTERN.sub(" ", text).strip()[:limit]


def build_plain_mail(config: SmtpConfig, mail_to: str, subject: str, body: str) -> EmailMessage:
    """构造一封纯文本邮件（账号邮件用）。

    Args:
        config: 发信配置，取发件地址与显示名。
        mail_to: 收件地址（调用方已校验格式）。
        subject: 主题，会被压成一行并截断。
        body: 纯文本正文。

    Raises:
        MailError: 地址不合法。
    """
    mail = EmailMessage()
    try:
        mail["Subject"] = single_line(subject)
        mail["From"] = Address(display_name=single_line(config.from_name), addr_spec=config.user)
        mail["To"] = mail_to
    except (ValueError, IndexError) as e:
        raise MailError(f"invalid mail header: {type(e).__name__}") from e
    mail.set_content(body)
    return mail


class _PinnedSMTP(smtplib.SMTP):
    """按指定 IP 建 TCP 连接的 SMTP。

    ``__init__`` 把原主机名记进 ``self._host``，STARTTLS 的 ``server_hostname`` 用它。
    """

    def __init__(self, pinned_address: str, host: str, port: int, *, timeout: float) -> None:
        self.pinned_address = pinned_address
        super().__init__(host, port, timeout=timeout)

    def _get_socket(self, host, port, timeout):  # noqa: ANN001, ANN202 -- 覆盖 smtplib 的内部钩子，签名照原样
        return super()._get_socket(self.pinned_address or host, port, timeout)


class _PinnedSMTPSSL(smtplib.SMTP_SSL):
    """按指定 IP 建 TCP 连接的 SMTP over SSL；``wrap_socket`` 的 ``server_hostname`` 是 ``self._host``（原主机名）。"""

    def __init__(self, pinned_address: str, host: str, port: int, *, context: ssl.SSLContext, timeout: float) -> None:
        self.pinned_address = pinned_address
        super().__init__(host, port, context=context, timeout=timeout)

    def _get_socket(self, host, port, timeout):  # noqa: ANN001, ANN202 -- 覆盖 smtplib 的内部钩子，签名照原样
        return super()._get_socket(self.pinned_address or host, port, timeout)


def _connect(config: SmtpConfig) -> smtplib.SMTP:
    # 构造时即连接：TCP 连到 pinned_address（为空则按主机名解析），TLS 的 SNI 与证书校验仍按 config.host
    if config.security == SmtpSecurity.SSL:
        return _PinnedSMTPSSL(
            config.connect_address,
            config.host,
            config.port,
            context=ssl.create_default_context(),
            timeout=SMTP_TIMEOUT_SECONDS,
        )
    return _PinnedSMTP(config.connect_address, config.host, config.port, timeout=SMTP_TIMEOUT_SECONDS)


def send_email_blocking(config: SmtpConfig, mail: EmailMessage) -> None:
    """阻塞地发送一封邮件（在线程池里调用）。

    Raises:
        smtplib.SMTPException / OSError / ValueError: 由 ``send_email`` 统一包装为 ``MailError``。
    """
    with _connect(config) as smtp:
        if config.security == SmtpSecurity.STARTTLS:
            smtp.starttls(context=ssl.create_default_context())
        if config.password:
            smtp.login(config.user, config.password)
        smtp.send_message(mail)


async def send_email(config: SmtpConfig, mail: EmailMessage) -> None:
    """发送一封邮件，阻塞的 smtplib 调用放在线程池里执行。

    Args:
        config: SMTP 配置（个人或系统）。
        mail: 已构造好的邮件。

    Raises:
        MailError: 连接、登录或发送失败，或地址不合法。
    """
    try:
        await asyncio.to_thread(send_email_blocking, config, mail)
    except (smtplib.SMTPException, OSError, ValueError) as e:
        raise MailError(f"smtp send failed: {type(e).__name__}") from e
