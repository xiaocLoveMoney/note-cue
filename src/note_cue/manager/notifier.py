"""推送渠道封装：Bark、邮件、QQ 私聊。"""

import asyncio
import re
import smtplib
import ssl
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from email.message import EmailMessage
from typing import Protocol

import httpx

from note_cue.consts.notify_consts import (
    BARK_GROUP,
    BARK_LEVEL_ACTIVE,
    BARK_LEVEL_TIME_SENSITIVE,
    BARK_PUSH_PATH,
    HTTP_TIMEOUT_SECONDS,
    MAIL_HEADER_ITEM_ID,
    MAIL_HEADER_KIND,
    MAX_MAIL_SUBJECT_LENGTH,
    SMTP_TIMEOUT_SECONDS,
    NotifyChannel,
    NotifyKind,
    SmtpSecurity,
)
from note_cue.manager.onebot_client import OneBotConnectionError, OneBotError

HTTP_OK = 200
WHITESPACE_PATTERN = re.compile(r"\s+")


class NotifyError(Exception):
    """推送失败。"""


@dataclass(frozen=True, slots=True)
class NotifyMessage:
    """一条待推送的消息。

    Attributes:
        title / body: 手机推送用的短标题与短正文。
        kind: 推送类型。
        is_urgent: 是否紧急（Bark 用它决定是否突破专注模式）。
        item_id: 对应的事务；摘要与测试消息为 None。
        mail_subject / mail_body: 邮件用的主题与结构化正文；为空时回退到 title / body。
        mail_html: 邮件的 HTML 版本；非空时与纯文本正文一起作为 multipart/alternative 发出。
    """

    title: str
    body: str
    kind: NotifyKind
    is_urgent: bool = False
    item_id: int | None = None
    mail_subject: str = ""
    mail_body: str = ""
    mail_html: str = ""


class Notifier(Protocol):
    """推送渠道接口。"""

    channel: NotifyChannel

    async def send(self, message: NotifyMessage) -> bool:
        """发送一条推送。

        Returns:
            True 表示已发出；False 表示该渠道当前被关闭或未配置收件人，本次跳过。

        Raises:
            NotifyError: 发送失败。
        """
        ...


@dataclass(frozen=True, slots=True)
class BarkConfig:
    """Bark 连接参数。"""

    server: str
    device_key: str = field(repr=False)


BarkConfigProvider = Callable[[], Awaitable[BarkConfig | None]]


class BarkNotifier:
    """Bark（iOS）推送，使用 bark-server V2 的 ``POST /push`` JSON 接口。配置每次发送前现取。"""

    channel = NotifyChannel.BARK

    def __init__(self, config: BarkConfigProvider, client: httpx.AsyncClient | None = None) -> None:
        """
        Args:
            config: 返回当前 Bark 配置；返回 None 表示未配置。
            client: 可注入的 HTTP 客户端，便于测试。
        """
        self._config = config
        self._client = client or httpx.AsyncClient(timeout=HTTP_TIMEOUT_SECONDS)

    async def send(self, message: NotifyMessage) -> bool:
        """发送推送；紧急事务使用 timeSensitive 级别以突破专注模式。

        Raises:
            NotifyError: 网络错误或服务端返回非 200。
        """
        config = await self._config()
        if config is None:
            return False
        payload = {
            "device_key": config.device_key,
            "title": message.title,
            "body": message.body,
            "group": BARK_GROUP,
            "level": BARK_LEVEL_TIME_SENSITIVE if message.is_urgent else BARK_LEVEL_ACTIVE,
        }
        try:
            response = await self._client.post(config.server.rstrip("/") + BARK_PUSH_PATH, json=payload)
        except httpx.HTTPError as e:
            raise NotifyError(f"bark request failed: {type(e).__name__}") from e
        if response.status_code != HTTP_OK:
            raise NotifyError(f"bark returned status {response.status_code}")
        return True

    async def close(self) -> None:
        """关闭 HTTP 客户端。"""
        await self._client.aclose()


RecipientProvider = Callable[[], Awaitable[str | None]]


@dataclass(frozen=True, slots=True)
class SmtpConfig:
    """SMTP 连接参数（全部来自环境变量）。"""

    host: str
    port: int
    user: str
    password: str = field(repr=False)
    security: SmtpSecurity = SmtpSecurity.SSL


SmtpConfigProvider = Callable[[], Awaitable[SmtpConfig | None]]


class EmailNotifier:
    """SMTP 邮件推送。SMTP 配置与收件人每次发送前现取，看板上改了立即生效。"""

    channel = NotifyChannel.EMAIL

    def __init__(self, config: SmtpConfigProvider, recipient: RecipientProvider) -> None:
        """
        Args:
            config: 返回当前 SMTP 配置；返回 None 表示未配置。
            recipient: 返回当前收件地址；返回 None 表示未配置或已关闭。
        """
        self._config = config
        self._recipient = recipient

    async def send(self, message: NotifyMessage) -> bool:
        """发送邮件（在线程中执行阻塞的 smtplib 调用）。

        Raises:
            NotifyError: 连接、登录或发送失败，或地址不合法。
        """
        config = await self._config()
        mail_to = await self._recipient()
        if config is None or mail_to is None:
            return False
        try:
            mail = self._build(message, config.user, mail_to)
            await asyncio.to_thread(self._send_blocking, config, mail)
        except (smtplib.SMTPException, OSError, ValueError) as e:
            raise NotifyError(f"smtp send failed: {type(e).__name__}") from e
        return True

    @staticmethod
    def _build(message: NotifyMessage, sender: str, mail_to: str) -> EmailMessage:
        # 主题里的事务标题来自模型输出，压掉换行等空白，避免邮件头注入
        subject = WHITESPACE_PATTERN.sub(" ", message.mail_subject or message.title).strip()
        mail = EmailMessage()
        mail["Subject"] = subject[:MAX_MAIL_SUBJECT_LENGTH]
        mail["From"] = sender
        mail["To"] = mail_to
        mail[MAIL_HEADER_KIND] = message.kind.value
        if message.item_id is not None:
            mail[MAIL_HEADER_ITEM_ID] = str(message.item_id)
        # 纯文本保留固定标签格式供下游程序解析，HTML 给人看
        mail.set_content(message.mail_body or message.body)
        if message.mail_html:
            mail.add_alternative(message.mail_html, subtype="html")
        return mail

    @staticmethod
    def _send_blocking(config: SmtpConfig, mail: EmailMessage) -> None:
        with EmailNotifier._connect(config) as smtp:
            if config.security == SmtpSecurity.STARTTLS:
                smtp.starttls(context=ssl.create_default_context())
            if config.password:
                smtp.login(config.user, config.password)
            smtp.send_message(mail)

    @staticmethod
    def _connect(config: SmtpConfig) -> smtplib.SMTP:
        if config.security == SmtpSecurity.SSL:
            return smtplib.SMTP_SSL(
                config.host, config.port, context=ssl.create_default_context(), timeout=SMTP_TIMEOUT_SECONDS
            )
        return smtplib.SMTP(config.host, config.port, timeout=SMTP_TIMEOUT_SECONDS)


class QQPrivateNotifier:
    """通过 OneBot ``send_private_msg`` 发给自己。默认关闭：主动发消息会增加风控暴露。"""

    channel = NotifyChannel.QQ

    def __init__(self, send: Callable[[int, str], Awaitable[None]], user_id: int) -> None:
        """
        Args:
            send: 发送函数，通常是 ``SyncService.send_private_message``。
            user_id: 接收者 QQ 号（来自环境变量）。
        """
        self._send = send
        self._user_id = user_id

    async def send(self, message: NotifyMessage) -> bool:
        """发送私聊消息。

        Raises:
            NotifyError: 未连接或发送失败。
        """
        try:
            await self._send(self._user_id, f"{message.title}\n{message.body}")
        except (OneBotError, OneBotConnectionError, TimeoutError) as e:
            raise NotifyError(f"qq private message failed: {type(e).__name__}") from e
        return True
