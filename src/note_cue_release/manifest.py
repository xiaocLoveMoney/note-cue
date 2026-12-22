"""发布清单 ``manifest.json`` 的解析与输出。

解析从严：缺字段、多字段、重复键、类型不符、越界都抛 ``ManifestError``。验签在 ``signature.py``，
没有验过签的内容不应交给这里解析。
"""

import json
import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from types import MappingProxyType
from typing import Any

from note_cue_release.consts import (
    ARCHITECTURES,
    FILE_NAMES,
    IMAGE_NAMES,
    MANIFEST_FORMAT,
    MAX_FILE_BYTES,
    MAX_IMAGE_PREFIX_LENGTH,
    MAX_MANIFEST_BYTES,
    MAX_NOTES_LENGTH,
    MAX_SEQUENCE,
)
from note_cue_release.errors import ManifestError

UTC = timezone.utc  # noqa: UP017 -- Python 3.10 没有 datetime.UTC

_VERSION_PATTERN = re.compile(r"v(0|[1-9][0-9]{0,3})\.(0|[1-9][0-9]{0,3})\.(0|[1-9][0-9]{0,3})")
_COMMIT_PATTERN = re.compile(r"[0-9a-f]{40}")
_SHA256_PATTERN = re.compile(r"[0-9a-f]{64}")
_IMAGE_DIGEST_PATTERN = re.compile(r"sha256:[0-9a-f]{64}")
_CREATED_AT_PATTERN = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
_CREATED_AT_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
# 更新说明会显示在终端里：除换行与制表符外的控制字符能改写终端内容，孤立代理字符无法编码成 UTF-8
_FORBIDDEN_NOTES_PATTERN = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\ud800-\udfff]")
# 仓库前缀：主机名（可带端口）加若干级小写路径，每段以字母或数字开头和结尾
_IMAGE_PREFIX_PATTERN = re.compile(r"[a-z0-9]([a-z0-9.-]*[a-z0-9])?(:[0-9]{1,5})?(/[a-z0-9]([a-z0-9._-]*[a-z0-9])?)*")

_MANIFEST_KEYS = (
    "format",
    "version",
    "sequence",
    "min_sequence",
    "security_sequence",
    "commit",
    "created_at",
    "images",
    "files",
    "notes",
)
_FILE_KEYS = ("sha256", "size")
_MAX_QUOTED_LENGTH = 60
_JSON_INDENT = 2


@dataclass(frozen=True)
class ReleaseFile:
    """发布页上一个文件的校验值与字节数。"""

    sha256: str
    size: int


@dataclass(frozen=True)
class ReleaseManifest:
    """一个版本的发布清单。新旧比较只用 ``sequence``，``version`` 只用于显示。"""

    format: int
    version: str
    sequence: int
    min_sequence: int
    """最低可升级版本的序号，0 表示不限。"""
    security_sequence: int
    """到这一版为止最近一次安全更新的序号，0 表示没有。"""
    commit: str
    created_at: datetime
    """带 UTC 时区，精确到秒。"""
    images: Mapping[str, Mapping[str, str]]
    """镜像名 → 架构 → ``sha256:`` 开头的摘要。"""
    files: Mapping[str, ReleaseFile]
    notes: str


def parse_manifest(raw: bytes) -> ReleaseManifest:
    """解析并逐项校验清单。

    Args:
        raw: 清单原文，UTF-8 JSON。

    Returns:
        不可修改的清单对象。

    Raises:
        ManifestError: 超长、不是合法 JSON，或任何一项不符合格式。
    """
    document = _load_json(raw)
    if not isinstance(document, dict):
        raise ManifestError("清单必须是 JSON 对象")
    # 先看格式版本：新格式会多出字段，报「格式不支持」比报「多余字段」更说明问题
    if "format" in document:
        _require_format(document["format"])
    fields = _require_object(document, _MANIFEST_KEYS, "清单")

    sequence = _require_int(fields["sequence"], "sequence", minimum=1, maximum=MAX_SEQUENCE)
    return ReleaseManifest(
        format=MANIFEST_FORMAT,
        version=_require_match(fields["version"], "version", _VERSION_PATTERN),
        sequence=sequence,
        min_sequence=_require_int(fields["min_sequence"], "min_sequence", minimum=0, maximum=sequence - 1),
        security_sequence=_require_int(fields["security_sequence"], "security_sequence", minimum=0, maximum=sequence),
        commit=_require_match(fields["commit"], "commit", _COMMIT_PATTERN),
        created_at=_parse_created_at(fields["created_at"]),
        images=_parse_images(fields["images"]),
        files=_parse_files(fields["files"]),
        notes=_parse_notes(fields["notes"]),
    )


def dump_manifest(manifest: ReleaseManifest) -> bytes:
    """输出清单：键排序、缩进固定、末尾换行，同样的内容总得到同样的字节。

    输出前按解析规则重新核对一遍，不会写出 ``parse_manifest`` 不认的清单。

    Args:
        manifest: 要输出的清单。

    Returns:
        UTF-8 JSON。

    Raises:
        ManifestError: 清单内容不合格。
    """
    try:
        document = {
            "format": manifest.format,
            "version": manifest.version,
            "sequence": manifest.sequence,
            "min_sequence": manifest.min_sequence,
            "security_sequence": manifest.security_sequence,
            "commit": manifest.commit,
            "created_at": _format_created_at(manifest.created_at),
            "images": {name: dict(digests) for name, digests in manifest.images.items()},
            "files": {name: {"sha256": file.sha256, "size": file.size} for name, file in manifest.files.items()},
            "notes": manifest.notes,
        }
        text = json.dumps(document, ensure_ascii=False, indent=_JSON_INDENT, sort_keys=True)
        raw = f"{text}\n".encode()
    except (AttributeError, TypeError, ValueError, OverflowError) as error:
        raise ManifestError(f"清单内容的类型不对：{error}") from error
    if parse_manifest(raw) != manifest:
        raise ManifestError("清单内容无法原样还原，请检查 created_at 是否带时区且精确到秒")
    return raw


def image_reference(manifest: ReleaseManifest, name: str, arch: str, prefix: str) -> str:
    """拼出按摘要引用的镜像地址。

    Args:
        manifest: 已校验的清单。
        name: 镜像名，取自 ``IMAGE_NAMES``。
        arch: 架构，取自 ``ARCHITECTURES``。
        prefix: 仓库前缀，如 ``ghcr.io/example``，末尾不带斜杠。

    Returns:
        ``<前缀>/<镜像名>@sha256:<摘要>``。

    Raises:
        ValueError: 镜像名、架构不在清单里，或前缀格式不对。这是调用方参数的问题，不是清单的问题。
    """
    if name not in manifest.images:
        raise ValueError(f"清单里没有这个镜像：{_quote(name)}")
    if arch not in manifest.images[name]:
        raise ValueError(f"不支持的架构：{_quote(arch)}")
    if len(prefix) > MAX_IMAGE_PREFIX_LENGTH or not _IMAGE_PREFIX_PATTERN.fullmatch(prefix):
        raise ValueError(f"镜像仓库前缀格式不对：{_quote(prefix)}")
    return f"{prefix}/{name}@{manifest.images[name][arch]}"


def _load_json(raw: bytes) -> Any:
    if len(raw) > MAX_MANIFEST_BYTES:
        raise ManifestError(f"清单超过 {MAX_MANIFEST_BYTES} 字节")
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
    except (ValueError, RecursionError) as error:
        # ValueError 涵盖编码错误、JSON 语法错误与位数过多的整数；嵌套过深抛 RecursionError
        raise ManifestError(f"清单不是合法的 UTF-8 JSON：{error}") from error


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ManifestError(f"清单里有重复的字段：{_quote(key)}")
        result[key] = value
    return result


def _require_object(value: Any, keys: Collection[str], label: str) -> dict[str, Any]:
    """核对是 JSON 对象，且键与 ``keys`` 完全一致。"""
    if not isinstance(value, dict):
        raise ManifestError(f"{label} 必须是 JSON 对象")
    missing = [key for key in keys if key not in value]
    if missing:
        raise ManifestError(f"{label} 缺少字段：{'、'.join(missing)}")
    unknown = next((key for key in value if key not in keys), None)
    if unknown is not None:
        raise ManifestError(f"{label} 有不认识的字段：{_quote(unknown)}")
    return value


def _require_format(value: Any) -> None:
    if type(value) is not int or value != MANIFEST_FORMAT:
        raise ManifestError(f"不支持的清单格式：{_quote(value)}，只支持 {MANIFEST_FORMAT}")


def _require_int(value: Any, label: str, *, minimum: int, maximum: int) -> int:
    # 不用 isinstance：bool 是 int 的子类
    if type(value) is not int or not minimum <= value <= maximum:
        raise ManifestError(f"{label} 必须是 {minimum} 到 {maximum} 的整数：{_quote(value)}")
    return value


def _require_match(value: Any, label: str, pattern: re.Pattern[str]) -> str:
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise ManifestError(f"{label} 格式不对：{_quote(value)}")
    return value


def _parse_created_at(value: Any) -> datetime:
    text = _require_match(value, "created_at", _CREATED_AT_PATTERN)
    try:
        return datetime.strptime(text, _CREATED_AT_FORMAT).replace(tzinfo=UTC)
    except ValueError as error:
        raise ManifestError(f"created_at 不是有效的时间：{_quote(text)}") from error


def _format_created_at(value: datetime) -> str:
    return f"{value.astimezone(UTC).replace(tzinfo=None).isoformat(timespec='seconds')}Z"


def _parse_images(value: Any) -> Mapping[str, Mapping[str, str]]:
    images = _require_object(value, IMAGE_NAMES, "images")
    return MappingProxyType({name: _parse_digests(images[name], f"images.{name}") for name in IMAGE_NAMES})


def _parse_digests(value: Any, label: str) -> Mapping[str, str]:
    digests = _require_object(value, ARCHITECTURES, label)
    return MappingProxyType(
        {arch: _require_match(digests[arch], f"{label}.{arch}", _IMAGE_DIGEST_PATTERN) for arch in ARCHITECTURES}
    )


def _parse_files(value: Any) -> Mapping[str, ReleaseFile]:
    files = _require_object(value, FILE_NAMES, "files")
    return MappingProxyType({name: _parse_file(files[name], name) for name in FILE_NAMES})


def _parse_file(value: Any, name: str) -> ReleaseFile:
    label = f"files.{name}"
    fields = _require_object(value, _FILE_KEYS, label)
    return ReleaseFile(
        sha256=_require_match(fields["sha256"], f"{label}.sha256", _SHA256_PATTERN),
        size=_require_int(fields["size"], f"{label}.size", minimum=1, maximum=MAX_FILE_BYTES[name]),
    )


def _parse_notes(value: Any) -> str:
    if not isinstance(value, str):
        raise ManifestError("notes 必须是文字")
    if len(value) > MAX_NOTES_LENGTH:
        raise ManifestError(f"notes 超过 {MAX_NOTES_LENGTH} 个字符")
    if _FORBIDDEN_NOTES_PATTERN.search(value):
        raise ManifestError("notes 含有换行与制表符以外的控制字符，或无法编码的字符")
    return value


def _quote(value: Any) -> str:
    """把外来内容放进错误信息：转义不可见字符并截短；数组与对象只写类型，嵌套过深时 ``repr`` 本身会出错。"""
    if isinstance(value, str):
        return repr(value[:_MAX_QUOTED_LENGTH])
    if isinstance(value, (list, dict)):
        return type(value).__name__
    return repr(value)[:_MAX_QUOTED_LENGTH]
