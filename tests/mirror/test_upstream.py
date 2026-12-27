"""上游的版本列表与公钥名单。"""

import json
import logging
from typing import Any

import pytest

from note_cue_mirror import upstream
from note_cue_mirror.consts import MAX_RELEASE_PAGE_BYTES
from note_cue_mirror.errors import UpstreamError
from note_cue_mirror.upstream import has_signing_key, list_versions

from .conftest import API_URL, FakeUpstream, SigningKey


def release(tag: str, *, draft: bool = False, prerelease: bool = False) -> dict[str, Any]:
    return {"tag_name": tag, "draft": draft, "prerelease": prerelease, "other": "ignored"}


@pytest.fixture
def source(signing_key: SigningKey) -> FakeUpstream:
    """只用到版本列表的上游。"""
    return FakeUpstream(signing_key)


@pytest.mark.parametrize(
    ("text", "expected"),
    [("", False), ("# 占位\n\n  # 缩进的注释\n", False), ("# 说明\nsigner key\n", True), ("  signer key", True)],
)
def test_signing_key_is_detected(text: str, expected: bool) -> None:
    assert has_signing_key(text) is expected


def test_only_formal_versions_are_listed(source: FakeUpstream) -> None:
    source.releases = [
        release("v1.3.0"),
        release("v1.4.0-rc.1"),
        release("v1.2.0", prerelease=True),
        release("v1.1.0", draft=True),
        release("1.0.0"),
        release("v01.0.0"),
        release("v1.0.0\n"),
        release("../../etc"),
        release("v1.0.0"),
        release("v1.3.0"),
    ]
    assert list_versions(API_URL, source.fetch) == ("v1.3.0", "v1.0.0")


def test_no_releases_is_not_an_error(source: FakeUpstream) -> None:
    assert list_versions(API_URL, source.fetch) == ()


def test_all_pages_are_read(source: FakeUpstream) -> None:
    source.releases = [release(f"v1.{number}.0") for number in range(250)]
    assert len(list_versions(API_URL, source.fetch)) == 250
    assert source.requests == [f"{API_URL}?per_page=100&page={page}" for page in (1, 2, 3)]


def test_page_count_is_limited(
    source: FakeUpstream, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(upstream, "MAX_RELEASE_PAGES", 2)
    source.releases = [release(f"v1.{number}.0") for number in range(250)]
    with caplog.at_level(logging.WARNING):
        assert len(list_versions(API_URL, source.fetch)) == 200
    assert "版本太多" in caplog.text


@pytest.mark.parametrize("page", [1, 2])
def test_failed_request_is_not_an_empty_list(source: FakeUpstream, page: int) -> None:
    source.releases = [release(f"v1.{number}.0") for number in range(150)]
    source.failing_urls = {f"{API_URL}?per_page=100&page={page}"}
    with pytest.raises(UpstreamError):
        list_versions(API_URL, source.fetch)


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"\xff",
        b"{}",
        b"null",
        b"[1]",
        b"[" * 100_000,
        json.dumps([{"tag_name": "v1.0.0"}]).encode(),
        json.dumps([release("v1.0.0") | {"prerelease": "false"}]).encode(),
        json.dumps([release("v1.0.0") | {"tag_name": None}]).encode(),
    ],
    ids=["empty", "encoding", "object", "null", "number", "nested", "missing", "text-flag", "null-tag"],
)
def test_unexpected_content_is_refused(body: bytes) -> None:
    def fetch(url: str, *, max_bytes: int) -> bytes:
        assert max_bytes == MAX_RELEASE_PAGE_BYTES
        return body

    with pytest.raises(UpstreamError):
        list_versions(API_URL, fetch)
