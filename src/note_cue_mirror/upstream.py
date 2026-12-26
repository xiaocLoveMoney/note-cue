"""上游发布页：有哪些正式版本，以及有没有可用的验签公钥。"""

import json
import logging
from collections.abc import Callable
from typing import Any

from note_cue_mirror.consts import MAX_RELEASE_PAGE_BYTES, MAX_RELEASE_PAGES, RELEASES_PER_PAGE
from note_cue_mirror.errors import UpstreamError
from note_cue_release.errors import FetchError
from note_cue_release.fetch import fetch_file
from note_cue_release.patterns import VERSION_PATTERN

_COMMENT_MARK = "#"

_logger = logging.getLogger(__name__)


def has_signing_key(allowed_signers: str) -> bool:
    """公钥名单里有没有内容；只有注释与空行时为假，表示还没有生成发布用的密钥。"""
    lines = (line.strip() for line in allowed_signers.splitlines())
    return any(line and not line.startswith(_COMMENT_MARK) for line in lines)


def list_versions(api_url: str, fetch: Callable[..., bytes] = fetch_file) -> tuple[str, ...]:
    """列出上游的正式版本，顺序与接口返回的相同（新的在前）。

    预发布、草稿，以及标签名不是 ``v1.2.3`` 形式的都不算。

    Args:
        api_url: GitHub Releases 接口的地址，末尾没有斜杠。
        fetch: 下载函数，参数同 ``fetch_file``。

    Returns:
        去重后的版本号；上游还没有正式版本时为空。

    Raises:
        UpstreamError: 请求失败，或返回的内容不符合约定。不会把失败当成「没有版本」。
    """
    versions: dict[str, None] = {}
    for page in range(1, MAX_RELEASE_PAGES + 1):
        releases = _fetch_page(f"{api_url}?per_page={RELEASES_PER_PAGE}&page={page}", fetch)
        versions.update(dict.fromkeys(tag for release in releases if (tag := _formal_version(release)) is not None))
        if len(releases) < RELEASES_PER_PAGE:
            return tuple(versions)
    _logger.warning("上游的版本太多，只看了最新的 %d 个", MAX_RELEASE_PAGES * RELEASES_PER_PAGE)
    return tuple(versions)


def _fetch_page(url: str, fetch: Callable[..., bytes]) -> list[Any]:
    try:
        document = json.loads(fetch(url, max_bytes=MAX_RELEASE_PAGE_BYTES).decode("utf-8"))
    except FetchError as error:
        raise UpstreamError(f"没能取得上游的版本列表：{error}") from error
    except (ValueError, RecursionError) as error:
        raise UpstreamError("上游的版本列表不是合法的 UTF-8 JSON") from error
    if not isinstance(document, list):
        raise UpstreamError("上游的版本列表必须是 JSON 数组")
    return document


def _formal_version(release: Any) -> str | None:
    """正式版本的版本号；不是正式版本时返回空值。"""
    if not isinstance(release, dict):
        raise UpstreamError("上游的版本列表里有一项不是 JSON 对象")
    tag, is_draft, is_prerelease = (release.get(key) for key in ("tag_name", "draft", "prerelease"))
    if not isinstance(tag, str) or not isinstance(is_draft, bool) or not isinstance(is_prerelease, bool):
        raise UpstreamError("上游的版本列表里有一项缺少 tag_name、draft 或 prerelease")
    if is_draft or is_prerelease or not VERSION_PATTERN.fullmatch(tag):
        return None
    return tag
