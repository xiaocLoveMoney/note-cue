"""出站校验与按用户的 HTTP 客户端：受限网段、DNS 解析、代理解析与脱敏、客户端缓存与换新。

DNS 一律用假解析器，测试不发真实网络请求。
"""

import asyncio
import ipaddress
import secrets

import httpx
import pytest
from socksio.exceptions import ProtocolError

from note_cue.consts.egress_consts import EGRESS_DENY_MESSAGES, INVALID_PROXY_MASK, EgressDenyReason, ProxyScheme
from note_cue.manager import egress
from note_cue.manager.egress import (
    EgressDeniedError,
    EgressPolicy,
    EgressProfile,
    InvalidProxyError,
    UserHttpClients,
    is_blocked_ip,
    mask_proxy_url,
    parse_proxy_url,
)
from tests.fakes import TEST_SECRET_BYTES

PUBLIC_HOST = "api.example.com"
PUBLIC_IP = "93.184.216.34"
REBINDING_HOST = "rebind.example.com"
PRIVATE_HOST = "intranet.example.com"
UNRESOLVABLE_HOST = "missing.example.com"
SLOW_HOST = "slow.example.com"
PROXY_HOST = "proxy.example.com"
PROXY_PORT = 1080
HTTPS_PORT = 443
FAST_DNS_TIMEOUT_SECONDS = 0.01
SLOW_DNS_SECONDS = 1
FIRST_USER_ID = 1
SECOND_USER_ID = 2
THIRD_USER_ID = 3
SMALL_CAPACITY = 2
PROBE_URL = "https://api.example.com/v1/ping"

FAKE_DNS: dict[str, list[str]] = {
    PUBLIC_HOST: [PUBLIC_IP],
    PROXY_HOST: [PUBLIC_IP],
    # 一个公网地址加一个内网地址：任意一个落在受限网段就拒绝
    REBINDING_HOST: [PUBLIC_IP, "10.0.0.8"],
    PRIVATE_HOST: ["fe80::1%en0"],
}


async def fake_resolver(host: str, port: int) -> list[str]:
    if host == SLOW_HOST:
        await asyncio.sleep(SLOW_DNS_SECONDS)
    if host not in FAKE_DNS:
        raise OSError("name not known")
    return FAKE_DNS[host]


@pytest.fixture
def policy() -> EgressPolicy:
    return EgressPolicy(resolver=fake_resolver)


# ---------- 受限网段 ----------


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.1.2.3",
        "172.16.0.1",
        "192.168.1.1",
        "169.254.169.254",
        "100.64.0.1",
        "0.0.0.0",  # noqa: S104 - 被测地址，不是监听地址
        "224.0.0.1",
        "::1",
        "fe80::1",
        "fc00::1",
        "::ffff:127.0.0.1",
        "2002:7f00:1::",
        "2001:0:4136:e378:8000:63bf:f5ff:fffe",
    ],
)
def test_blocked_addresses(address: str) -> None:
    assert is_blocked_ip(ipaddress.ip_address(address))


@pytest.mark.parametrize("address", [PUBLIC_IP, "1.1.1.1", "2606:4700:4700::1111"])
def test_public_addresses(address: str) -> None:
    assert not is_blocked_ip(ipaddress.ip_address(address))


# ---------- check_url / check_host ----------


async def test_public_url_passes(policy: EgressPolicy) -> None:
    await policy.check_url(PROBE_URL, is_trusted=False)
    await policy.check_url(f"http://{PUBLIC_IP}:8080/x", is_trusted=False)


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        ("ftp://api.example.com/", EgressDenyReason.SCHEME),
        ("file:///etc/hosts", EgressDenyReason.SCHEME),
        ("https:///path", EgressDenyReason.HOST),
        ("https://api.example.com:99999/", EgressDenyReason.PORT),
        ("https://api.example.com:0/", EgressDenyReason.PORT),
        ("http://127.0.0.1:3080/", EgressDenyReason.ADDRESS),
        ("http://localhost/", EgressDenyReason.RESOLVE),
        ("http://2130706433/", EgressDenyReason.RESOLVE),
        ("http://[::ffff:10.0.0.1]/", EgressDenyReason.ADDRESS),
        ("http://169.254.169.254/latest/meta-data", EgressDenyReason.ADDRESS),
        ("http://metadata.google.internal/", EgressDenyReason.HOST),
        ("https://rebind.example.com/", EgressDenyReason.ADDRESS),
        ("https://intranet.example.com/", EgressDenyReason.ADDRESS),
        ("https://missing.example.com/", EgressDenyReason.RESOLVE),
    ],
)
async def test_denied_urls(policy: EgressPolicy, url: str, reason: EgressDenyReason) -> None:
    with pytest.raises(EgressDeniedError) as info:
        await policy.check_url(url, is_trusted=False)
    assert info.value.reason == reason
    assert str(info.value) == EGRESS_DENY_MESSAGES[reason]


async def test_url_with_credentials_denied_for_non_owner(policy: EgressPolicy) -> None:
    url = f"https://someone:{secrets.token_urlsafe(TEST_SECRET_BYTES)}@{PUBLIC_HOST}/"
    with pytest.raises(EgressDeniedError) as info:
        await policy.check_url(url, is_trusted=False)
    assert info.value.reason == EgressDenyReason.CREDENTIALS
    await policy.check_url(url, is_trusted=True)


async def test_owner_skips_address_checks(policy: EgressPolicy) -> None:
    await policy.check_url("http://127.0.0.1:3080/", is_trusted=True)
    await policy.check_host("10.0.0.1", HTTPS_PORT, is_trusted=True)
    # 协议与端口仍然检查
    with pytest.raises(EgressDeniedError):
        await policy.check_url("ftp://127.0.0.1/", is_trusted=True)
    with pytest.raises(EgressDeniedError):
        await policy.check_host("10.0.0.1", 0, is_trusted=True)


async def test_denial_message_does_not_leak_address(policy: EgressPolicy) -> None:
    with pytest.raises(EgressDeniedError) as info:
        await policy.check_host(REBINDING_HOST, HTTPS_PORT, is_trusted=False)
    assert "10.0.0.8" not in str(info.value)


async def test_dns_timeout_is_denied(policy: EgressPolicy, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(egress, "DNS_RESOLVE_TIMEOUT_SECONDS", FAST_DNS_TIMEOUT_SECONDS)
    with pytest.raises(EgressDeniedError) as info:
        await policy.check_host(SLOW_HOST, HTTPS_PORT, is_trusted=False)
    assert info.value.reason == EgressDenyReason.RESOLVE


async def test_empty_resolution_is_denied() -> None:
    async def empty(host: str, port: int) -> list[str]:
        return []

    with pytest.raises(EgressDeniedError) as info:
        await EgressPolicy(resolver=empty).check_host(PUBLIC_HOST, HTTPS_PORT, is_trusted=False)
    assert info.value.reason == EgressDenyReason.RESOLVE


# ---------- 代理解析与脱敏 ----------


def test_parse_proxy_with_auth_is_masked() -> None:
    user = "u" + secrets.token_hex(4)
    pw = secrets.token_urlsafe(TEST_SECRET_BYTES)
    raw = f"socks5h://{user}:{pw}@{PROXY_HOST}:{PROXY_PORT}"
    config = parse_proxy_url(raw)
    assert config.scheme == ProxyScheme.SOCKS5H
    assert (config.host, config.port, config.username, config.password) == (PROXY_HOST, PROXY_PORT, user, pw)
    expected_mask = f"socks5h://{PROXY_HOST}:{PROXY_PORT}"
    assert config.masked == expected_mask == mask_proxy_url(raw)
    assert pw not in repr(config) and user not in repr(config)
    proxy = config.to_httpx()
    assert pw not in str(proxy.url)
    assert proxy.raw_auth is not None


def test_parse_ipv6_proxy() -> None:
    config = parse_proxy_url(f"http://[2001:db8::1]:{PROXY_PORT}")
    assert config.host == "2001:db8::1"
    assert config.masked == f"http://[2001:db8::1]:{PROXY_PORT}"


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "proxy.example.com:1080",
        "https://proxy.example.com:1080",
        "socks4://proxy.example.com:1080",
        "socks5://proxy.example.com",
        "socks5://proxy.example.com:0",
        "socks5://proxy.example.com:70000",
        "socks5://proxy.example.com:1080/path",
        "socks5://proxy.example.com:1080?x=1",
        "socks5://:1080",
    ],
)
def test_invalid_proxy(raw: str) -> None:
    with pytest.raises(InvalidProxyError):
        parse_proxy_url(raw)


def test_mask_invalid_proxy_does_not_echo() -> None:
    raw = f"bogus://{secrets.token_urlsafe(TEST_SECRET_BYTES)}"
    assert mask_proxy_url(raw) == INVALID_PROXY_MASK
    assert mask_proxy_url("  ") == ""


async def test_check_proxy(policy: EgressPolicy) -> None:
    await policy.check_proxy(parse_proxy_url(f"socks5://{PROXY_HOST}:{PROXY_PORT}"), is_trusted=False)
    private = parse_proxy_url(f"socks5://127.0.0.1:{PROXY_PORT}")
    with pytest.raises(EgressDeniedError):
        await policy.check_proxy(private, is_trusted=False)
    await policy.check_proxy(private, is_trusted=True)


# ---------- UserHttpClients ----------


class Recorder:
    """假传输层工厂：记录每次建客户端时传入的代理。"""

    def __init__(self) -> None:
        self.proxies: list[httpx.Proxy | None] = []

    def __call__(self, proxy: httpx.Proxy | None) -> httpx.AsyncBaseTransport:
        self.proxies.append(proxy)
        return httpx.MockTransport(lambda request: httpx.Response(204))


class Profiles:
    def __init__(self) -> None:
        self.by_user: dict[int, EgressProfile] = {}

    async def __call__(self, user_id: int) -> EgressProfile:
        return self.by_user.get(user_id, EgressProfile("", is_trusted=False))


def _proxy_url(host: str = PROXY_HOST) -> str:
    return f"socks5h://{host}:{PROXY_PORT}"


async def test_clients_are_cached_and_follow_proxy_changes(policy: EgressPolicy) -> None:
    profiles, recorder = Profiles(), Recorder()
    clients = UserHttpClients(profiles, policy, transport_factory=recorder)
    try:
        direct = await clients.for_user(FIRST_USER_ID)
        assert await clients.for_user(FIRST_USER_ID) is direct
        assert recorder.proxies == [None]
        assert (await direct.get(PROBE_URL)).status_code == 204

        profiles.by_user[FIRST_USER_ID] = EgressProfile(_proxy_url(), is_trusted=False)
        proxied = await clients.for_user(FIRST_USER_ID)
        assert proxied is not direct
        last = recorder.proxies[-1]
        assert last is not None and str(last.url) == _proxy_url()

        other = await clients.for_user(SECOND_USER_ID)
        assert other is not proxied and recorder.proxies[-1] is None

        await clients.invalidate(FIRST_USER_ID)
        assert await clients.for_user(FIRST_USER_ID) is not proxied
    finally:
        await clients.aclose()


async def test_client_capacity_is_bounded(policy: EgressPolicy) -> None:
    recorder = Recorder()
    clients = UserHttpClients(Profiles(), policy, capacity=SMALL_CAPACITY, transport_factory=recorder)
    try:
        first = await clients.for_user(FIRST_USER_ID)
        await clients.for_user(SECOND_USER_ID)
        await clients.for_user(THIRD_USER_ID)
        assert await clients.for_user(FIRST_USER_ID) is not first
    finally:
        await clients.aclose()


async def test_standalone_clients_are_isolated_and_owned_by_caller(policy: EgressPolicy) -> None:
    """独立客户端：同样走代理与地址校验，但每次新建、不跟随跳转、Cookie 不共用，也不随 ``aclose`` 关闭。"""
    profiles = Profiles()
    proxies: list[httpx.Proxy | None] = []

    def redirecting(proxy: httpx.Proxy | None) -> httpx.AsyncBaseTransport:
        proxies.append(proxy)
        headers = {"location": f"https://{PUBLIC_HOST}/next", "set-cookie": "sid=1; Path=/"}
        return httpx.MockTransport(lambda request: httpx.Response(302, headers=headers))

    clients = UserHttpClients(profiles, policy, transport_factory=redirecting)
    shared = await clients.for_user(FIRST_USER_ID)
    first, second = await clients.standalone(FIRST_USER_ID), await clients.standalone(FIRST_USER_ID)
    async with first, second:
        assert len({id(client) for client in (shared, first, second)}) == 3
        assert (await first.get(PROBE_URL)).status_code == 302
        assert first.cookies and not second.cookies and not shared.cookies
        assert await clients.for_user(FIRST_USER_ID) is shared
        await clients.aclose()
        assert shared.is_closed and not first.is_closed

    profiles.by_user[FIRST_USER_ID] = EgressProfile(_proxy_url(), is_trusted=False)
    async with await clients.standalone(FIRST_USER_ID):
        assert proxies[-1] is not None and str(proxies[-1].url) == _proxy_url()
    profiles.by_user[FIRST_USER_ID] = EgressProfile(_proxy_url("127.0.0.1"), is_trusted=False)
    with pytest.raises(EgressDeniedError):
        await clients.standalone(FIRST_USER_ID)


async def test_bad_proxy_settings_raise(policy: EgressPolicy) -> None:
    profiles = Profiles()
    clients = UserHttpClients(profiles, policy, transport_factory=Recorder())
    try:
        profiles.by_user[FIRST_USER_ID] = EgressProfile("not a proxy", is_trusted=False)
        with pytest.raises(InvalidProxyError):
            await clients.for_user(FIRST_USER_ID)
        profiles.by_user[FIRST_USER_ID] = EgressProfile(_proxy_url("127.0.0.1"), is_trusted=False)
        with pytest.raises(EgressDeniedError):
            await clients.for_user(FIRST_USER_ID)
        profiles.by_user[FIRST_USER_ID] = EgressProfile(_proxy_url("127.0.0.1"), is_trusted=True)
        await clients.for_user(FIRST_USER_ID)
    finally:
        await clients.aclose()


async def test_real_proxied_client_ignores_environment(policy: EgressPolicy) -> None:
    profiles = Profiles()
    profiles.by_user[FIRST_USER_ID] = EgressProfile(_proxy_url(), is_trusted=False)
    clients = UserHttpClients(profiles, policy)
    try:
        assert not (await clients.for_user(FIRST_USER_ID)).trust_env
        assert (await clients.for_user(SECOND_USER_ID)).trust_env
    finally:
        await clients.aclose()


async def test_socks_handshake_error_becomes_proxy_error(policy: EgressPolicy) -> None:
    """对端不是 SOCKS5 代理时 socksio 抛的协议错误要转成 httpx.ProxyError，调用方按 HTTPError 能接住。"""

    def broken_proxy(proxy: httpx.Proxy | None) -> httpx.AsyncBaseTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            raise ProtocolError("Malformed reply")

        return httpx.MockTransport(handler)

    profiles = Profiles()
    profiles.by_user[FIRST_USER_ID] = EgressProfile(_proxy_url(), is_trusted=False)
    clients = UserHttpClients(profiles, policy, transport_factory=broken_proxy)
    try:
        client = await clients.for_user(FIRST_USER_ID)
        with pytest.raises(httpx.ProxyError):
            await client.get(f"https://{PUBLIC_HOST}/")
    finally:
        await clients.aclose()
