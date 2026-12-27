"""推送渠道封装：Bark、邮件、QQ 私聊。

多用户：每条 ``NotifyMessage`` 带 ``user_id``，渠道按该用户现取配置。Bark 的 HTTP 客户端从
``UserHttpClients`` 取（配了代理只走代理，不回落直连），非 owner 的 Bark 地址每次发送前过 ``EgressPolicy``；
邮件经 ``manager/mailer.py`` 发送（``smtplib`` 不支持代理，个人 SMTP 不走出口代理）。
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from email.headerregistry import Address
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
    NotifyChannel,
    NotifyKind,
)
from note_cue.manager.egress import EgressError, EgressPolicy
from note_cue.manager.mailer import MailError, MailRoute, SmtpConfig, send_email, single_line
from note_cue.manager.onebot_client import OneBotConnectionError, OneBotError

__all__ = [
    "BarkConfig",
    "BarkNotifier",
    "EmailNotifier",
    "Notifier",
    "NotifyError",
    "NotifyMessage",
    "QQPrivateNotifier",
    "SmtpConfig",
]

HTTP_OK = 200


class NotifyError(Exception):
    """推送失败。"""


@dataclass(frozen=True, slots=True)
class NotifyMessage:
    """一条待推送的消息。

    Attributes:
        title / body: 手机推送用的短标题与短正文。
        kind: 推送类型。
        user_id: 接收这条推送的用户；各渠道按它取配置。
        is_urgent: 是否紧急（Bark 用它决定是否突破专注模式）。
        item_id: 对应的事务；摘要与测试消息为 None。
        mail_subject / mail_body: 邮件用的主题与结构化正文；为空时回退到 title / body。
        mail_html: 邮件的 HTML 版本；非空时与纯文本正文一起作为 multipart/alternative 发出。
    """

    title: str
    body: str
    kind: NotifyKind
    user_id: int
    is_urgent: bool = False
    item_id: int | None = None
    mail_subject: str = ""
    mail_body: str = ""
    mail_html: str = ""


class Notifier(Protocol):
    """推送渠道接口。"""

    channel: NotifyChannel

    async def send(self, message: NotifyMessage) -> bool:
        """发送一条推送（发给 ``message.user_id``）。

        Returns:
            True 表示已发出；False 表示该渠道对该用户被关闭或未配置，本次跳过。

        Raises:
            NotifyError: 发送失败。
        """
        ...


@dataclass(frozen=True, slots=True)
class BarkConfig:
    """Bark 连接参数。"""

    server: str
    device_key: str = field(repr=False)


BarkConfigProvider = Callable[[int], Awaitable[BarkConfig | None]]
"""``user_id -> 该用户的 Bark 配置``；None 表示未配置。"""
HttpClientProvider = Callable[[int], Awaitable[httpx.AsyncClient]]
"""``user_id -> 该用户出口对应的 HTTP 客户端``，通常是 ``UserHttpClients.for_user``；调用方不关闭它。"""
TrustProvider = Callable[[int], Awaitable[bool]]
"""``user_id -> 是否 owner``；owner 的地址不受内网限制。"""


class BarkNotifier:
    """Bark（iOS）推送，使用 bark-server V2 的 ``POST /push`` JSON 接口。配置与 HTTP 客户端每次发送前按用户现取。"""

    channel = NotifyChannel.BARK

    def __init__(
        self,
        config: BarkConfigProvider,
        http_clients: HttpClientProvider,
        policy: EgressPolicy,
        trust_provider: TrustProvider,
    ) -> None:
        """
        Args:
            config: ``user_id -> Bark 配置``。
            http_clients: ``user_id -> HTTP 客户端``（按该用户的代理）。
            policy: 出站地址校验，非 owner 的 Bark 地址每次发送前检查。
            trust_provider: ``user_id -> 是否 owner``。
        """
        self._config = config
        self._http_clients = http_clients
        self._policy = policy
        self._trust_provider = trust_provider

    async def send(self, message: NotifyMessage) -> bool:
        """发送推送；紧急事务使用 timeSensitive 级别以突破专注模式。

        Raises:
            NotifyError: 地址或代理不被允许、网络错误（含代理连不上）或服务端返回非 200。
        """
        config = await self._config(message.user_id)
        if config is None:
            return False
        url = config.server.rstrip("/") + BARK_PUSH_PATH
        try:
            await self._policy.check_url(url, is_trusted=await self._trust_provider(message.user_id))
            client = await self._http_clients(message.user_id)
        except EgressError as e:
            raise NotifyError(f"bark egress denied: {type(e).__name__}") from e
        payload = {
            "device_key": config.device_key,
            "title": message.title,
            "body": message.body,
            "group": BARK_GROUP,
            "level": BARK_LEVEL_TIME_SENSITIVE if message.is_urgent else BARK_LEVEL_ACTIVE,
        }
        try:
            response = await client.post(url, json=payload, timeout=HTTP_TIMEOUT_SECONDS)
        except httpx.HTTPError as e:
            raise NotifyError(f"bark request failed: {type(e).__name__}") from e
        if response.status_code != HTTP_OK:
            raise NotifyError(f"bark returned status {response.status_code}")
        return True


MailRouteProvider = Callable[[int], Awaitable[MailRoute | None]]
"""``user_id -> 发信路线``（``UserSettingsService.get_mail_route``）；None 表示关闭、没配或没有可用收件地址。
个人 SMTP 主机不合规时抛 ``EgressError``。"""


class EmailNotifier:
    """SMTP 邮件推送。发信路线（用哪个 SMTP、发给谁）每次发送前按用户现取，看板上改了立即生效。

    走系统 SMTP 时收件地址固定为该账号已验证的注册邮箱；个人 SMTP 每次发信前重新校验主机并按校验过的 IP 连接。
    """

    channel = NotifyChannel.EMAIL

    def __init__(self, route: MailRouteProvider) -> None:
        """
        Args:
            route: ``user_id -> 发信路线``。
        """
        self._route = route

    async def send(self, message: NotifyMessage) -> bool:
        """发送邮件（阻塞的 smtplib 调用在线程池里执行）。

        Raises:
            NotifyError: 个人 SMTP 主机不被允许，连接、登录或发送失败，或地址不合法。
        """
        try:
            route = await self._route(message.user_id)
        except EgressError as e:
            raise NotifyError(f"smtp egress denied: {type(e).__name__}") from e
        if route is None:
            return False
        try:
            await send_email(route.config, self._build(message, route.config, route.mail_to))
        except MailError as e:
            raise NotifyError(str(e)) from e
        return True

    @staticmethod
    def _build(message: NotifyMessage, config: SmtpConfig, mail_to: str) -> EmailMessage:
        """构造邮件。

        Raises:
            MailError: 地址不合法。
        """
        mail = EmailMessage()
        try:
            # 主题里的事务标题来自模型输出，压掉换行等空白，避免邮件头注入
            mail["Subject"] = single_line(message.mail_subject or message.title)
            mail["From"] = (
                Address(display_name=single_line(config.from_name), addr_spec=config.user)
                if config.from_name
                else config.user
            )
            mail["To"] = mail_to
        except (ValueError, IndexError) as e:
            raise MailError(f"invalid mail header: {type(e).__name__}") from e
        mail[MAIL_HEADER_KIND] = message.kind.value
        if message.item_id is not None:
            mail[MAIL_HEADER_ITEM_ID] = str(message.item_id)
        # 纯文本保留固定标签格式供下游程序解析，HTML 给人看
        mail.set_content(message.mail_body or message.body)
        if message.mail_html:
            mail.add_alternative(message.mail_html, subtype="html")
        return mail


class QQPrivateNotifier:
    """通过 OneBot ``send_private_msg`` 发给自己。默认关闭：主动发消息会增加风控暴露。

    第一期只有初始 owner（部署者本人）接了 QQ：只给他的推送发私聊，其他用户的推送一律跳过。
    """

    channel = NotifyChannel.QQ

    def __init__(self, send: Callable[[int, str], Awaitable[None]], qq_user_id: int, operator_id: int | None) -> None:
        """
        Args:
            send: 发送函数，通常是初始 owner 的 ``SyncService.send_private_message``。
            qq_user_id: 接收者 QQ 号（来自环境变量）。
            operator_id: 初始 owner 的用户 id（QQ 接入的归属）；为 None 时一律跳过。
        """
        self._send = send
        self._qq_user_id = qq_user_id
        self._operator_id = operator_id

    async def send(self, message: NotifyMessage) -> bool:
        """发送私聊消息；不是初始 owner 的推送返回 False（跳过）。

        Raises:
            NotifyError: 未连接或发送失败。
        """
        if self._operator_id is None or message.user_id != self._operator_id:
            return False
        try:
            await self._send(self._qq_user_id, f"{message.title}\n{message.body}")
        except (OneBotError, OneBotConnectionError, TimeoutError) as e:
            raise NotifyError(f"qq private message failed: {type(e).__name__}") from e
        return True
