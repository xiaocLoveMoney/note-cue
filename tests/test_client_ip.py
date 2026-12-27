"""反向代理之后的客户端标识：全部按来源计数的频控都按真实客户端 IP 统计，伪造的请求头不起作用。

各种部署各有一组端到端测试，请求头名与受信任网段直接读自部署用的 compose 文件，改了部署配置这里会跟着变。
"""

import logging
import secrets
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from ipaddress import ip_network
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import yaml
from pydantic import ValidationError
from sqlalchemy import select
from starlette.requests import Request

from note_cue.api import admin_routes, auth_routes, settings_routes
from note_cue.api.app import create_app
from note_cue.api.client_ip import client_ip, client_key
from note_cue.api.security import WindowRateLimiter
from note_cue.app_context import AppContext, build_context
from note_cue.consts.auth_consts import AuditAction
from note_cue.consts.web_consts import CALENDAR_MAX_FAILURES, LOGIN_MAX_FAILURES, MAX_CLIENT_IP_HEADER_LENGTH
from note_cue.dao import user_dao
from note_cue.dao.database import SessionFactory
from note_cue.manager.password_hasher import token_digest
from note_cue.model.orm import AuditLog
from tests.fakes import ScriptedCompleter, TestUser, create_user, login_as, make_settings
from tests.test_auth_flow import page_csrf, post_login
from tests.web_support import isolate_rate_limiters

HEADER = "EO-Connecting-IP"
PROXY_SUBNET = "172.29.254.0/24"
PROXY_PEER = "172.29.254.1"
UNTRUSTED_PEER = "198.51.100.200"
CLIENT_A = "203.0.113.10"
CLIENT_B = "203.0.113.20"
IPV6_A1 = "2001:db8:1:2::1"
IPV6_A2 = "2001:db8:1:2:ffff::9"
IPV6_OTHER = "2001:db8:1:3::1"
PEER_PORT = 40000
SECRET_BYTES = 24
HTTP_OK = 200
HTTP_REDIRECT = 303
HTTP_UNAUTHORIZED = 401
HTTP_NOT_FOUND = 404
HTTP_TOO_MANY_REQUESTS = 429
CLIENT_IP_LOGGER = "note_cue.api.client_ip"
DEPLOY_DIR = Path(__file__).parent.parent / "deploy"
EDGEONE_COMPOSE = DEPLOY_DIR / "compose.deploy.yaml"
EXTERNAL_COMPOSE = DEPLOY_DIR / "compose.external.yaml"
CADDY_COMPOSE = DEPLOY_DIR / "compose.public.yaml"
CADDYFILE = DEPLOY_DIR / "Caddyfile"

MakeClient = Callable[..., AbstractAsyncContextManager[httpx.AsyncClient]]


@dataclass(slots=True)
class ProxyEnv:
    """一个应用 + 一个普通用户；``client(对端地址, 请求头里的 IP)`` 建不同来源的客户端。"""

    client: MakeClient
    context: AppContext
    user: TestUser
    calendar_token: str


def _wrong_secret() -> str:
    return secrets.token_urlsafe(SECRET_BYTES)


@pytest.fixture(autouse=True)
def _fresh_limiters(monkeypatch: pytest.MonkeyPatch) -> None:
    isolate_rate_limiters(monkeypatch)


@pytest.fixture
async def make_env(
    tmp_path: Path, database_url: str, session_factory: SessionFactory, owner_user: TestUser
) -> AsyncIterator[Callable[..., Any]]:
    """建应用的工厂：参数是 ``Settings`` 的覆盖项。"""
    contexts: list[AppContext] = []

    async def build(**overrides: Any) -> ProxyEnv:
        settings = make_settings(tmp_path, database_url=database_url, **overrides)
        context = build_context(settings, completer=ScriptedCompleter(["{}"]), notifiers=[], operator_id=owner_user.id)
        contexts.append(context)
        user = await create_user(session_factory)
        calendar_token = _wrong_secret()
        async with session_factory() as session:
            await user_dao.set_calendar_token_hash(session, user.id, token_digest(calendar_token), 1)
            await session.commit()
        app = create_app(context)
        header = settings.client_ip_header or HEADER

        @asynccontextmanager
        async def make(peer: str, forwarded: str | None = None) -> AsyncIterator[httpx.AsyncClient]:
            headers = {header: forwarded} if forwarded is not None else {}
            transport = httpx.ASGITransport(app=app, client=(peer, PEER_PORT))
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver", headers=headers) as client:
                yield client

        return ProxyEnv(make, context, user, calendar_token)

    yield build
    for context in contexts:
        await context.close()


@pytest.fixture
async def proxied(make_env) -> ProxyEnv:
    """开启 CLIENT_IP_HEADER、信任 PROXY_SUBNET 的应用；配了系统 SMTP，找回口令页才可用。"""
    mail = {"public_base_url": "https://cue.example.test", "smtp_host": "smtp.example.test", "smtp_user": "a@b.test"}
    return await make_env(client_ip_header=HEADER, trusted_proxy_cidrs=PROXY_SUBNET, **mail)


@pytest.fixture
async def plain(make_env) -> ProxyEnv:
    """未配置（默认）的应用。"""
    return await make_env()


async def _good_login(env: ProxyEnv, client: httpx.AsyncClient) -> int:
    return (await post_login(client, env.user.username, env.user.password)).status_code


async def _lock_out(env: ProxyEnv, client: httpx.AsyncClient) -> None:
    """输错口令直到这个来源被锁；每次换不存在的账号，只触发按来源的计数。"""
    for _ in range(LOGIN_MAX_FAILURES):
        response = await post_login(client, f"ghost_{secrets.token_hex(4)}", _wrong_secret())
        assert response.status_code == HTTP_UNAUTHORIZED
    assert await _good_login(env, client) == HTTP_TOO_MANY_REQUESTS


# ---------- 配置 ----------


def test_settings_validation(tmp_path: Path) -> None:
    assert make_settings(tmp_path).client_ip_header == ""
    assert make_settings(tmp_path).trusted_proxy_networks == ()
    settings = make_settings(tmp_path, client_ip_header=HEADER, trusted_proxy_cidrs=f" {PROXY_SUBNET} , ::1/128 ,")
    assert [str(n) for n in settings.trusted_proxy_networks] == [PROXY_SUBNET, "::1/128"]
    with pytest.raises(ValidationError):
        make_settings(tmp_path, trusted_proxy_cidrs="172.16.0.1/12")
    with pytest.raises(ValidationError):
        make_settings(tmp_path, trusted_proxy_cidrs="not-a-cidr")
    with pytest.raises(ValidationError):
        make_settings(tmp_path, client_ip_header="Bad Header", trusted_proxy_cidrs=PROXY_SUBNET)
    with pytest.raises(ValidationError):
        make_settings(tmp_path, client_ip_header=HEADER)


# ---------- 未配置：行为不变 ----------


async def test_unconfigured_ignores_header_and_counts_by_peer(plain: ProxyEnv) -> None:
    async with plain.client(PROXY_PEER, CLIENT_A) as a, plain.client(PROXY_PEER, CLIENT_B) as b:
        await _lock_out(plain, a)
        # 头被忽略，两个客户端共用同一个对端地址，所以 B 也被锁
        assert await _good_login(plain, b) == HTTP_TOO_MANY_REQUESTS
    async with plain.client(UNTRUSTED_PEER) as other:
        assert await _good_login(plain, other) == HTTP_REDIRECT


# ---------- 受信来源 + 合法头 ----------


async def test_trusted_proxy_counts_by_header_ip(proxied: ProxyEnv) -> None:
    async with proxied.client(PROXY_PEER, CLIENT_A) as a, proxied.client(PROXY_PEER, CLIENT_B) as b:
        await _lock_out(proxied, a)
        assert await _good_login(proxied, b) == HTTP_REDIRECT


async def test_untrusted_peer_header_is_ignored(proxied: ProxyEnv) -> None:
    async with (
        proxied.client(UNTRUSTED_PEER, CLIENT_A) as forged,
        proxied.client(UNTRUSTED_PEER, CLIENT_B) as forged_again,
    ):
        await _lock_out(proxied, forged)
        # 换一个伪造的头也绕不过：按对端地址计数
        assert await _good_login(proxied, forged_again) == HTTP_TOO_MANY_REQUESTS
    async with proxied.client(PROXY_PEER, CLIENT_A) as real_a:
        assert await _good_login(proxied, real_a) == HTTP_REDIRECT


# ---------- 非法头：回退到对端地址并告警 ----------


@pytest.mark.parametrize(
    "value",
    [
        "",
        "not-an-ip",
        f"{CLIENT_A}, {CLIENT_B}",
        "1" * (MAX_CLIENT_IP_HEADER_LENGTH + 1),
        "999.1.1.1",
    ],
    ids=["empty", "garbage", "multi", "oversized", "out-of-range"],
)
async def test_invalid_header_falls_back_with_warning(
    proxied: ProxyEnv, value: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger=CLIENT_IP_LOGGER)
    async with (
        proxied.client(PROXY_PEER, value) as bad,
        proxied.client(PROXY_PEER) as no_header,
        proxied.client(PROXY_PEER, CLIENT_B) as b,
    ):
        await _lock_out(proxied, bad)
        # 回退到对端地址：与同样回退的请求共用计数，但带合法头的客户端不受影响
        assert await _good_login(proxied, no_header) == HTTP_TOO_MANY_REQUESTS
        assert await _good_login(proxied, b) == HTTP_REDIRECT
    warnings = [r for r in caplog.records if r.name == CLIENT_IP_LOGGER and r.levelno == logging.WARNING]
    assert warnings
    if len(value) > 1:
        assert all(value not in r.getMessage() for r in warnings)


async def test_repeated_header_falls_back(proxied: ProxyEnv, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger=CLIENT_IP_LOGGER)
    async with proxied.client(PROXY_PEER) as client:
        token = await page_csrf(client)
        form = {"csrf_token": token, "identifier": proxied.user.username, "password": _wrong_secret()}
        request = client.build_request("POST", "/login", data=form)
        request.headers = httpx.Headers([*request.headers.multi_items(), (HEADER, CLIENT_A), (HEADER, CLIENT_B)])
        assert (await client.send(request)).status_code == HTTP_UNAUTHORIZED
    assert any("expected exactly 1 value, got 2" in r.getMessage() for r in caplog.records)


# ---------- IPv6 归并 ----------


async def test_ipv6_grouped_by_64(proxied: ProxyEnv) -> None:
    async with (
        proxied.client(PROXY_PEER, IPV6_A1) as a1,
        proxied.client(PROXY_PEER, IPV6_A2) as a2,
        proxied.client(PROXY_PEER, IPV6_OTHER) as other,
    ):
        await _lock_out(proxied, a1)
        assert await _good_login(proxied, a2) == HTTP_TOO_MANY_REQUESTS
        assert await _good_login(proxied, other) == HTTP_REDIRECT


def _request(settings, peer: str, value: str) -> Request:
    app = SimpleNamespace(state=SimpleNamespace(context=SimpleNamespace(settings=settings)))
    scope = {
        "type": "http",
        "headers": [(HEADER.lower().encode(), value.encode())],
        "client": (peer, PEER_PORT),
        "app": app,
    }
    return Request(scope)


def _key(settings, peer: str, value: str) -> str:
    return client_key(_request(settings, peer, value))


def test_client_ip_keeps_full_ipv6_for_audit(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, client_ip_header=HEADER, trusted_proxy_cidrs=PROXY_SUBNET)
    assert client_ip(_request(settings, PROXY_PEER, IPV6_A1)) == IPV6_A1
    assert client_ip(_request(settings, UNTRUSTED_PEER, IPV6_A1)) == UNTRUSTED_PEER


def test_client_key_normalization(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, client_ip_header=HEADER, trusted_proxy_cidrs=f"{PROXY_SUBNET},::1/128")
    assert _key(settings, PROXY_PEER, IPV6_A1) == "2001:db8:1:2::/64"
    assert _key(settings, PROXY_PEER, f"::ffff:{CLIENT_A}") == CLIENT_A
    assert _key(settings, f"::ffff:{PROXY_PEER}", CLIENT_A) == CLIENT_A
    assert _key(settings, "::1", CLIENT_B) == CLIENT_B
    assert _key(settings, PROXY_PEER, f" {CLIENT_A} ") == CLIENT_A
    assert _key(settings, PROXY_PEER, "fe80::1%eth0") == "fe80::/64"
    assert _key(settings, UNTRUSTED_PEER, CLIENT_A) == UNTRUSTED_PEER
    assert _key(settings, "testclient", CLIENT_A) == "testclient"


# ---------- 日历 token 频控 ----------


async def test_calendar_limiter_counts_by_header_ip(proxied: ProxyEnv) -> None:
    async with proxied.client(PROXY_PEER, CLIENT_A) as a, proxied.client(PROXY_PEER, CLIENT_B) as b:
        for _ in range(CALENDAR_MAX_FAILURES):
            assert (await a.get(f"/calendar/{_wrong_secret()}.ics")).status_code == HTTP_NOT_FOUND
        assert (await a.get(f"/calendar/{proxied.calendar_token}.ics")).status_code == HTTP_TOO_MANY_REQUESTS
        assert (await b.get(f"/calendar/{proxied.calendar_token}.ics")).status_code == HTTP_OK


# ---------- 其他按来源计数的频控、审计 ----------


async def _register(client: httpx.AsyncClient) -> int:
    form = {
        "csrf_token": await page_csrf(client, "/register"),
        "invite_code": _wrong_secret(),
        "username": "坏名字",
        "email": f"u{secrets.token_hex(4)}@example.test",
        "nickname": "",
        "password": (value := _wrong_secret()),
        "password_confirm": value,
        "agree": "on",
    }
    return (await client.post("/register", data=form)).status_code


async def _forgot(client: httpx.AsyncClient) -> int:
    form = {"csrf_token": await page_csrf(client, "/forgot-password"), "identifier": f"ghost_{secrets.token_hex(4)}"}
    return (await client.post("/forgot-password", data=form)).status_code


@pytest.mark.parametrize(("limiter", "send"), [("register_ip_limiter", _register), ("forgot_ip_limiter", _forgot)])
async def test_anonymous_limiters_count_by_header_ip(
    proxied: ProxyEnv, monkeypatch: pytest.MonkeyPatch, limiter: str, send: Callable[[httpx.AsyncClient], Any]
) -> None:
    monkeypatch.setattr(auth_routes, limiter, WindowRateLimiter(1))
    async with proxied.client(PROXY_PEER, CLIENT_A) as a, proxied.client(PROXY_PEER, CLIENT_B) as b:
        assert await send(a) != HTTP_TOO_MANY_REQUESTS
        assert await send(a) == HTTP_TOO_MANY_REQUESTS
        assert await send(b) != HTTP_TOO_MANY_REQUESTS
    async with (
        proxied.client(UNTRUSTED_PEER, CLIENT_A) as forged,
        proxied.client(UNTRUSTED_PEER, CLIENT_B) as forged_again,
    ):
        assert await send(forged) != HTTP_TOO_MANY_REQUESTS
        assert await send(forged_again) == HTTP_TOO_MANY_REQUESTS


@pytest.mark.parametrize(
    ("module", "limiter", "path"),
    [
        (settings_routes, "test_mail_ip_limiter", "/settings/mail/test"),
        (admin_routes, "smtp_test_ip_limiter", "/admin/system/smtp/test"),
    ],
)
async def test_mail_test_limiters_count_by_header_ip(
    proxied: ProxyEnv, owner_user: TestUser, monkeypatch: pytest.MonkeyPatch, module: Any, limiter: str, path: str
) -> None:
    seen: list[str] = []

    class RecordingLimiter(WindowRateLimiter):
        def try_acquire(self, key: str) -> bool:
            seen.append(key)
            return False

    monkeypatch.setattr(module, limiter, RecordingLimiter(1))
    for peer, forwarded in ((PROXY_PEER, CLIENT_A), (UNTRUSTED_PEER, CLIENT_B)):
        monkeypatch.setattr(settings_routes.test_mail_limiter, "try_acquire", lambda _key: True)
        async with proxied.client(peer, forwarded) as client:
            csrf = await login_as(client, owner_user)
            await client.post(path, data={"csrf_token": csrf})
    assert seen == [CLIENT_A, UNTRUSTED_PEER]


async def test_audit_records_header_ip_only_from_trusted_proxy(
    proxied: ProxyEnv, session_factory: SessionFactory
) -> None:
    for peer, forwarded in ((PROXY_PEER, CLIENT_A), (UNTRUSTED_PEER, CLIENT_B)):
        async with proxied.client(peer, forwarded) as client:
            assert await _good_login(proxied, client) == HTTP_REDIRECT
    async with session_factory() as session:
        statement = select(AuditLog.client_ip).where(AuditLog.action == AuditAction.LOGIN_SUCCESS).order_by(AuditLog.id)
        assert list(await session.scalars(statement)) == [CLIENT_A, UNTRUSTED_PEER]


# ---------- 各种部署 ----------


class _ComposeLoader(yaml.SafeLoader):
    """compose 的 ``!reset`` 与 ``!override`` 标签不是标准 YAML：前者按空值读，后者按普通列表读。"""


_ComposeLoader.add_constructor("!reset", lambda _loader, _node: None)
_ComposeLoader.add_constructor("!override", lambda loader, node: loader.construct_sequence(node))


def _compose(path: Path) -> dict[str, Any]:
    return yaml.load(path.read_text(encoding="utf-8"), Loader=_ComposeLoader)  # noqa: S506 - SafeLoader 的子类


def _proxy_settings(compose: dict[str, Any]) -> dict[str, str]:
    environment = compose["services"]["app"]["environment"]
    return {
        "client_ip_header": environment["CLIENT_IP_HEADER"],
        "trusted_proxy_cidrs": environment["TRUSTED_PROXY_CIDRS"],
    }


async def _assert_real_client_is_counted(env: ProxyEnv, proxy: str) -> None:
    """经代理来的按真实 IP 分开计数；绕过代理直连、自带同名头的，换多少个伪造值都按对端地址算。"""
    async with env.client(proxy, CLIENT_A) as a, env.client(proxy, CLIENT_B) as b:
        await _lock_out(env, a)
        assert await _good_login(env, b) == HTTP_REDIRECT
    async with env.client(UNTRUSTED_PEER, CLIENT_B) as forged, env.client(UNTRUSTED_PEER, IPV6_A1) as forged_again:
        await _lock_out(env, forged)
        assert await _good_login(env, forged_again) == HTTP_TOO_MANY_REQUESTS
    async with env.client(proxy, CLIENT_B) as b:
        assert await _good_login(env, b) == HTTP_REDIRECT


@pytest.mark.parametrize("path", [EDGEONE_COMPOSE, EXTERNAL_COMPOSE], ids=["server", "node"])
async def test_edgeone_nginx_deployment(make_env, path: Path) -> None:
    """用户 → EdgeOne → nginx → docker 端口映射 → 容器：对端是 default 网络的网关，头是 EO-Connecting-IP。"""
    compose = _compose(path)
    settings = _proxy_settings(compose)
    gateway = compose["networks"]["default"]["ipam"]["config"][0]["gateway"]
    assert settings["client_ip_header"] == HEADER
    assert settings["trusted_proxy_cidrs"] == str(ip_network(gateway))
    await _assert_real_client_is_counted(await make_env(**settings), gateway)


async def test_caddy_deployment(make_env) -> None:
    """用户 → Caddy → 容器：对端是 Caddy 在 edge 网络的固定地址，头由 Caddy 用真实连接地址覆写。"""
    compose = _compose(CADDY_COMPOSE)
    settings = _proxy_settings(compose)
    caddy = compose["services"]["caddy"]["networks"]["edge"]["ipv4_address"]
    assert settings["trusted_proxy_cidrs"] == str(ip_network(caddy))
    # header_up 不带 + 是覆写：客户端自己带的同名头不会进后端
    assert f"header_up {settings['client_ip_header']} {{remote_host}}" in CADDYFILE.read_text(encoding="utf-8")
    await _assert_real_client_is_counted(await make_env(**settings), caddy)
