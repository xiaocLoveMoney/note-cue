"""学习平台共用部分：网络层的白名单、跳转、Cookie、大小限制，会话序列化与取值工具。"""

import asyncio
import gzip
import json
import secrets
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
import pytest

from note_cue.clock import now_millis
from note_cue.consts.study_consts import StudyPlatform
from note_cue.consts.time_consts import MILLIS_PER_DAY
from note_cue.manager.study import http_session
from note_cue.manager.study.chaoxing_client import ChaoxingClient
from note_cue.manager.study.factory import build_study_client
from note_cue.manager.study.http_session import (
    MAX_REDIRECTS,
    CookieStore,
    HostPolicy,
    RedirectBlockedError,
    ResponseTooLargeError,
    StudyHttp,
    ensure_ok,
)
from note_cue.manager.study.parsing import PLATFORM_TZ, clean_text, parse_moment, platform_millis, stable_id, to_int
from note_cue.manager.study.session import dump_session, load_session
from note_cue.manager.study.types import (
    PageChangedError,
    PlatformUnreachableError,
    StudyCookie,
    StudyCredential,
    StudySession,
)
from note_cue.manager.study.unipus_client import UnipusClient
from tests.fixtures.study.fake_platform import FakePlatform, html, no_sleep, redirect

POLICY = HostPolicy(frozenset({"a.example.com", "b.example.com"}), "example.com")
START = "https://a.example.com/start"


def open_web(platform: FakePlatform, *cookies: StudyCookie) -> StudyHttp:
    return StudyHttp(platform.client(), POLICY, cookies, sleep=no_sleep)


def cookie_header(request: httpx.Request) -> str:
    return request.headers.get("cookie", "")


def millis(text: str) -> int:
    return int(datetime.fromisoformat(text).replace(tzinfo=PLATFORM_TZ).timestamp() * 1000)


@pytest.mark.parametrize(
    "url",
    [
        "https://evil.example.org/",
        "https://a.example.com.evil.org/",
        "https://evil.com/a.example.com",
        "https://a.example.com:8443/",
        "https://user:pw@a.example.com/",
        "https://a.example.com@evil.org/",
        "ftp://a.example.com/",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "http://a.example.com:8080/",
        "https://c.example.com/",
        "https://127.0.0.1/",
    ],
)
async def test_refuses_address_outside_whitelist(url: str) -> None:
    platform = FakePlatform({"a.example.com/start": redirect(url)})
    web = open_web(platform)
    with pytest.raises(RedirectBlockedError):
        await web.get(url)
    assert platform.requests == []
    # 跳转目标同样要过白名单
    with pytest.raises(RedirectBlockedError) as caught:
        await web.get(START)
    assert len(platform.requests) == 1
    assert "://" not in str(caught.value)


async def test_plain_http_redirect_is_upgraded() -> None:
    platform = FakePlatform({"a.example.com/start": redirect("http://b.example.com/x"), "b.example.com/x": html("ok")})
    response = await open_web(platform).get(START)
    assert response.text() == "ok"
    assert [str(r.url) for r in platform.requests] == [START, "https://b.example.com/x"]


async def test_follows_at_most_ten_redirects() -> None:
    def hop(request: httpx.Request) -> httpx.Response:
        left = int(request.url.params["left"])
        return redirect(f"/hop?left={left - 1}") if left else html("done")

    platform = FakePlatform({"a.example.com/hop": hop})
    web = open_web(platform)
    done = await web.get("https://a.example.com/hop", params={"left": str(MAX_REDIRECTS)})
    assert done.text() == "done"
    with pytest.raises(RedirectBlockedError):
        await web.get("https://a.example.com/hop", params={"left": str(MAX_REDIRECTS + 1)})


async def test_post_becomes_get_and_drops_body_and_headers() -> None:
    platform = FakePlatform({"a.example.com/start": redirect("https://b.example.com/x"), "b.example.com/x": html("ok")})
    await open_web(platform).post_form(START, {"k": "v"}, headers={"X-Extra": "1"})
    first, second = platform.requests
    assert (first.method, first.content, first.headers["x-extra"]) == ("POST", b"k=v", "1")
    assert (second.method, second.content) == ("GET", b"")
    assert "x-extra" not in second.headers
    assert "content-type" not in second.headers


@pytest.mark.parametrize("status", [307, 308])
async def test_never_resends_body_on_redirect(status: int) -> None:
    platform = FakePlatform({"a.example.com/start": redirect("https://b.example.com/x", status=status)})
    with pytest.raises(RedirectBlockedError):
        await open_web(platform).post_form(START, {"k": "v"})
    assert len(platform.requests) == 1


async def test_collects_cookies_on_every_hop_and_scopes_them() -> None:
    platform = FakePlatform(
        {
            "a.example.com/start": redirect(
                "https://b.example.com/x",
                "host=1; Path=/",
                "shared=2; Domain=.example.com; Path=/; Secure; HttpOnly",
                "deep=3; Domain=example.com; Path=/only/here",
                "foreign=4; Domain=evil.org",
                "tld=5; Domain=com",
                "sibling=6; Domain=b.example.com",
            ),
            "b.example.com/x": html("ok"),
            "b.example.com/only/here/y": html("ok"),
            "b.example.com/only/hereafter": html("ok"),
            "a.example.com/z": html("ok"),
        }
    )
    web = open_web(platform)
    await web.get(START)
    assert cookie_header(platform.requests[1]) == "shared=2"
    await web.get("https://b.example.com/only/here/y")
    assert cookie_header(platform.requests[2]) == "deep=3; shared=2"
    await web.get("https://b.example.com/only/hereafter")
    assert cookie_header(platform.requests[3]) == "shared=2"
    await web.get("https://a.example.com/z")
    assert set(cookie_header(platform.requests[4]).split("; ")) == {"host=1", "shared=2"}
    assert {c.name for c in web.cookies.snapshot()} == {"host", "shared", "deep"}


async def test_client_cookies_do_not_leak_into_platform_requests() -> None:
    platform = FakePlatform({"a.example.com/start": html("ok")})
    client = platform.client()
    client.cookies.set("mine", "1", domain="a.example.com")
    await StudyHttp(client, POLICY, sleep=no_sleep).get(START)
    assert cookie_header(platform.requests[0]) == ""


def test_cookie_expiry_and_deletion() -> None:
    store = CookieStore(POLICY)
    url = httpx.URL("https://a.example.com/dir/page")
    store.store(url, ["a=1; Max-Age=60", "b=1; Expires=Thu, 01 Jan 2099 00:00:00 GMT", "c=1", "bad", "=x", "d=\x01"])
    found = {c.name: c for c in store.snapshot()}
    assert set(found) == {"a", "b", "c"}
    assert found["c"].path == "/dir"
    assert found["c"].expires_at is None
    assert found["b"].expires_at < now_millis() + 401 * MILLIS_PER_DAY
    store.store(url, ["a=; Max-Age=0", "b=; Expires=Thu, 01-Jan-1970 00:00:10 GMT"])
    assert [c.name for c in store.snapshot()] == ["c"]


def test_saved_cookies_of_other_domains_are_dropped() -> None:
    own = StudyCookie("a", "1", "example.com")
    foreign = StudyCookie("b", "2", "evilexample.com")
    expired = StudyCookie("c", "3", "example.com", expires_at=1)
    store = CookieStore(POLICY, (own, foreign, expired))
    assert store.header_for(httpx.URL("https://b.example.com/")) == "a=1"


@pytest.mark.parametrize("encoding", ["gzip, gzip", "br", "gzip,deflate"])
async def test_rejects_nested_or_unrequested_compression(encoding: str) -> None:
    async def chunks():
        yield b"x"

    reply = lambda _: httpx.Response(200, content=chunks(), headers={"content-encoding": encoding})  # noqa: E731
    with pytest.raises(ResponseTooLargeError):
        await open_web(FakePlatform({"a.example.com/start": reply})).get(START)


async def test_reads_single_gzip() -> None:
    reply = httpx.Response(200, content=gzip.compress(b"hello"), headers={"content-encoding": "gzip"})
    platform = FakePlatform({"a.example.com/start": lambda _: reply})
    assert (await open_web(platform).get(START)).text() == "hello"


async def test_limits_response_size() -> None:
    async def chunks():
        for _ in range(100):
            yield b"x" * 10

    platform = FakePlatform(
        {
            "a.example.com/start": html("x" * 101),
            "a.example.com/stream": lambda _: httpx.Response(200, content=chunks()),
        }
    )
    web = open_web(platform)
    with pytest.raises(ResponseTooLargeError):
        await web.get(START, max_bytes=100)
    # 没有 Content-Length 时边读边数
    with pytest.raises(ResponseTooLargeError):
        await web.get("https://a.example.com/stream", max_bytes=100)


async def test_network_errors_hide_address() -> None:
    marker = secrets.token_hex(8)
    error = httpx.ConnectError(f"failed https://a.example.com/start?enc={marker}")
    with pytest.raises(PlatformUnreachableError) as caught:
        await open_web(FakePlatform({"a.example.com/start": error})).get(START)
    assert marker not in str(caught.value)
    assert caught.value.__suppress_context__


async def test_slow_exchange_times_out(monkeypatch: pytest.MonkeyPatch) -> None:
    async def endless():
        while True:
            await asyncio.sleep(0.01)
            yield b"x"

    monkeypatch.setattr(http_session, "EXCHANGE_TIMEOUT_SECONDS", 0.05)
    platform = FakePlatform({"a.example.com/start": lambda _: httpx.Response(200, content=endless())})
    with pytest.raises(PlatformUnreachableError):
        await open_web(platform).get(START)


async def test_paces_requests() -> None:
    waits: list[float] = []

    async def record(seconds: float) -> None:
        waits.append(seconds)

    platform = FakePlatform({"a.example.com/start": html("ok")})
    web = StudyHttp(platform.client(), POLICY, sleep=record)
    await web.get(START)
    assert waits == []
    await web.get(START)
    assert 0 < waits[0] <= http_session.REQUEST_INTERVAL_SECONDS


@pytest.mark.parametrize(
    ("status", "error"),
    [
        (500, PlatformUnreachableError),
        (503, PlatformUnreachableError),
        (429, PlatformUnreachableError),
        (403, PlatformUnreachableError),
        (412, PlatformUnreachableError),
        (202, PlatformUnreachableError),
        (404, PageChangedError),
    ],
)
async def test_status_classification(status: int, error: type[Exception]) -> None:
    response = await open_web(FakePlatform({"a.example.com/start": html("", status)})).get(START)
    with pytest.raises(error):
        ensure_ok(response)


async def test_response_repr_and_json_error_hide_content() -> None:
    marker = secrets.token_hex(8)
    web = open_web(FakePlatform({"a.example.com/start": html(marker)}))
    response = await web.get(START, params={"enc": marker})
    assert marker not in repr(response)
    with pytest.raises(PageChangedError) as caught:
        response.json()
    assert marker not in str(caught.value)
    assert caught.value.__suppress_context__


def test_session_round_trip() -> None:
    cookies = (
        StudyCookie("a", secrets.token_hex(8), "example.com", "/x", 123, True, True),
        StudyCookie("b", "中文;", "b.example.com"),
    )
    session = StudySession(cookies, "10001")
    text = dump_session(session)
    assert load_session(text) == session
    assert ": " not in text
    assert json.loads(text)["v"] == 1
    assert load_session(dump_session(StudySession())) == StudySession()


@pytest.mark.parametrize(
    "text",
    [
        "",
        "not json {marker}",
        "[]",
        '{"v":2,"u":"","c":[]}',
        '{"v":1,"u":1,"c":[]}',
        '{"v":1,"u":"","c":[["{marker}"]]}',
        '{"v":1,"u":"","c":[["a","{marker}","d","/","soon",0,0]]}',
        '{"v":1,"u":"","c":[["a","{marker}","d","/",true,0,0]]}',
    ],
)
def test_session_rejects_unknown_format(text: str) -> None:
    marker = secrets.token_hex(8)
    with pytest.raises(ValueError, match="格式") as caught:
        load_session(text.replace("{marker}", marker))
    assert marker not in str(caught.value)


def test_credentials_never_show_in_repr() -> None:
    account, phrase, value = (secrets.token_hex(8) for _ in range(3))
    shown = repr(StudyCredential(account, phrase)) + repr(StudySession((StudyCookie("a", value, "d"),), account))
    assert not any(part in shown for part in (account, phrase, value))


async def test_factory_builds_each_platform() -> None:
    async with httpx.AsyncClient() as http:
        chaoxing = build_study_client(StudyPlatform.CHAOXING, http, ZoneInfo("Asia/Tokyo"))
        assert isinstance(chaoxing, ChaoxingClient)
        assert callable(chaoxing.start_qr)
        assert isinstance(build_study_client(StudyPlatform.UNIPUS, http, ZoneInfo("Asia/Tokyo")), UnipusClient)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2027-01-02 23:59", millis("2027-01-02T23:59")),
        ("2027-01-02 23:59:59", millis("2027-01-02T23:59")),
        ("2027-1-2 24:00", millis("2027-01-03T00:00")),
        (1798732800, 1798732800000),
        ("1798732800", 1798732800000),
        (1798732800123, 1798732800000),
        (32503651200, None),
        (0, None),
        ("", None),
        (None, None),
        (True, None),
        ("2027-02-30 10:00", None),
        ("明天", None),
    ],
)
def test_parse_moment(value: object, expected: int | None) -> None:
    assert parse_moment(value) == expected


@pytest.mark.parametrize("parts", [(9999, 12, 31, 24, 0), (1, 1, 1, 0, 0), (0, 1, 1, 0, 0), (2026, 2, 30, 0, 0)])
def test_impossible_dates_do_not_raise(parts: tuple[int, int, int, int, int]) -> None:
    assert platform_millis(*parts) is None


def test_lenient_values() -> None:
    assert clean_text("  a\n b\x00\ud800 ", 10) == "a b"
    assert clean_text("abcdef", 3) == "abc"
    assert clean_text({"a": 1}, 10) == ""
    assert [stable_id(v) for v in (12, "u1", "course-v2:a+b", "../x", "a/b", "", None, True, 1.5)] == [
        "12",
        "u1",
        "course-v2:a+b",
        "",
        "",
        "",
        "",
        "",
        "",
    ]
    assert [to_int(v) for v in ("-1", 2, 2.0, 2.5, "2.5", None, True, "9" * 30, "²")] == [
        -1,
        2,
        2,
        None,
        None,
        None,
        None,
        None,
        None,
    ]
