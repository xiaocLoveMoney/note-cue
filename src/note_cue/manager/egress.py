"""出站地址校验与按用户的 HTTP 客户端。

普通用户能填的服务地址（模型接口、Bark、个人 SMTP 主机、出口代理）是服务端请求伪造的入口：
``EgressPolicy`` 在保存时和每次使用前把地址解析成全部 IP，任何一个落在内网、本机、链路本地、
云元数据、组播、保留段就拒绝。owner（``is_trusted``）只做语法检查。

``UserHttpClients`` 按用户当前的出口代理给出 ``httpx.AsyncClient``：配了代理就只走代理，
代理不通时请求报错，不回落直连；系统级流量（系统 SMTP、LLBot WebUI、账号邮件）不从这里取客户端。

防 DNS 重绑定：非 owner 的客户端用 ``PinnedNetworkBackend``，每次建 TCP 连接时自己解析一次、校验、
再按这个 IP 连接，不让底层库另行解析；``Host`` 头与 TLS 的 SNI 仍是原主机名（httpcore 取自请求地址，
与连接用的 IP 无关）。配了代理时 TCP 连接只连代理，钉住的就是代理主机；目标主机由代理去连。
个人 SMTP 同理，见 ``resolve_allowed`` 与 ``manager.mailer``。
"""

import asyncio
import ipaddress
import logging
import socket
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import SplitResult, unquote, urlsplit

import httpcore
import httpx
from socksio.exceptions import SOCKSError

from note_cue.consts.egress_consts import (
    ALLOWED_SERVICE_SCHEMES,
    BLOCKED_NETWORKS,
    BLOCKED_PORTS,
    DEFAULT_PORTS,
    DNS_RESOLVE_TIMEOUT_SECONDS,
    EGRESS_DENY_MESSAGES,
    INVALID_PROXY_MASK,
    INVALID_PROXY_MESSAGE,
    IPV6_HOST_FORMAT,
    MAX_ALLOWED_PORT,
    MAX_USER_HTTP_CLIENTS,
    METADATA_HOSTNAMES,
    MIN_ALLOWED_PORT,
    PROXY_MASK_FORMAT,
    RETIRED_CLIENT_CLOSE_DELAY_SECONDS,
    ROOT_PATH,
    USER_HTTP_TIMEOUT_SECONDS,
    EgressDenyReason,
    ProxyScheme,
)
from note_cue.consts.setting_consts import MAX_PROXY_URL_LENGTH

logger = logging.getLogger(__name__)

IpAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
Resolver = Callable[[str, int], Awaitable[list[str]]]
"""``(host, port) -> 解析出的全部 IP 文本``；解析失败抛 ``OSError``。测试里可替换成假解析器。"""
TransportFactory = Callable[[httpx.Proxy | None], httpx.AsyncBaseTransport]
"""``(代理或 None) -> 传输层``；测试里用它注入假传输层并断言请求是否经代理。"""
SCOPE_ID_SEPARATOR = "%"
POOL_BACKEND_ATTRIBUTE = "_network_backend"
"""httpcore 连接池里保存网络后端的属性名（见 ``PinnedHTTPTransport``）。"""
SOCKS_HANDSHAKE_FAILED_MESSAGE = "代理握手失败：对端不是可用的 SOCKS5 代理"


class EgressError(Exception):
    """出站相关错误的基类。"""


class EgressDeniedError(EgressError):
    """地址不合规。``str(e)`` 是可直接展示的中文提示，不含解析出的 IP。

    Attributes:
        reason: 被拒原因。
    """

    def __init__(self, reason: EgressDenyReason) -> None:
        super().__init__(EGRESS_DENY_MESSAGES[reason])
        self.reason = reason


class InvalidProxyError(EgressError):
    """代理地址的语法不合法。``str(e)`` 可直接展示，不回显原地址。"""

    def __init__(self) -> None:
        super().__init__(INVALID_PROXY_MESSAGE)


@dataclass(frozen=True, slots=True)
class ProxyConfig:
    """解析后的出口代理。认证信息（``username`` 与口令字段）不参与 repr，没有时为空串。

    Attributes:
        scheme: ``http`` / ``socks5`` / ``socks5h``。
        host: 主机名或 IP（IPv6 不带方括号）。
        port: 端口，必须在地址里写明。
    """

    scheme: ProxyScheme
    host: str
    port: int
    username: str = field(default="", repr=False)
    password: str = field(default="", repr=False)

    @property
    def masked(self) -> str:
        """脱敏后的 ``协议://主机:端口``，用于页面与日志。"""
        return PROXY_MASK_FORMAT.format(scheme=self.scheme.value, host=_url_host(self.host), port=self.port)

    def to_httpx(self) -> httpx.Proxy:
        """转成 ``httpx.Proxy``，认证信息单独传，不拼进 URL。"""
        auth = (self.username, self.password) if self.username or self.password else None
        return httpx.Proxy(self.masked, auth=auth)


@dataclass(frozen=True, slots=True)
class EgressProfile:
    """某个用户当前的出站设置，由 ``UserHttpClients`` 的提供者按需读取。

    Attributes:
        proxy_url: 解密后的整条代理地址，空串表示不走代理。不参与 repr。
        is_trusted: 是否 owner；为真时代理主机不做内网校验。
    """

    proxy_url: str = field(repr=False)
    is_trusted: bool


def _url_host(host: str) -> str:
    return IPV6_HOST_FORMAT.format(host=host) if ":" in host else host


def _split(url: str) -> SplitResult:
    try:
        parts = urlsplit(url.strip())
        _ = parts.port  # 端口非数字或越界时 urllib 在这里抛 ValueError
    except ValueError as e:
        raise EgressDeniedError(EgressDenyReason.PORT) from e
    return parts


def parse_proxy_url(raw: str) -> ProxyConfig:
    """解析出口代理地址。

    只接受 ``http://`` ``socks5://`` ``socks5h://``，必须写明端口，不允许路径、查询串与片段。

    Args:
        raw: 用户填写的整条地址，可带 ``user:pass@``。

    Returns:
        解析结果。

    Raises:
        InvalidProxyError: 任何一项不合规。
    """
    text = raw.strip()
    if not text or len(text) > MAX_PROXY_URL_LENGTH:
        raise InvalidProxyError()
    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError as e:
        raise InvalidProxyError() from e
    scheme = parts.scheme.lower()
    has_extra = parts.path not in ("", ROOT_PATH) or bool(parts.query) or bool(parts.fragment)
    if scheme not in set(ProxyScheme) or not parts.hostname or port is None or has_extra:
        raise InvalidProxyError()
    if not MIN_ALLOWED_PORT <= port <= MAX_ALLOWED_PORT:
        raise InvalidProxyError()
    user = unquote(parts.username or "")
    pw = unquote(parts.password or "")
    return ProxyConfig(ProxyScheme(scheme), parts.hostname, port, user, pw)


def mask_proxy_url(raw: str) -> str:
    """把代理地址脱敏成 ``协议://主机:端口``；无法解析时返回固定占位文本，不回显原文。

    Args:
        raw: 整条代理地址。

    Returns:
        可展示、可写日志的文本；空串原样返回。
    """
    if not raw.strip():
        return ""
    try:
        return parse_proxy_url(raw).masked
    except InvalidProxyError:
        return INVALID_PROXY_MASK


def is_blocked_ip(ip: IpAddress) -> bool:
    """IP 是否落在受限网段（含 IPv4 映射、6to4、Teredo 里嵌入的 IPv4）。"""
    if isinstance(ip, ipaddress.IPv6Address):
        embedded = ip.ipv4_mapped or ip.sixtofour or (ip.teredo[1] if ip.teredo else None)
        if embedded is not None and is_blocked_ip(embedded):
            return True
    special = ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast
    special = special or ip.is_reserved or ip.is_unspecified
    return special or any(ip in network for network in BLOCKED_NETWORKS if network.version == ip.version)


async def _resolve_with_getaddrinfo(host: str, port: int) -> list[str]:
    infos = await asyncio.to_thread(socket.getaddrinfo, host, port, type=socket.SOCK_STREAM)
    return [str(info[4][0]) for info in infos]


class EgressPolicy:
    """出站地址校验。无状态，全局一个实例即可。"""

    def __init__(self, resolver: Resolver | None = None) -> None:
        """
        Args:
            resolver: 域名解析函数，默认在线程池里调 ``socket.getaddrinfo``。
        """
        self._resolver = resolver or _resolve_with_getaddrinfo

    async def check_url(self, url: str, *, is_trusted: bool) -> None:
        """校验模型接口、Bark 服务等 HTTP 服务地址。

        Args:
            url: 完整地址。
            is_trusted: 用户是否 owner；为真时只做语法检查。

        Raises:
            EgressDeniedError: 协议、主机、端口不合规，带了账号口令，或解析到受限网段。
        """
        parts = _split(url)
        scheme = parts.scheme.lower()
        if scheme not in ALLOWED_SERVICE_SCHEMES:
            raise EgressDeniedError(EgressDenyReason.SCHEME)
        if not parts.hostname:
            raise EgressDeniedError(EgressDenyReason.HOST)
        # 显式写的 0 端口也要交给 check_host 拒绝，不能当作「没写端口」
        port = DEFAULT_PORTS[scheme] if parts.port is None else parts.port
        if is_trusted:
            return
        if parts.username is not None or parts.password is not None:
            raise EgressDeniedError(EgressDenyReason.CREDENTIALS)
        await self.check_host(parts.hostname, port, is_trusted=False)

    async def check_host(self, host: str, port: int, *, is_trusted: bool) -> None:
        """校验主机与端口（个人 SMTP 主机、代理主机等非 HTTP 服务）。

        Args:
            host: 主机名或 IP，IPv6 可带方括号。
            port: 端口。
            is_trusted: 用户是否 owner；为真时只检查主机非空与端口范围。

        Raises:
            EgressDeniedError: 主机为空、端口越界，或任一解析结果落在受限网段。
        """
        name = host.strip().strip("[]").rstrip(".").lower()
        if not name:
            raise EgressDeniedError(EgressDenyReason.HOST)
        if not MIN_ALLOWED_PORT <= port <= MAX_ALLOWED_PORT or port in BLOCKED_PORTS:
            raise EgressDeniedError(EgressDenyReason.PORT)
        if is_trusted:
            return
        if name in METADATA_HOSTNAMES:
            raise EgressDeniedError(EgressDenyReason.HOST)
        for address in await self._resolve(name, port):
            if is_blocked_ip(address):
                raise EgressDeniedError(EgressDenyReason.ADDRESS)

    async def resolve_allowed(self, host: str, port: int, *, is_trusted: bool) -> str:
        """解析一次并校验，返回应当连接的地址：之后按这个 IP 连接，不再让底层库重新解析（防 DNS 重绑定）。

        Args:
            host: 主机名或 IP，IPv6 可带方括号。
            port: 端口。
            is_trusted: 用户是否 owner；为真时不解析，原样返回主机名。

        Returns:
            校验通过的 IP 文本（解析出多个时取第一个；全部都已校验）；owner 返回原主机名。

        Raises:
            EgressDeniedError: 主机为空、端口越界，或任一解析结果落在受限网段。
        """
        await self.check_host(host, port, is_trusted=True)
        name = host.strip().strip("[]").rstrip(".").lower()
        if is_trusted:
            return name
        if name in METADATA_HOSTNAMES:
            raise EgressDeniedError(EgressDenyReason.HOST)
        addresses = await self._resolve(name, port)
        if any(is_blocked_ip(address) for address in addresses):
            raise EgressDeniedError(EgressDenyReason.ADDRESS)
        return str(addresses[0])

    async def check_proxy(self, proxy: ProxyConfig, *, is_trusted: bool) -> None:
        """校验代理主机（语法已由 ``parse_proxy_url`` 保证）。

        Raises:
            EgressDeniedError: 代理主机解析到受限网段。
        """
        await self.check_host(proxy.host, proxy.port, is_trusted=is_trusted)

    async def _resolve(self, name: str, port: int) -> list[IpAddress]:
        try:
            return [ipaddress.ip_address(name)]
        except ValueError:
            logger.debug("host is not an ip literal, resolving")
        try:
            texts = await asyncio.wait_for(self._resolver(name, port), DNS_RESOLVE_TIMEOUT_SECONDS)
            addresses = [ipaddress.ip_address(text.split(SCOPE_ID_SEPARATOR, 1)[0]) for text in texts]
        except (OSError, TimeoutError, ValueError) as e:
            raise EgressDeniedError(EgressDenyReason.RESOLVE) from e
        if not addresses:
            raise EgressDeniedError(EgressDenyReason.RESOLVE)
        return addresses


class PinnedNetworkBackend(httpcore.AsyncNetworkBackend):
    """httpcore 网络后端：建 TCP 连接前用 ``EgressPolicy`` 解析并校验，再按校验通过的 IP 连接。

    httpcore 在 ``connect_tcp`` 之后另行用请求地址里的主机名做 TLS 握手（SNI 与证书校验），``Host`` 头也来自
    请求地址，所以换成 IP 连接不影响这两样。校验不通过时抛 ``httpcore.ConnectError``，httpx 会把它转成
    ``httpx.ConnectError``（调用方本来就按 ``httpx.HTTPError`` 处理）。
    """

    def __init__(
        self, policy: "EgressPolicy", *, is_trusted: bool, inner: httpcore.AsyncNetworkBackend | None = None
    ) -> None:
        """
        Args:
            policy: 出站校验。
            is_trusted: 是否 owner；为真时不解析、不校验，原样交给底层后端。
            inner: 真正建连接的后端，默认 ``httpcore.AnyIOBackend``；测试里可注入假后端。
        """
        self._policy = policy
        self._is_trusted = is_trusted
        self._inner = inner or httpcore.AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        """解析、校验、按 IP 连接。

        Raises:
            httpcore.ConnectError: 地址不被允许，或底层连接失败。
        """
        try:
            address = await self._policy.resolve_allowed(host, port, is_trusted=self._is_trusted)
        except EgressDeniedError as e:
            raise httpcore.ConnectError(f"egress denied: {e.reason.value}") from e
        return await self._inner.connect_tcp(
            address, port, timeout=timeout, local_address=local_address, socket_options=socket_options
        )

    async def connect_unix_socket(
        self, path: str, timeout: float | None = None, socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None
    ) -> httpcore.AsyncNetworkStream:
        """不允许 Unix 套接字（用户的出站请求只走 TCP）。

        Raises:
            httpcore.ConnectError: 总是。
        """
        raise httpcore.ConnectError("unix sockets are not allowed for user egress")

    async def sleep(self, seconds: float) -> None:
        """重试退避时的等待，交给底层后端。"""
        await self._inner.sleep(seconds)


class PinnedHTTPTransport(httpx.AsyncHTTPTransport):
    """``httpx.AsyncHTTPTransport``，底层连接池换成 ``PinnedNetworkBackend``（直连、HTTP 代理、SOCKS 代理都适用）。

    httpx 0.28/0.29 的 ``AsyncHTTPTransport`` 不接受 ``network_backend`` 参数，但它创建的三种 httpcore 连接池
    （``AsyncConnectionPool`` / ``AsyncHTTPProxy`` / ``AsyncSOCKSProxy``）建连接时都用 ``_network_backend``。
    这里在构造后替换它；``tests/test_egress_pinning.py`` 断言这个属性存在，升级 httpx / httpcore 时会第一时间发现。
    """

    def __init__(self, backend: PinnedNetworkBackend, **kwargs: Any) -> None:
        """
        Args:
            backend: 钉住地址的网络后端。
            kwargs: 原样传给 ``httpx.AsyncHTTPTransport``（如 ``proxy``、``trust_env``）。

        Raises:
            AttributeError: httpx / httpcore 内部结构变了（连接池没有 ``_network_backend``）。
        """
        super().__init__(**kwargs)
        pool = self._pool
        if not hasattr(pool, POOL_BACKEND_ATTRIBUTE):
            raise AttributeError(f"httpcore pool has no {POOL_BACKEND_ATTRIBUTE}; check httpx/httpcore upgrade")
        setattr(pool, POOL_BACKEND_ATTRIBUTE, backend)


class _ProxyErrorTransport(httpx.AsyncBaseTransport):
    """把 SOCKS 握手阶段的协议错误转成 ``httpx.ProxyError``。

    对端不是 SOCKS5 代理（或应答残缺）时 socksio 抛 ``SOCKSError``，httpx 不会把它包装成自己的异常；
    不转换的话，按 ``httpx.HTTPError`` 捕获的调用方（设置页测试代理、Bark 推送）会漏掉它，请求直接 500。
    """

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self._inner = inner

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        """转发请求；SOCKS 协议错误改抛 ``httpx.ProxyError``（不带对端应答内容）。"""
        try:
            return await self._inner.handle_async_request(request)
        except SOCKSError as e:
            raise httpx.ProxyError(SOCKS_HANDSHAKE_FAILED_MESSAGE, request=request) from e

    async def aclose(self) -> None:
        """关闭内层传输层。"""
        await self._inner.aclose()


@dataclass(slots=True)
class _CachedClient:
    profile: EgressProfile = field(repr=False)
    """建客户端时的代理与身份；owner 转让后只有身份变，也要重建，否则内网代理的许可会一直有效。"""
    client: httpx.AsyncClient


class UserHttpClients:
    """按用户缓存的 HTTP 客户端，跟随该用户的代理设置。

    模型客户端（``AsyncOpenAI(http_client=…)``）与 ``BarkNotifier`` 都从这里取客户端。
    设置变化时换新客户端，旧的延迟关闭；总数超过上限按最近使用淘汰。
    """

    def __init__(
        self,
        profile_provider: Callable[[int], Awaitable[EgressProfile]],
        policy: EgressPolicy,
        *,
        capacity: int = MAX_USER_HTTP_CLIENTS,
        timeout: float = USER_HTTP_TIMEOUT_SECONDS,
        transport_factory: TransportFactory | None = None,
    ) -> None:
        """
        Args:
            profile_provider: ``user_id -> EgressProfile``，通常是 ``UserSettingsService.get_egress_profile``。
            policy: 出站校验，用来检查代理主机。
            capacity: 缓存客户端的上限。
            timeout: 客户端默认超时（秒）。
            transport_factory: 测试注入假传输层；为空时由 httpx 按代理自建传输层。
        """
        self._profile_provider = profile_provider
        self._policy = policy
        self._capacity = capacity
        self._timeout = timeout
        self._transport_factory = transport_factory
        self._clients: OrderedDict[int, _CachedClient] = OrderedDict()
        self._lock = asyncio.Lock()
        self._closing: set[asyncio.Task[None]] = set()

    async def for_user(self, user_id: int) -> httpx.AsyncClient:
        """取该用户当前代理设置对应的客户端（没配代理是直连客户端）。

        调用方不要关闭返回的客户端，生命周期由本对象管理。

        Raises:
            InvalidProxyError: 保存的代理地址无法解析。
            EgressDeniedError: 非 owner 的代理主机指向受限网段。
        """
        profile = await self._profile_provider(user_id)
        async with self._lock:
            cached = self._clients.get(user_id)
            if cached is not None and cached.profile == profile:
                self._clients.move_to_end(user_id)
                return cached.client
            client = await self._build(profile)
            if cached is not None:
                self._retire(cached.client)
            self._clients[user_id] = _CachedClient(profile, client)
            while len(self._clients) > self._capacity:
                _, evicted = self._clients.popitem(last=False)
                self._retire(evicted.client)
            return client

    async def standalone(self, user_id: int) -> httpx.AsyncClient:
        """按该用户当前的代理设置新建一个独立的客户端：不缓存、不跟随跳转，Cookie 不与其他请求共用。

        代理与地址校验同 ``for_user``。调用方负责关闭，``aclose`` 不管它。

        Raises:
            InvalidProxyError: 保存的代理地址无法解析。
            EgressDeniedError: 非 owner 的代理主机指向受限网段。
        """
        client = await self._build(await self._profile_provider(user_id))
        client.follow_redirects = False
        return client

    async def invalidate(self, user_id: int) -> None:
        """丢弃该用户的客户端（保存或清除代理后调用，下次取时重建）。"""
        async with self._lock:
            cached = self._clients.pop(user_id, None)
            if cached is not None:
                self._retire(cached.client)

    async def aclose(self) -> None:
        """关闭全部客户端（含等待延迟关闭的），应用退出时调用。"""
        async with self._lock:
            clients = [cached.client for cached in self._clients.values()]
            self._clients.clear()
        closing = list(self._closing)
        for task in closing:
            task.cancel()
        await asyncio.gather(*closing, return_exceptions=True)
        for client in clients:
            await client.aclose()

    async def _build(self, profile: EgressProfile) -> httpx.AsyncClient:
        proxy: httpx.Proxy | None = None
        if profile.proxy_url:
            config = parse_proxy_url(profile.proxy_url)
            await self._policy.check_proxy(config, is_trusted=profile.is_trusted)
            proxy = config.to_httpx()
        if self._transport_factory is not None:
            transport = self._transport_factory(proxy)
            if proxy is not None:
                transport = _ProxyErrorTransport(transport)
            return httpx.AsyncClient(transport=transport, timeout=self._timeout)
        backend = PinnedNetworkBackend(self._policy, is_trusted=profile.is_trusted)
        if proxy is None:
            return httpx.AsyncClient(transport=PinnedHTTPTransport(backend), timeout=self._timeout)
        # 配了代理就不读环境变量里的代理设置，保证只走用户的代理；钉住的是代理主机
        transport = _ProxyErrorTransport(PinnedHTTPTransport(backend, proxy=proxy, trust_env=False))
        return httpx.AsyncClient(transport=transport, timeout=self._timeout, trust_env=False)

    def _retire(self, client: httpx.AsyncClient) -> None:
        task = asyncio.create_task(self._close_later(client))
        self._closing.add(task)
        task.add_done_callback(self._closing.discard)

    @staticmethod
    async def _close_later(client: httpx.AsyncClient) -> None:
        try:
            await asyncio.sleep(RETIRED_CLIENT_CLOSE_DELAY_SECONDS)
        finally:
            await client.aclose()
