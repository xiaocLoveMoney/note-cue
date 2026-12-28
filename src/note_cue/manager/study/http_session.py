"""两个学习平台共用的网络层：域名白名单、手工跟踪跳转、Cookie 管理、响应限大小。

平台的响应（跳转地址、Cookie、作业链接）都是不可信输入，所以：

- 只访问写死的 https 主机；跳转逐跳校验，最多 ``MAX_REDIRECTS`` 跳。平台给的 ``http://`` 地址改用 https 访问，
  不会真的发出明文请求。
- Cookie 自己保存，按域名、路径、有效期匹配后才发送。请求直接用 ``httpx.Request`` 构造，不经过
  ``AsyncClient.build_request``，客户端自带的 Cookie 与默认请求头不会混进来。
- 异常文本只写固定说明与错误类名。底层异常可能带完整地址，``raise ... from None`` 就是为了不让它进日志。
"""

import asyncio
import json
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from http import HTTPStatus
from typing import Any
from urllib.parse import urlencode

import httpx

from note_cue.clock import now_millis
from note_cue.consts.time_consts import MILLIS_PER_SECOND
from note_cue.manager.study.types import PageChangedError, PlatformUnreachableError, StudyCookie

MAX_REDIRECTS = 10
DEFAULT_MAX_BYTES = 4 * 1024 * 1024
"""单个响应解压后的大小上限；已知最大的页面约 260 KB。"""
REQUEST_TIMEOUT_SECONDS = 15.0
"""连接、读、写各阶段的超时。"""
EXCHANGE_TIMEOUT_SECONDS = 25.0
"""一跳（含读完正文）的总时限，防止对端一点一点地发。"""
REQUEST_INTERVAL_SECONDS = 0.3
"""相邻两次请求的最小间隔，不给平台添负担。"""

MAX_COOKIES = 100
MAX_COOKIE_BYTES = 4096
MAX_COOKIE_LIFETIME_MILLIS = 400 * 24 * 3600 * MILLIS_PER_SECOND
"""Cookie 有效期上限（与浏览器一致），顺带避免离谱的 ``Max-Age`` 溢出。"""
MAX_AGE_DIGITS = 12
DELETE_CHAR = "\x7f"

HTTPS_SCHEME = "https"
HTTP_SCHEME = "http"
HTTPS_PORT = 443
HTTP_PORT = 80
ROOT_PATH = "/"
DEFAULT_CHARSET = "utf-8"
FORM_CONTENT_TYPE = "application/x-www-form-urlencoded; charset=UTF-8"
JSON_CONTENT_TYPE = "application/json; charset=UTF-8"
AJAX_HEADERS = {"X-Requested-With": "XMLHttpRequest"}
ALLOWED_ENCODINGS = frozenset({"", "identity", "gzip", "deflate"})
"""只收单层压缩。"""
BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/142.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Accept-Encoding": "gzip, deflate",
}
"""学习通会把非浏览器 UA 的登录请求 302 到错误页。"""

REDIRECT_STATUSES = frozenset(
    {
        HTTPStatus.MOVED_PERMANENTLY,
        HTTPStatus.FOUND,
        HTTPStatus.SEE_OTHER,
        HTTPStatus.TEMPORARY_REDIRECT,
        HTTPStatus.PERMANENT_REDIRECT,
    }
)
BODY_KEEPING_REDIRECTS = frozenset({HTTPStatus.TEMPORARY_REDIRECT, HTTPStatus.PERMANENT_REDIRECT})
"""会把请求体原样再发一次的跳转；请求体里可能有登录报文，一律不跟。"""
THROTTLED_STATUSES = frozenset(
    {
        HTTPStatus.ACCEPTED,
        HTTPStatus.FORBIDDEN,
        HTTPStatus.REQUEST_TIMEOUT,
        HTTPStatus.PRECONDITION_FAILED,
        HTTPStatus.TOO_MANY_REQUESTS,
    }
)
"""限流或防火墙拦截：学习通的风控会返回 202、403、412。"""

Sleep = Callable[[float], Awaitable[None]]


class RedirectBlockedError(PageChangedError):
    """跳转到白名单以外、跳转过多，或跳转会重发请求体。"""


class ResponseTooLargeError(PageChangedError):
    """响应超过大小上限。"""


@dataclass(frozen=True, slots=True)
class HostPolicy:
    """一个平台允许访问的范围。"""

    hosts: frozenset[str]
    """允许访问的主机名，整个匹配。"""
    cookie_domain: str
    """平台的主域名；``Domain`` 不在它之下的 Cookie 一律丢弃。"""


@dataclass(frozen=True, slots=True)
class StudyResponse:
    """跟完跳转后的响应。地址与正文不参与 ``repr``。"""

    status: int
    url: httpx.URL = field(repr=False)
    content_type: str
    charset: str
    body: bytes = field(repr=False)

    @property
    def host(self) -> str:
        """最终落在哪个主机。"""
        return self.url.host

    @property
    def path(self) -> str:
        """最终地址的路径。"""
        return self.url.path

    def text(self) -> str:
        """按响应声明的编码解码；编码不认识时按 UTF-8，非法字节用替换符。"""
        try:
            return self.body.decode(self.charset, errors="replace")
        except LookupError:
            return self.body.decode(DEFAULT_CHARSET, errors="replace")

    def json(self) -> Any:
        """解析 JSON。平台常把 JSON 标成 ``text/html``，所以不看 ``Content-Type``。

        Raises:
            PageChangedError: 不是 JSON。
        """
        try:
            return json.loads(self.text())
        except (ValueError, RecursionError):
            # JSONDecodeError 带着整个响应正文，不能留在异常链里
            raise PageChangedError("响应不是 JSON") from None


def _is_same_or_subdomain(host: str, domain: str) -> bool:
    return host == domain or host.endswith(f".{domain}")


def _default_cookie_path(path: str) -> str:
    """RFC 6265 5.1.4：没写 ``Path`` 时取请求路径的上一级。"""
    head = path.rpartition(ROOT_PATH)[0]
    return head if head.startswith(ROOT_PATH) else ROOT_PATH


def _is_path_match(request_path: str, cookie_path: str) -> bool:
    if request_path == cookie_path:
        return True
    prefix = cookie_path if cookie_path.endswith(ROOT_PATH) else f"{cookie_path}{ROOT_PATH}"
    return request_path.startswith(prefix)


def _has_control_char(text: str) -> bool:
    return any(char < " " or char == DELETE_CHAR for char in text)


def _expiry_millis(attributes: Mapping[str, str], now: int) -> int | None:
    """``Max-Age`` 优先于 ``Expires``；都没有或解析不了时为 None（会话 Cookie）。"""
    latest = now + MAX_COOKIE_LIFETIME_MILLIS
    max_age = attributes.get("max-age", "")
    digits = max_age.removeprefix("-")
    if digits.isascii() and digits.isdigit() and len(digits) <= MAX_AGE_DIGITS:
        return min(now + int(max_age) * MILLIS_PER_SECOND, latest)
    expires = attributes.get("expires", "")
    if not expires:
        return None
    try:
        return min(int(parsedate_to_datetime(expires).timestamp() * MILLIS_PER_SECOND), latest)
    except (ValueError, TypeError, OverflowError):
        return None


class CookieStore:
    """一次登录或同步用的 Cookie。"""

    def __init__(self, policy: HostPolicy, cookies: Iterable[StudyCookie] = ()) -> None:
        """
        Args:
            policy: 平台的访问范围。
            cookies: 上次保存的 Cookie；域名不属于这个平台的会丢弃。
        """
        self._policy = policy
        self._cookies: dict[tuple[str, str, str], StudyCookie] = {}
        for cookie in cookies:
            if _is_same_or_subdomain(cookie.domain, policy.cookie_domain):
                self._put(cookie)

    def store(self, url: httpx.URL, headers: Iterable[str]) -> None:
        """收下一次响应的全部 ``Set-Cookie``。

        Args:
            url: 这次请求的地址。
            headers: 各条 ``Set-Cookie`` 的值。
        """
        now = now_millis()
        for header in headers:
            cookie = self._parse(url, header, now)
            if cookie is None:
                continue
            if cookie.expires_at is not None and cookie.expires_at <= now:
                self._cookies.pop((cookie.domain, cookie.path, cookie.name), None)
                continue
            self._put(cookie)

    def header_for(self, url: httpx.URL) -> str:
        """这个地址该带的 ``Cookie`` 请求头；没有时为空串。"""
        now = now_millis()
        matched = [cookie for cookie in self._cookies.values() if self._is_sendable(cookie, url, now)]
        matched.sort(key=lambda cookie: len(cookie.path), reverse=True)
        return "; ".join(f"{cookie.name}={cookie.value}" for cookie in matched)

    def snapshot(self) -> tuple[StudyCookie, ...]:
        """当前没过期的全部 Cookie。"""
        now = now_millis()
        return tuple(c for c in self._cookies.values() if c.expires_at is None or c.expires_at > now)

    def value_of(self, *names: str) -> str:
        """按先后顺序找第一个有值的 Cookie；都没有时为空串。"""
        for name in names:
            for cookie in self.snapshot():
                if cookie.name == name and cookie.value:
                    return cookie.value
        return ""

    def _put(self, cookie: StudyCookie) -> None:
        key = (cookie.domain, cookie.path, cookie.name)
        self._cookies.pop(key, None)
        while len(self._cookies) >= MAX_COOKIES:
            del self._cookies[next(iter(self._cookies))]
        self._cookies[key] = cookie

    def _parse(self, url: httpx.URL, header: str, now: int) -> StudyCookie | None:
        pair, *rest = header.split(";")
        name, separator, value = pair.partition("=")
        name, value = name.strip(), value.strip()
        is_oversized = len(name) + len(value) > MAX_COOKIE_BYTES
        if not separator or not name or is_oversized or _has_control_char(name + value):
            return None
        attributes: dict[str, str] = {}
        for item in rest:
            key, _, content = item.partition("=")
            attributes[key.strip().lower()] = content.strip()
        domain = attributes.get("domain", "").lstrip(".").lower()
        if domain and not self._is_domain_allowed(url.host, domain):
            return None
        path = attributes.get("path", "")
        return StudyCookie(
            name=name,
            value=value,
            domain=domain or url.host,
            path=path if path.startswith(ROOT_PATH) else _default_cookie_path(url.path),
            expires_at=_expiry_millis(attributes, now),
            is_host_only=not domain,
            is_secure="secure" in attributes,
        )

    def _is_domain_allowed(self, host: str, domain: str) -> bool:
        is_own = _is_same_or_subdomain(host, domain)
        return is_own and _is_same_or_subdomain(domain, self._policy.cookie_domain)

    @staticmethod
    def _is_sendable(cookie: StudyCookie, url: httpx.URL, now: int) -> bool:
        if cookie.expires_at is not None and cookie.expires_at <= now:
            return False
        if cookie.is_secure and url.scheme != HTTPS_SCHEME:
            return False
        is_host = url.host == cookie.domain
        if not is_host and (cookie.is_host_only or not url.host.endswith(f".{cookie.domain}")):
            return False
        return _is_path_match(url.path, cookie.path)


class StudyHttp:
    """一次登录或同步的网络会话。不自动重试。"""

    def __init__(
        self,
        http: httpx.AsyncClient,
        policy: HostPolicy,
        cookies: Iterable[StudyCookie] = (),
        *,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        """
        Args:
            http: 上层按用户的出口代理建好的客户端；由上层关闭。
            policy: 允许访问的主机与 Cookie 主域名。
            cookies: 已有的登录 Cookie。
            sleep: 等待函数，测试里可替换。
        """
        self._http = http
        self._policy = policy
        self._sleep = sleep
        self._last_sent_at: float | None = None
        self.cookies = CookieStore(policy, cookies)

    async def get(
        self,
        url: str,
        *,
        params: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
        max_bytes: int = DEFAULT_MAX_BYTES,
    ) -> StudyResponse:
        """GET，跟完跳转。

        Args:
            url: 完整地址。
            params: 追加的查询参数。
            headers: 额外的请求头；跳到别的主机时不再带。
            max_bytes: 响应大小上限。

        Raises:
            PlatformUnreachableError: 网络错误或超时。
            PageChangedError: 地址或跳转不在白名单、跳转过多、响应过大。
        """
        full = f"{url}{'&' if '?' in url else '?'}{urlencode(params)}" if params else url
        return await self._request("GET", full, headers or {}, None, max_bytes)

    async def post_form(
        self, url: str, form: Mapping[str, str], *, headers: Mapping[str, str] | None = None
    ) -> StudyResponse:
        """POST 表单。参数、异常同 ``get``。"""
        merged = {"Content-Type": FORM_CONTENT_TYPE, **(headers or {})}
        return await self._request("POST", url, merged, urlencode(form).encode(), DEFAULT_MAX_BYTES)

    async def post_json(
        self, url: str, payload: Mapping[str, Any], *, headers: Mapping[str, str] | None = None
    ) -> StudyResponse:
        """POST JSON。参数、异常同 ``get``。"""
        merged = {"Content-Type": JSON_CONTENT_TYPE, **(headers or {})}
        content = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
        return await self._request("POST", url, merged, content, DEFAULT_MAX_BYTES)

    async def _request(
        self, method: str, raw_url: str, headers: Mapping[str, str], content: bytes | None, max_bytes: int
    ) -> StudyResponse:
        url = self._checked_url(raw_url)
        await self._pace()
        for _ in range(MAX_REDIRECTS + 1):
            response, location = await self._exchange(method, url, headers, content, max_bytes)
            if not location:
                return response
            if content is not None and response.status in BODY_KEEPING_REDIRECTS:
                raise RedirectBlockedError("跳转会重发请求体")
            target = self._checked_url(location, base=url)
            if target.host != url.host:
                headers = {}
            elif content is not None:
                headers = {k: v for k, v in headers.items() if k.lower() != "content-type"}
            method, content, url = "GET", None, target
        raise RedirectBlockedError("跳转次数过多")

    async def _pace(self) -> None:
        now = time.monotonic()
        if self._last_sent_at is not None:
            wait = self._last_sent_at + REQUEST_INTERVAL_SECONDS - now
            if wait > 0:
                await self._sleep(wait)
        self._last_sent_at = time.monotonic()

    def _checked_url(self, raw: str, base: httpx.URL | None = None) -> httpx.URL:
        try:
            url = base.join(raw) if base is not None else httpx.URL(raw)
        except (httpx.InvalidURL, ValueError, TypeError):
            raise RedirectBlockedError("地址无法解析") from None
        if url.scheme == HTTP_SCHEME and url.port in (None, HTTP_PORT):
            url = url.copy_with(scheme=HTTPS_SCHEME, port=None)
        is_plain = not url.userinfo and url.port in (None, HTTPS_PORT)
        if url.scheme != HTTPS_SCHEME or not is_plain or url.host not in self._policy.hosts:
            raise RedirectBlockedError("地址不在允许的范围内")
        return url

    async def _exchange(
        self, method: str, url: httpx.URL, headers: Mapping[str, str], content: bytes | None, max_bytes: int
    ) -> tuple[StudyResponse, str]:
        """发一跳；返回响应与要跟的跳转地址（不用跟时为空串）。"""
        merged: dict[str, str | bytes] = {**BROWSER_HEADERS, **headers}
        cookie = self.cookies.header_for(url)
        if cookie:
            merged["Cookie"] = cookie.encode()
        timeout = httpx.Timeout(REQUEST_TIMEOUT_SECONDS).as_dict()
        request = httpx.Request(method, url, headers=merged, content=content, extensions={"timeout": timeout})
        try:
            async with asyncio.timeout(EXCHANGE_TIMEOUT_SECONDS):
                raw = await self._http.send(request, stream=True, auth=None, follow_redirects=False)
                try:
                    self.cookies.store(url, raw.headers.get_list("set-cookie"))
                    location = raw.headers.get("location", "") if raw.status_code in REDIRECT_STATUSES else ""
                    body = b"" if location else await _read_limited(raw, max_bytes)
                finally:
                    await raw.aclose()
        except httpx.InvalidURL:
            # 不跟随跳转时 httpx 也会先解析 Location，遇到不像地址的内容在这里抛错
            raise RedirectBlockedError("跳转地址无法解析") from None
        except (httpx.HTTPError, TimeoutError) as e:
            raise PlatformUnreachableError(f"请求平台失败（{type(e).__name__}）") from None
        content_type = raw.headers.get("content-type", "")
        charset = raw.charset_encoding or DEFAULT_CHARSET
        return StudyResponse(raw.status_code, url, content_type, charset, body), location


async def _read_limited(response: httpx.Response, max_bytes: int) -> bytes:
    encoding = response.headers.get("content-encoding", "").strip().lower()
    if encoding not in ALLOWED_ENCODINGS:
        # 逐层放大的压缩内容在数字节之前就会占满内存；没有要过的编码也不收
        raise ResponseTooLargeError("响应的压缩方式不在允许的范围内")
    declared = response.headers.get("content-length", "")
    if declared.isascii() and declared.isdigit() and int(declared) > max_bytes:
        raise ResponseTooLargeError("响应过大")
    chunks: list[bytes] = []
    size = 0
    async for chunk in response.aiter_bytes():
        size += len(chunk)
        if size > max_bytes:
            raise ResponseTooLargeError("响应过大")
        chunks.append(chunk)
    return b"".join(chunks)


def ensure_ok(response: StudyResponse) -> None:
    """检查状态码；401 由各平台先自行判断成会话失效。

    Raises:
        PlatformUnreachableError: 5xx、限流或被防火墙拦截。
        PageChangedError: 其余非 200。
    """
    if response.status == HTTPStatus.OK:
        return
    if response.status >= HTTPStatus.INTERNAL_SERVER_ERROR or response.status in THROTTLED_STATUSES:
        raise PlatformUnreachableError(f"平台返回 HTTP {response.status}")
    raise PageChangedError(f"平台返回 HTTP {response.status}")
