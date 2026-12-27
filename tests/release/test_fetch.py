"""下载：只走 HTTPS，限制跳转、大小与时长。"""

import io
import urllib.error
import urllib.request
from email.message import Message
from http.client import RemoteDisconnected
from typing import Any

import pytest

from note_cue_release import fetch
from note_cue_release.consts import DOWNLOAD_TIMEOUT_SECONDS, MAX_REDIRECTS
from note_cue_release.errors import FetchError
from note_cue_release.fetch import NoRedirectHandler, create_opener, fetch_file

URL = "https://github.com/example/releases/download/v1.0.0/manifest.json"
ASSET_URL = "https://release-assets.githubusercontent.com/file"
CONTENT = b"content"


class FakeResponse(io.BytesIO):
    """``urlopen`` 返回值的替身。"""

    def __init__(self, body: bytes, status: int = 200, length: str | None = None) -> None:
        super().__init__(body)
        self.status = status
        self.headers = Message()
        if length is not None:
            self.headers["Content-Length"] = length


class FakeOpener:
    """按顺序给出回应；数字与网址表示一次跳转。"""

    def __init__(self, *replies: Any) -> None:
        self.replies = list(replies)
        self.requests: list[urllib.request.Request] = []

    def open(self, fullurl: urllib.request.Request, data: None = None, timeout: float = 0) -> Any:
        """记下请求并给出下一个回应。"""
        assert 0 < timeout <= DOWNLOAD_TIMEOUT_SECONDS
        self.requests.append(fullurl)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def http_error(status: int, location: str | None = None) -> urllib.error.HTTPError:
    headers = Message()
    if location is not None:
        headers["Location"] = location
    return urllib.error.HTTPError(URL, status, "", headers, io.BytesIO())


def test_file_is_returned() -> None:
    opener = FakeOpener(FakeResponse(CONTENT, length=str(len(CONTENT))))
    assert fetch_file(URL, max_bytes=len(CONTENT), opener=opener) == CONTENT


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_allowed_redirect_is_followed(status: int) -> None:
    opener = FakeOpener(http_error(status, "/other"), http_error(status, ASSET_URL), FakeResponse(CONTENT))
    assert fetch_file(URL, max_bytes=100, opener=opener) == CONTENT
    assert [request.full_url for request in opener.requests] == [URL, "https://github.com/other", ASSET_URL]


@pytest.mark.parametrize(
    "location",
    [
        "http://github.com/file",
        "https://evil.test/file",
        "https://github.com.evil.test/file",
        "https://github.com@evil.test/file",
        "https://user:x@github.com/file",
        "file:///etc/passwd",
        "https://github.com:bad/file",
        "https://[broken/file",
    ],
)
def test_other_redirect_is_refused(location: str) -> None:
    opener = FakeOpener(http_error(302, location))
    with pytest.raises(FetchError):
        fetch_file(URL, max_bytes=100, opener=opener)
    assert len(opener.requests) == 1


def test_redirect_count_is_limited() -> None:
    opener = FakeOpener(*(http_error(302, ASSET_URL) for _ in range(MAX_REDIRECTS + 1)), FakeResponse(CONTENT))
    with pytest.raises(FetchError, match="跳转超过"):
        fetch_file(URL, max_bytes=100, opener=opener)


@pytest.mark.parametrize("url", ["http://github.com/a", "ftp://github.com/a", "file:///etc/passwd", "https:///a", ""])
def test_only_https_is_requested(url: str) -> None:
    opener = FakeOpener()
    with pytest.raises(FetchError):
        fetch_file(url, max_bytes=100, opener=opener)
    assert opener.requests == []


@pytest.mark.parametrize("length", [None, "3", "999999"])
def test_oversized_file_is_refused(length: str | None) -> None:
    opener = FakeOpener(FakeResponse(CONTENT, length=length))
    with pytest.raises(FetchError, match="超过"):
        fetch_file(URL, max_bytes=len(CONTENT) - 1, opener=opener)


def test_truncated_file_is_refused() -> None:
    opener = FakeOpener(FakeResponse(CONTENT, length=str(len(CONTENT) + 1)))
    with pytest.raises(FetchError, match="没有传完"):
        fetch_file(URL, max_bytes=100, opener=opener)


@pytest.mark.parametrize(
    "reply",
    [
        http_error(404),
        http_error(302),
        FakeResponse(CONTENT, status=206),
        urllib.error.URLError("unreachable"),
        TimeoutError(),
        RemoteDisconnected(),
    ],
)
def test_transport_problems_are_reported(reply: Any) -> None:
    with pytest.raises(FetchError):
        fetch_file(URL, max_bytes=100, opener=FakeOpener(reply))


def test_slow_transfer_is_abandoned(monkeypatch: pytest.MonkeyPatch) -> None:
    times = iter([0.0, 1.0, DOWNLOAD_TIMEOUT_SECONDS + 1.0])
    monkeypatch.setattr(fetch, "time", type("FakeTime", (), {"monotonic": lambda: next(times)}))
    with pytest.raises(FetchError, match="秒"):
        fetch_file(URL, max_bytes=100, opener=FakeOpener(FakeResponse(CONTENT)))


def test_signed_address_is_not_in_the_message() -> None:
    opener = FakeOpener(http_error(302, f"{ASSET_URL}?signature=abc"), urllib.error.URLError("signature=abc"))
    with pytest.raises(FetchError) as caught:
        fetch_file(URL, max_bytes=100, opener=opener)
    assert "signature" not in str(caught.value)


def test_urllib_does_not_follow_redirects_itself() -> None:
    opener = create_opener()
    handlers = [item for item in opener.handlers if isinstance(item, urllib.request.HTTPRedirectHandler)]
    assert [type(item) for item in handlers] == [NoRedirectHandler]
    assert handlers[0].redirect_request() is None
