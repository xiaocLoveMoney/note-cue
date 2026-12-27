"""管理后台的接口：正文、状态码与令牌的去向。"""

import io
import json
import secrets
import urllib.error
import urllib.request
from email.message import Message
from typing import Any

import pytest

from note_cue_node.errors import HubError, HubRejectedError, InstallCodeError
from note_cue_node.hub_client import HubClient
from note_cue_node.state import ReleaseTarget
from note_cue_release.fetch import NoRedirectHandler, create_opener

from .conftest import HUB_URL, TOKEN_BYTES


class FakeResponse(io.BytesIO):
    """``urlopen`` 返回值的替身。"""

    status = 200


class FakeOpener:
    """给出固定回应，记下请求。"""

    def __init__(self, reply: Any) -> None:
        self.reply = reply
        self.requests: list[urllib.request.Request] = []

    def open(self, fullurl: urllib.request.Request, data: None = None, timeout: float = 0) -> Any:
        """记下请求并给出回应。"""
        assert timeout > 0
        self.requests.append(fullurl)
        if isinstance(self.reply, Exception):
            raise self.reply
        return FakeResponse(self.reply if isinstance(self.reply, bytes) else json.dumps(self.reply).encode())


def http_error(status: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(HUB_URL, status, "", Message(), io.BytesIO(b"{}"))


@pytest.fixture
def token() -> str:
    return secrets.token_urlsafe(TOKEN_BYTES)


def test_register(token: str) -> None:
    code = secrets.token_urlsafe(TOKEN_BYTES)
    opener = FakeOpener({"node_token": token})
    assert HubClient(HUB_URL, opener).register(code, "arm64") == token
    request = opener.requests[0]
    assert (request.full_url, request.get_method()) == (f"{HUB_URL}/api/node/register", "POST")
    assert json.loads(request.data) == {"token": code, "arch": "arm64"}  # type: ignore[arg-type]
    assert request.get_header("Content-type") == "application/json"


def test_heartbeat(token: str) -> None:
    opener = FakeOpener({"protocol": 1, "recommended": {"version": "v1.2.3", "sequence": 9}})
    assert HubClient(HUB_URL, opener).heartbeat(token, {"protocol": 1}) == ReleaseTarget("v1.2.3", 9)
    request = opener.requests[0]
    assert request.full_url == f"{HUB_URL}/api/node/heartbeat"
    assert request.get_header("Authorization") == f"Bearer {token}"
    opener.reply = {"protocol": 1, "recommended": None}
    assert HubClient(HUB_URL, opener).heartbeat(token, {}) is None


def test_refusals_are_told_apart(token: str) -> None:
    with pytest.raises(InstallCodeError):
        HubClient(HUB_URL, FakeOpener(http_error(403))).register(token, "arm64")
    with pytest.raises(HubRejectedError):
        HubClient(HUB_URL, FakeOpener(http_error(401))).heartbeat(token, {})


@pytest.mark.parametrize("status", [302, 307, 403, 404, 413, 422, 429, 500, 502])
def test_other_statuses_mean_unavailable(token: str, status: int) -> None:
    with pytest.raises(HubError) as caught:
        HubClient(HUB_URL, FakeOpener(http_error(status))).heartbeat(token, {})
    assert not isinstance(caught.value, HubRejectedError)


@pytest.mark.parametrize(
    "reply",
    [
        urllib.error.URLError("x"),
        TimeoutError(),
        b"",
        b"<html>",
        b"x" * 20_000,
        {"protocol": 2, "recommended": None},
        {"protocol": 1},
        {"protocol": 1, "recommended": None, "command": "reboot"},
        {"protocol": 1, "recommended": {"version": "v1.2.3", "sequence": 9, "url": "https://evil.test"}},
        {"protocol": 1, "recommended": {"version": "../../x", "sequence": 9}},
        {"protocol": 1, "recommended": {"version": "v1.2.3", "sequence": "9"}},
        {"protocol": 1, "recommended": {"version": "v1.2.3", "sequence": 10**9}},
    ],
    ids=range(12),
)
def test_unusable_replies(token: str, reply: Any) -> None:
    with pytest.raises(HubError) as caught:
        HubClient(HUB_URL, FakeOpener(reply)).heartbeat(token, {})
    assert not isinstance(caught.value, HubRejectedError)
    assert token not in str(caught.value)


@pytest.mark.parametrize("reply", [{}, {"node_token": "short"}, {"node_token": 1}, {"node_token": "a b" * 20}])
def test_unusable_registration_reply(token: str, reply: Any) -> None:
    with pytest.raises(HubError):
        HubClient(HUB_URL, FakeOpener(reply)).register(token, "arm64")


def test_default_opener_does_not_follow_redirects() -> None:
    """跟随跳转会把令牌带到别的主机；没有总时限时，慢速响应能长期占住更新程序（见 ``tests/release``）。"""
    handlers = HubClient(HUB_URL)._opener.handlers  # type: ignore[attr-defined]
    redirecting = [item for item in handlers if isinstance(item, urllib.request.HTTPRedirectHandler)]
    assert [type(item) for item in redirecting] == [NoRedirectHandler]
    assert [type(item) for item in handlers] == [type(item) for item in create_opener().handlers]
