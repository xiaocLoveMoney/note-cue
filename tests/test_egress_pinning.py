"""R 审阅 M2 / M3 / M5：出站地址「解析一次、校验、按该 IP 连接」，以及提醒邮件的收件地址与发信测试的频控。

假解析器按调用次数返回不同结果，模拟 TTL 为 0 的重绑定域名；底层连接用记录型假后端或本机假 SMTP 服务，
不访问外网。
"""

import secrets
import ssl
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpcore
import httpx
import pytest

from note_cue.api import settings_routes
from note_cue.api.security import CooldownLimiter, WindowRateLimiter
from note_cue.config import Settings
from note_cue.consts.auth_consts import Role, UserStatus
from note_cue.consts.notify_consts import SmtpSecurity
from note_cue.consts.web_consts import MAIL_TEST_ACCOUNT_MAX_PER_HOUR
from note_cue.dao import user_dao
from note_cue.dao.database import SessionFactory
from note_cue.manager import mailer
from note_cue.manager.egress import (
    POOL_BACKEND_ATTRIBUTE,
    EgressDeniedError,
    EgressPolicy,
    EgressProfile,
    PinnedHTTPTransport,
    PinnedNetworkBackend,
    UserHttpClients,
)
from note_cue.manager.mailer import SmtpConfig, send_email
from note_cue.manager.secret_box import SecretBox
from note_cue.service.system_settings_service import SystemSettingsService
from note_cue.service.user_settings_service import SecretUpdate, SmtpSettingsUpdate, UserSettingsService
from tests.conftest import MakeUser
from tests.fakes import TestUser, make_settings
from tests.test_mail import FakeSmtpServer

PUBLIC_IP = "93.184.216.34"
"""公网地址（文档网段 203.0.113.0/24 属于受限网段，不能用）。"""
PROXY_IP = "93.184.216.35"
LOOPBACK_IP = "127.0.0.1"
METADATA_IP = "169.254.169.254"
MODEL_HOST = "model.example.com"
MODEL_URL = f"http://{MODEL_HOST}/v1/chat"
PROXY_HOST = "proxy.example.com"
PROXY_PORT = 8080
SMTP_HOST = "mail.example.test"
SMTP_PORT = 465
SMTP_SENDER = "sender@example.com"
CUSTOM_RECIPIENT = "anyone@example.net"
SYSTEM_SMTP_HOST = "smtp.example.com"
HTTP_RESPONSE = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"
HOST_HEADER = f"Host: {MODEL_HOST}".encode()
MAIL_TEST_PATH = "/settings/mail/test"
RATE_LIMITED_LOCATION = "notice=mail_test_rate_limited"


class SequenceResolver:
    """按调用次数依次返回预设结果（最后一个一直重复），并记下被解析的主机名。"""

    def __init__(self, *answers: Sequence[str]) -> None:
        self._answers = [list(answer) for answer in answers]
        self.hosts: list[str] = []

    async def __call__(self, host: str, port: int) -> list[str]:
        self.hosts.append(host)
        index = min(len(self.hosts), len(self._answers)) - 1
        return self._answers[index]


class RecordingStream(httpcore.AsyncMockStream):
    """记下写出的字节，读出一个固定的 HTTP 响应。"""

    def __init__(self) -> None:
        super().__init__([HTTP_RESPONSE])
        self.written = bytearray()

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self.written.extend(buffer)


class RecordingBackend(httpcore.AsyncNetworkBackend):
    """假网络后端：记下真正要连接的地址，不建任何套接字。"""

    def __init__(self) -> None:
        self.connected: list[tuple[str, int]] = []
        self.streams: list[RecordingStream] = []

    async def connect_tcp(self, host: str, port: int, **_kwargs: Any) -> httpcore.AsyncNetworkStream:
        self.connected.append((host, port))
        stream = RecordingStream()
        self.streams.append(stream)
        return stream

    async def sleep(self, seconds: float) -> None:
        return None


def _pinned_client(policy: EgressPolicy, inner: RecordingBackend, **kwargs: Any) -> httpx.AsyncClient:
    backend = PinnedNetworkBackend(policy, is_trusted=False, inner=inner)
    return httpx.AsyncClient(transport=PinnedHTTPTransport(backend, **kwargs))


# ---------------------------------------------------------------- M3：HTTP 出站


def test_pinned_transport_replaces_backend_of_every_pool_kind() -> None:
    """httpx / httpcore 升级后若连接池不再有 ``_network_backend``，这里第一时间失败。"""
    backend = PinnedNetworkBackend(EgressPolicy(), is_trusted=False)
    for proxy in (None, httpx.Proxy(f"http://{PROXY_IP}:{PROXY_PORT}"), httpx.Proxy(f"socks5://{PROXY_IP}:1080")):
        transport = PinnedHTTPTransport(backend, proxy=proxy)
        assert getattr(transport._pool, POOL_BACKEND_ATTRIBUTE) is backend  # noqa: SLF001


async def test_rebinding_to_loopback_after_check_never_connects() -> None:
    resolver = SequenceResolver([PUBLIC_IP], [LOOPBACK_IP])
    policy = EgressPolicy(resolver=resolver)
    inner = RecordingBackend()
    await policy.check_url(MODEL_URL, is_trusted=False)
    async with _pinned_client(policy, inner) as client:
        with pytest.raises(httpx.ConnectError):
            await client.get(MODEL_URL)
    assert inner.connected == []
    assert resolver.hosts == [MODEL_HOST, MODEL_HOST]


async def test_connects_to_checked_ip_and_keeps_host_header() -> None:
    resolver = SequenceResolver([PUBLIC_IP], [METADATA_IP])
    inner = RecordingBackend()
    async with _pinned_client(EgressPolicy(resolver=resolver), inner) as client:
        response = await client.get(MODEL_URL)
    assert response.status_code == 200
    assert inner.connected == [(PUBLIC_IP, 80)]
    assert HOST_HEADER in bytes(inner.streams[0].written)


async def test_proxy_host_is_pinned_and_target_is_left_to_the_proxy() -> None:
    resolver = SequenceResolver([PROXY_IP])
    inner = RecordingBackend()
    async with _pinned_client(
        EgressPolicy(resolver=resolver), inner, proxy=httpx.Proxy(f"http://{PROXY_HOST}:{PROXY_PORT}")
    ) as client:
        await client.get(MODEL_URL)
    assert resolver.hosts == [PROXY_HOST]
    assert inner.connected == [(PROXY_IP, PROXY_PORT)]


async def test_user_http_clients_resolve_through_policy_at_connect_time() -> None:
    """非 owner 的客户端在建连接时经 ``EgressPolicy`` 解析；解析到内网就直接失败，不会让底层库另行解析。"""
    resolver = SequenceResolver([LOOPBACK_IP])

    async def profile(_user_id: int) -> EgressProfile:
        return EgressProfile("", False)

    clients = UserHttpClients(profile, EgressPolicy(resolver=resolver))
    try:
        client = await clients.for_user(1)
        with pytest.raises(httpx.ConnectError):
            await client.get(MODEL_URL)
    finally:
        await clients.aclose()
    assert resolver.hosts == [MODEL_HOST]


# ---------------------------------------------------------------- M2：个人 SMTP


def _user_settings(
    session_factory: SessionFactory, settings: Settings, resolver: SequenceResolver
) -> UserSettingsService:
    box = SecretBox(settings.session_secret.get_secret_value())
    system = SystemSettingsService(session_factory, settings, box)
    return UserSettingsService(session_factory, settings, box, system, EgressPolicy(resolver=resolver))


def _personal_smtp() -> SmtpSettingsUpdate:
    return SmtpSettingsUpdate(SMTP_HOST, SMTP_PORT, SmtpSecurity.SSL, SMTP_SENDER, SecretUpdate(secrets.token_hex(8)))


async def test_personal_smtp_is_rechecked_and_pinned_before_every_send(
    tmp_path: Path, database_url: str, session_factory: SessionFactory, make_user: MakeUser
) -> None:
    member = await make_user(role=Role.USER, status=UserStatus.ACTIVE)
    resolver = SequenceResolver([PUBLIC_IP], [PUBLIC_IP], [LOOPBACK_IP])
    service = _user_settings(session_factory, make_settings(tmp_path, database_url=database_url), resolver)
    await service.update_smtp_settings(member.id, _personal_smtp())
    await service.update_mail_settings(member.id, CUSTOM_RECIPIENT, True)

    route = await service.get_mail_route(member.id)
    assert route is not None and not route.is_system
    assert route.config.host == SMTP_HOST and route.config.connect_address == PUBLIC_IP
    assert route.mail_to == CUSTOM_RECIPIENT
    # 保存之后 A 记录换成了本机：下一次发信前的校验拒绝，不会连过去
    with pytest.raises(EgressDeniedError):
        await service.get_mail_route(member.id)


async def test_mailer_connects_to_pinned_address_not_the_hostname() -> None:
    """主机名解析不了也能发出：TCP 连的是钉住的 IP。"""
    async with FakeSmtpServer() as server:
        config = SmtpConfig(SMTP_HOST, server.port, SMTP_SENDER, "", SmtpSecurity.PLAIN, connect_address=LOOPBACK_IP)
        await send_email(config, mailer.build_plain_mail(config, CUSTOM_RECIPIENT, "t", "b"))
    assert [recipient for recipient, _ in server.mails] == [CUSTOM_RECIPIENT]


def test_ssl_smtp_uses_original_hostname_for_tls(monkeypatch: pytest.MonkeyPatch) -> None:
    connected: list[str] = []
    server_names: list[str | None] = []

    def fake_socket(_self: object, host: str, port: int, timeout: float) -> object:
        connected.append(host)
        return object()

    class RecordingContext(ssl.SSLContext):
        def wrap_socket(self, sock: object, server_hostname: str | None = None, **_kwargs: Any) -> object:
            server_names.append(server_hostname)
            raise OSError("stop after recording")

    monkeypatch.setattr(mailer.smtplib.SMTP, "_get_socket", fake_socket)
    monkeypatch.setattr(mailer.ssl, "create_default_context", lambda: RecordingContext(ssl.PROTOCOL_TLS_CLIENT))
    config = SmtpConfig(SMTP_HOST, SMTP_PORT, SMTP_SENDER, "", SmtpSecurity.SSL, connect_address=PUBLIC_IP)
    with pytest.raises(OSError, match="stop after recording"):
        mailer.send_email_blocking(config, mailer.build_plain_mail(config, CUSTOM_RECIPIENT, "t", "b"))
    assert connected == [PUBLIC_IP]
    assert server_names == [SMTP_HOST]


async def test_admin_does_not_see_or_change_system_smtp(web, make_user: MakeUser) -> None:
    from tests.fakes import login_as

    admin = await make_user(role=Role.ADMIN)
    await login_as(web.client, admin)
    page = await web.client.get("/admin/system")
    assert page.status_code == 200
    assert 'name="smtp_host"' not in page.text and "/admin/system/smtp" not in page.text


# ---------------------------------------------------------------- M5：借系统邮箱发信


async def _verify_email(session_factory: SessionFactory, user: TestUser) -> None:
    async with session_factory() as session:
        await user_dao.set_email_verified(session, user.id, is_verified=True, now=0)
        await session.commit()


async def test_system_smtp_only_reaches_the_verified_registration_email(
    tmp_path: Path, database_url: str, session_factory: SessionFactory, make_user: MakeUser
) -> None:
    settings = make_settings(tmp_path, database_url=database_url, smtp_host=SYSTEM_SMTP_HOST, smtp_user=SMTP_SENDER)
    service = _user_settings(session_factory, settings, SequenceResolver([PUBLIC_IP]))
    member = await make_user(role=Role.USER, status=UserStatus.ACTIVE)
    await service.update_mail_settings(member.id, CUSTOM_RECIPIENT, True)
    assert await service.get_mail_route(member.id) is None, "unverified email gets nothing via system SMTP"
    await _verify_email(session_factory, member)
    route = await service.get_mail_route(member.id)
    assert route is not None and route.is_system
    assert route.mail_to == member.email != CUSTOM_RECIPIENT


async def test_mail_test_has_hourly_account_limit(web, monkeypatch: pytest.MonkeyPatch) -> None:
    # 冷却放开，只看每小时上限
    monkeypatch.setattr(settings_routes, "test_mail_limiter", CooldownLimiter(0))
    monkeypatch.setattr(settings_routes, "test_mail_account_limiter", WindowRateLimiter(MAIL_TEST_ACCOUNT_MAX_PER_HOUR))
    monkeypatch.setattr(settings_routes, "test_mail_ip_limiter", WindowRateLimiter(MAIL_TEST_ACCOUNT_MAX_PER_HOUR * 2))
    for _ in range(MAIL_TEST_ACCOUNT_MAX_PER_HOUR):
        response = await web.client.post(MAIL_TEST_PATH, data={"csrf_token": web.csrf})
        assert RATE_LIMITED_LOCATION not in response.headers["location"]
    response = await web.client.post(MAIL_TEST_PATH, data={"csrf_token": web.csrf})
    assert RATE_LIMITED_LOCATION in response.headers["location"]
