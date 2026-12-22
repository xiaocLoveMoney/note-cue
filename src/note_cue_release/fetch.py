"""从发布页下载文件：只走 HTTPS，限制跳转的主机、大小与总时长。

跳转由这里逐次核对，不交给 ``urllib`` 自动跟随。``create_opener`` 也供更新程序访问管理后台与网站时使用。
"""

import io
import socket
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from functools import partial
from http.client import HTTPException, HTTPResponse, HTTPSConnection
from typing import Any, Protocol
from urllib.parse import SplitResult, urljoin, urlsplit

from note_cue_release.consts import DOWNLOAD_TIMEOUT_SECONDS, MAX_REDIRECTS, REDIRECT_HOSTS
from note_cue_release.errors import FetchError

_HTTPS_SCHEME = "https"
_HTTP_OK = 200
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_CHUNK_BYTES = 64 * 1024
# identity：不接受压缩传输，大小上限才等于实际收到的字节数
_REQUEST_HEADERS = {"User-Agent": "note-cue", "Accept-Encoding": "identity"}

_request_expired = partial(TimeoutError, "请求超过了总时限")
_download_expired = partial(FetchError, f"下载超过 {DOWNLOAD_TIMEOUT_SECONDS} 秒")


class Opener(Protocol):
    """``urllib.request.OpenerDirector`` 中用到的部分。"""

    def open(self, fullurl: urllib.request.Request, data: None = None, timeout: float = ...) -> Any:
        """发出请求；3xx 与 4xx、5xx 都抛 ``HTTPError``。"""


class NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """不跟随跳转：3xx 按 ``HTTPError`` 抛出，由调用方决定去不去。"""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        """返回空值表示不跳转。"""
        return None


class _DeadlineReader(io.RawIOBase):
    """从套接字读取，每次最多等到截止时间。"""

    def __init__(self, raw: io.RawIOBase, sock: socket.socket, deadline: float) -> None:
        super().__init__()
        self._raw = raw
        self._sock = sock
        self._deadline = deadline

    def readable(self) -> bool:
        """总是可读。"""
        return True

    def readinto(self, buffer: Any) -> int | None:
        """读取一次；过了截止时间抛 ``TimeoutError``。"""
        self._sock.settimeout(_seconds_until(self._deadline))
        return self._raw.readinto(buffer)

    def close(self) -> None:
        """同时关闭底层的读取对象，套接字才会真正关闭。"""
        self._raw.close()
        super().close()


class _DeadlineResponse(HTTPResponse):
    """响应头与正文都受同一个截止时间约束的响应。"""

    def __init__(self, sock: socket.socket, *args: Any, deadline: float, **kwargs: Any) -> None:
        super().__init__(sock, *args, **kwargs)
        self.fp = io.BufferedReader(_DeadlineReader(self.fp.detach(), sock, deadline))


class _DeadlineConnection(HTTPSConnection):
    """把 ``timeout`` 当作整个请求的总时限。

    标准库的 ``timeout`` 只限制单次读写：对方每隔几秒回一个字节，就能让一次请求拖上几十个小时。
    """

    def __init__(self, host: str, *, timeout: float, **kwargs: Any) -> None:
        super().__init__(host, timeout=timeout, **kwargs)
        self._deadline = time.monotonic() + timeout
        self._create_connection = self._connect_any
        self.response_class = partial(_DeadlineResponse, deadline=self._deadline)

    def _connect_any(self, address: tuple[str, int], _: float, source_address: Any = None) -> socket.socket:
        """逐个尝试域名的各个地址，合计不超过截止时间；随后的握手只能用剩下的时间。"""
        last_error: OSError | None = None
        for *_, target in socket.getaddrinfo(*address, type=socket.SOCK_STREAM):
            try:
                sock = socket.create_connection(target[:2], _seconds_until(self._deadline), source_address)
                sock.settimeout(_seconds_until(self._deadline))
                return sock
            except OSError as error:
                last_error = error
        raise last_error if last_error is not None else OSError("域名没有可用的地址")


class _DeadlineHandler(urllib.request.HTTPSHandler):
    """用 ``_DeadlineConnection`` 发 HTTPS 请求。"""

    def https_open(self, req: urllib.request.Request) -> Any:
        """发出请求，证书按系统设置校验。"""
        return self.do_open(_DeadlineConnection, req, context=self._context)


def create_opener() -> urllib.request.OpenerDirector:
    """发 HTTPS 请求的对象：不跟随跳转，``open`` 的 ``timeout`` 是从连接到读完正文的总时限。"""
    return urllib.request.build_opener(NoRedirectHandler, _DeadlineHandler)


def _seconds_until(deadline: float, create_error: Callable[[], Exception] = _request_expired) -> float:
    """离截止时间还有多少秒；已经过了就抛 ``create_error`` 建的异常。"""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise create_error()
    return remaining


def fetch_file(url: str, *, max_bytes: int, opener: Opener | None = None) -> bytes:
    """下载一个文件。

    Args:
        url: HTTPS 地址。跳转目标只能是这个地址自己的主机，或 ``REDIRECT_HOSTS`` 里的主机。
        max_bytes: 允许的最大字节数，超过就放弃。
        opener: 发请求的对象，必须不自动跟随跳转；默认用 ``create_opener``，证书按系统设置校验。

    Returns:
        文件内容。

    Raises:
        FetchError: 地址不允许、跳转过多、超长、超时、没传完，或网络与 HTTP 错误。
    """
    active_opener = opener if opener is not None else create_opener()
    deadline = time.monotonic() + DOWNLOAD_TIMEOUT_SECONDS
    allowed_hosts = frozenset({_require_https(url).hostname, *REDIRECT_HOSTS})
    current_url = url
    for _ in range(MAX_REDIRECTS + 1):
        body, location = _request(active_opener, current_url, max_bytes, deadline)
        if body is not None:
            return body
        try:
            current_url = urljoin(current_url, location)
        except ValueError as error:
            raise FetchError("跳转地址格式不对") from error
        if _require_https(current_url).hostname not in allowed_hosts:
            raise FetchError("下载地址跳转到了不允许的主机")
    raise FetchError(f"跳转超过 {MAX_REDIRECTS} 次")


def _require_https(url: str) -> SplitResult:
    try:
        parts = urlsplit(url)
        has_valid_port = parts.port is None or parts.port > 0
    except ValueError as error:
        raise FetchError("下载地址格式不对") from error
    if parts.scheme != _HTTPS_SCHEME or not parts.hostname or not has_valid_port:
        raise FetchError("下载地址必须以 https:// 开头")
    if parts.username is not None or parts.password is not None:
        raise FetchError("下载地址里不能带用户名或口令")
    return parts


def _request(opener: Opener, url: str, max_bytes: int, deadline: float) -> tuple[bytes | None, str]:
    """请求一次：成功时返回内容，遇到跳转时返回空值与目标地址。"""
    try:
        request = urllib.request.Request(url, headers=_REQUEST_HEADERS)  # noqa: S310 -- 已核对只走 HTTPS
        with opener.open(request, timeout=_seconds_until(deadline, _download_expired)) as response:
            if response.status != _HTTP_OK:
                raise FetchError(f"下载失败：HTTP {response.status}")
            return _read_body(response, max_bytes, deadline), ""
    except urllib.error.HTTPError as error:
        error.close()
        location = error.headers.get("Location") if error.headers else None
        if error.code in _REDIRECT_STATUSES and location:
            return None, location
        raise FetchError(f"下载失败：HTTP {error.code}") from error
    except (OSError, HTTPException, ValueError) as error:
        # 跳转后的地址可能带临时签名，错误信息里只写类型，不写地址
        raise FetchError(f"下载失败：{type(error).__name__}") from error


def _read_body(response: Any, max_bytes: int, deadline: float) -> bytes:
    declared = response.headers.get("Content-Length")
    body = bytearray()
    while chunk := response.read(min(_CHUNK_BYTES, max_bytes + 1 - len(body))):
        body += chunk
        if len(body) > max_bytes:
            raise FetchError(f"文件超过 {max_bytes} 字节")
        _seconds_until(deadline, _download_expired)
    # 连接提前断开时 read 只是返回空，不会报错
    if declared is not None and declared != str(len(body)):
        raise FetchError("文件没有传完")
    return bytes(body)
