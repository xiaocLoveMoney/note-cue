"""从环境变量读取镜像站的配置，逐项校验。"""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from note_cue_mirror.consts import (
    ALLOWED_SIGNERS_PATH,
    DEFAULT_CACHE_TTL,
    DEFAULT_HISTORY_VERSIONS,
    DEFAULT_PINNED_IMAGE_PREFIX,
    DEFAULT_UPSTREAM_API_URL,
    DEFAULT_UPSTREAM_IMAGE_PREFIX,
    DEFAULT_UPSTREAM_RELEASES_URL,
    LOCK_PATH,
    MAX_HISTORY_VERSIONS,
    PINNED_REGISTRY_HOST,
    RELEASES_DIR,
    STATE_DIR,
)
from note_cue_mirror.errors import ConfigError
from note_cue_release.consts import ARCHITECTURES, IMAGE_NAMES, MANIFEST_FORMAT
from note_cue_release.manifest import ReleaseManifest, image_reference

_INTEGER_PATTERN = re.compile(r"0|[1-9][0-9]{0,2}")
_CACHE_TTL_PATTERN = re.compile(r"[1-9][0-9]{0,3}[mh]")
_HTTPS_URL_PATTERN = re.compile(r"https://[a-z0-9][a-z0-9.-]{0,252}(:[1-9][0-9]{0,4})?(/[A-Za-z0-9._~-]{1,100}){0,10}")
_PINNED_ADDRESS_PATTERN = re.compile(re.escape(PINNED_REGISTRY_HOST) + r":([1-9][0-9]{0,4})")
_MAX_PORT = 65535
_MAX_QUOTED_LENGTH = 60

# 前缀的格式只由 image_reference 核对，不在这里另写一份规则；它需要一份清单，摘要用不到
_PROBE_MANIFEST = ReleaseManifest(
    format=MANIFEST_FORMAT,
    version="",
    sequence=1,
    min_sequence=0,
    security_sequence=0,
    commit="",
    created_at=datetime.fromtimestamp(0, tz=timezone.utc),  # noqa: UP017 -- Python 3.10 没有 datetime.UTC
    images={name: dict.fromkeys(ARCHITECTURES, "") for name in IMAGE_NAMES},
    files={},
    notes="",
)


@dataclass(frozen=True)
class MirrorConfig:
    """镜像站的配置。前六项来自环境变量，其余是固定路径，测试时替换。"""

    history_versions: int
    """最新版本之外，另外常驻几个历史版本。"""
    cache_ttl: str
    """缓存仓库的保留时间。同步程序用不到，在这里只为尽早发现写错的值。"""
    upstream_releases_url: str
    upstream_api_url: str
    upstream_image_prefix: str
    pinned_image_prefix: str
    releases_dir: Path = RELEASES_DIR
    state_dir: Path = STATE_DIR
    allowed_signers_path: Path = ALLOWED_SIGNERS_PATH
    lock_path: Path = LOCK_PATH


def load_config(environment: Mapping[str, str]) -> MirrorConfig:
    """读取并校验配置；没有设置或留空的项用默认值，与 compose 的 ``${NAME:-默认值}`` 一致。

    Args:
        environment: 环境变量。

    Returns:
        校验过的配置。

    Raises:
        ConfigError: 某一项的取值不对，信息里带变量名。
    """

    def value_of(name: str, default: str) -> str:
        return environment.get(name, "") or default

    return MirrorConfig(
        history_versions=_parse_history_versions(value_of("MIRROR_HISTORY_VERSIONS", str(DEFAULT_HISTORY_VERSIONS))),
        cache_ttl=_require_cache_ttl(value_of("MIRROR_CACHE_TTL", DEFAULT_CACHE_TTL)),
        upstream_releases_url=_require_https_url(
            "MIRROR_UPSTREAM_RELEASES_URL", value_of("MIRROR_UPSTREAM_RELEASES_URL", DEFAULT_UPSTREAM_RELEASES_URL)
        ),
        upstream_api_url=_require_https_url(
            "MIRROR_UPSTREAM_API_URL", value_of("MIRROR_UPSTREAM_API_URL", DEFAULT_UPSTREAM_API_URL)
        ),
        upstream_image_prefix=_require_image_prefix(
            "MIRROR_UPSTREAM_IMAGE_PREFIX", value_of("MIRROR_UPSTREAM_IMAGE_PREFIX", DEFAULT_UPSTREAM_IMAGE_PREFIX)
        ),
        pinned_image_prefix=_require_pinned_prefix(value_of("MIRROR_PINNED_IMAGE_PREFIX", DEFAULT_PINNED_IMAGE_PREFIX)),
    )


def _parse_history_versions(value: str) -> int:
    if not _INTEGER_PATTERN.fullmatch(value) or int(value) > MAX_HISTORY_VERSIONS:
        raise ConfigError(f"MIRROR_HISTORY_VERSIONS 必须是 0 到 {MAX_HISTORY_VERSIONS} 的整数：{_quote(value)}")
    return int(value)


def _require_cache_ttl(value: str) -> str:
    if not _CACHE_TTL_PATTERN.fullmatch(value):
        raise ConfigError(f"MIRROR_CACHE_TTL 必须是带单位的时长，例如 24h 或 90m：{_quote(value)}")
    return value


def _require_https_url(name: str, value: str) -> str:
    if not _HTTPS_URL_PATTERN.fullmatch(value):
        raise ConfigError(f"{name} 必须是 https:// 开头的网址，末尾不带斜杠：{_quote(value)}")
    return value


def _require_image_prefix(name: str, value: str) -> str:
    try:
        image_reference(_PROBE_MANIFEST, IMAGE_NAMES[0], ARCHITECTURES[0], value)
    except ValueError as error:
        raise ConfigError(f"{name}：{error}") from error
    return value


def _require_pinned_prefix(value: str) -> str:
    name = "MIRROR_PINNED_IMAGE_PREFIX"
    address, _, repository = _require_image_prefix(name, value).partition("/")
    match = _PINNED_ADDRESS_PATTERN.fullmatch(address)
    if match is None or int(match[1]) > _MAX_PORT or not repository:
        raise ConfigError(f"{name} 必须是 {PINNED_REGISTRY_HOST}:端口/路径：{_quote(value)}")
    return value


def _quote(value: str) -> str:
    return ascii(value[:_MAX_QUOTED_LENGTH])
