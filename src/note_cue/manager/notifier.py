"""推送渠道封装：Bark、邮件、QQ 私聊。"""

import asyncio
import smtplib
import ssl
from collections.abc import Awaitable, Callable
from email.message import EmailMessage
from typing import Protocol

import httpx

from note_cue.consts.notify_consts import (
    BARK_GROUP,
    BARK_LEVEL_ACTIVE,
    BARK_LEVEL_TIME_SENSITIVE,
    BARK_PUSH_PATH,
    HTTP_TIMEOUT_SECONDS,
    SMTP_TIMEOUT_SECONDS,
    NotifyChannel,
)
from note_cue.manager.onebot_client import OneBotConnectionError, OneBotError

HTTP_OK = 200


class NotifyError(Exception):
    """推送失败。"""


class Notifier(Protocol):
    """推送渠道接口。"""

    channel: NotifyChannel

    async def send(self, title: str, body: str, is_urgent: bool) -> None:
        """发送一条推送。

        Raises:
            NotifyError: 发送失败。
        """
        ...


class BarkNotifier:
    """Bark（iOS）推送，使用 bark-server V2 的 ``POST /push`` JSON 接口。"""

    channel = NotifyChannel.BARK

    def __init__(self, server: str, device_key: str, client: httpx.AsyncClient | None = None) -> None:
        """
        Args:
            server: Bark 服务地址，如 ``https://api.day.app``。
            device_key: 设备 key（来自环境变量）。
            client: 可注入的 HTTP 客户端，便于测试。
        """
        self._url = server.rstrip("/") + BARK_PUSH_PATH
        self._device_key = device_key
        self._client = client or httpx.AsyncClient(timeout=HTTP_TIMEOUT_SECONDS)

    async def send(self, title: str, body: str, is_urgent: bool) -> None:
        """发送推送；紧急事务使用 timeSensitive 级别以突破专注模式。

        Raises:
            NotifyError: 网络错误或服务端返回非 200。
        """
        payload = {
            "device_key": self._device_key,
            "title": title,
            "body": body,
            "group": BARK_GROUP,
            "level": BARK_LEVEL_TIME_SENSITIVE if is_urgent else BARK_LEVEL_ACTIVE,
        }
        try:
            response = await self._client.post(self._url, json=payload)
        except httpx.HTTPError as e:
            raise NotifyError(f"bark request failed: {type(e).__name__}") from e
        if response.status_code != HTTP_OK:
            raise NotifyError(f"bark returned status {response.status_code}")

    async def close(self) -> None:
        """关闭 HTTP 客户端。"""
        await self._client.aclose()


class EmailNotifier:
    """SMTP over SSL 邮件推送。"""

    channel = NotifyChannel.EMAIL

    def __init__(self, host: str, port: int, user: str, password: str, mail_to: str) -> None:
        """
        Args:
            host / port: SMTP 服务器（SSL）。
            user / password: 登录账号与授权码（来自环境变量）。
            mail_to: 收件地址。
        """
        self._host = host
        self._port = port
        self._user = user
        self._password = password
        self._mail_to = mail_to

    async def send(self, title: str, body: str, is_urgent: bool) -> None:
        """发送邮件（在线程中执行阻塞的 smtplib 调用）。

        Raises:
            NotifyError: 连接、登录或发送失败。
        """
        message = EmailMessage()
        message["Subject"] = title
        message["From"] = self._user
        message["To"] = self._mail_to
        message.set_content(body)
        try:
            await asyncio.to_thread(self._send_blocking, message)
        except (smtplib.SMTPException, OSError) as e:
            raise NotifyError(f"smtp send failed: {type(e).__name__}") from e

    def _send_blocking(self, message: EmailMessage) -> None:
        context = ssl.create_default_context()
        with smtplib.SMTP_SSL(self._host, self._port, context=context, timeout=SMTP_TIMEOUT_SECONDS) as smtp:
            smtp.login(self._user, self._password)
            smtp.send_message(message)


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

    async def send(self, title: str, body: str, is_urgent: bool) -> None:
        """发送私聊消息。

        Raises:
            NotifyError: 未连接或发送失败。
        """
        try:
            await self._send(self._user_id, f"{title}\n{body}")
        except (OneBotError, OneBotConnectionError, TimeoutError) as e:
            raise NotifyError(f"qq private message failed: {type(e).__name__}") from e
