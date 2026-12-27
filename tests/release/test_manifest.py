"""发布清单的解析、输出与镜像引用。"""

import dataclasses
import json
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from note_cue_release.consts import (
    ARCHITECTURES,
    FILE_NAMES,
    IMAGE_NAMES,
    MAX_BUNDLE_BYTES,
    MAX_IMAGE_PREFIX_LENGTH,
    MAX_INSTALL_SCRIPT_BYTES,
    MAX_MANIFEST_BYTES,
    MAX_NOTES_LENGTH,
    MAX_SEQUENCE,
)
from note_cue_release.errors import ManifestError, ReleaseError
from note_cue_release.manifest import ReleaseFile, dump_manifest, image_reference, is_image_prefix, parse_manifest
from tests.release.conftest import encode, make_document

PREFIX = "ghcr.io/example"
TOP_LEVEL_KEYS = tuple(make_document())
HEX_64 = "d" * 64

Document = dict[str, Any]
FieldPath = tuple[str, ...]

NESTED_OBJECTS: tuple[FieldPath, ...] = (
    (),
    ("images",),
    *(("images", name) for name in IMAGE_NAMES),
    ("files",),
    *(("files", name) for name in FILE_NAMES),
)


def _get(document: Document, path: FieldPath) -> Any:
    for key in path:
        document = document[key]
    return document


def _all_fields() -> list[FieldPath]:
    """每一层的每个键。"""
    return [(*parent, key) for parent in NESTED_OBJECTS for key in _get(make_document(), parent)]


def _replace(path: FieldPath, value: Any) -> bytes:
    document = make_document()
    _get(document, path[:-1])[path[-1]] = value
    return encode(document)


def _field_id(value: Any) -> str | None:
    return ".".join(value) or "root" if isinstance(value, tuple) else None


def test_example_is_parsed(document: Document) -> None:
    manifest = parse_manifest(encode(document))

    assert (manifest.format, manifest.version, manifest.sequence) == (1, "v1.4.0", 12)
    assert (manifest.min_sequence, manifest.security_sequence) == (5, 11)
    assert manifest.commit == document["commit"]
    assert manifest.created_at == datetime(2027, 1, 10, 8, tzinfo=timezone.utc)  # noqa: UP017
    assert manifest.images == document["images"]
    assert manifest.files["install.sh"] == ReleaseFile(sha256="c" * 64, size=23456)
    assert manifest.notes == document["notes"]


def test_round_trip_and_stable_output(document: Document) -> None:
    manifest = parse_manifest(encode(document))
    raw = dump_manifest(manifest)

    assert parse_manifest(raw) == manifest
    assert json.loads(raw) == document
    assert raw.endswith(b"}\n")
    assert list(json.loads(raw)) == sorted(document)
    reordered = {key: document[key] for key in reversed(document)}
    assert dump_manifest(parse_manifest(encode(reordered))) == raw


def test_manifest_cannot_be_modified(document: Document) -> None:
    manifest = parse_manifest(encode(document))
    with pytest.raises(dataclasses.FrozenInstanceError):
        manifest.sequence = 13  # type: ignore[misc]
    with pytest.raises(TypeError):
        manifest.images["caddy"]["amd64"] = "x"  # type: ignore[index]


@pytest.mark.parametrize("path", _all_fields(), ids=_field_id)
def test_missing_field_is_rejected(path: FieldPath, document: Document) -> None:
    del _get(document, path[:-1])[path[-1]]
    with pytest.raises(ManifestError):
        parse_manifest(encode(document))


@pytest.mark.parametrize("parent", NESTED_OBJECTS, ids=_field_id)
def test_unknown_field_is_rejected(parent: FieldPath, document: Document) -> None:
    _get(document, parent)["extra"] = 1
    with pytest.raises(ManifestError, match="extra"):
        parse_manifest(encode(document))


@pytest.mark.parametrize("path", _all_fields(), ids=_field_id)
def test_duplicate_field_is_rejected(path: FieldPath, document: Document) -> None:
    """两次的值相同也拒绝：不同解析器取哪一个并不一致。"""
    parent = _get(document, path[:-1])
    marker = "duplicate-marker"
    value = parent[path[-1]]
    parent[marker] = value
    raw = encode(document).replace(f'"{marker}"'.encode(), json.dumps(path[-1]).encode())
    assert json.loads(raw) == make_document()
    with pytest.raises(ManifestError, match="重复"):
        parse_manifest(raw)


@pytest.mark.parametrize("value", [None, True, 1.0, []], ids=repr)
@pytest.mark.parametrize("path", _all_fields(), ids=_field_id)
def test_wrong_type_is_rejected(path: FieldPath, value: Any) -> None:
    with pytest.raises(ManifestError):
        parse_manifest(_replace(path, value))


@pytest.mark.parametrize("path", [path for path in _all_fields() if path != ("notes",)], ids=_field_id)
def test_digits_as_text_are_rejected(path: FieldPath) -> None:
    with pytest.raises(ManifestError):
        parse_manifest(_replace(path, "12"))


@pytest.mark.parametrize("path", [("version",), ("commit",), ("created_at",), ("notes",)], ids=_field_id)
def test_number_in_text_field_is_rejected(path: FieldPath) -> None:
    with pytest.raises(ManifestError):
        parse_manifest(_replace(path, 1))


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("format",), 0),
        (("format",), 2),
        (("version",), "1.4.0"),
        (("version",), "v01.4.0"),
        (("version",), "v1.4"),
        (("version",), "v1.4.10000"),
        (("version",), "v1.4.0\n"),
        (("version",), "v1.4.٣"),
        (("sequence",), 0),
        (("sequence",), MAX_SEQUENCE + 1),
        (("min_sequence",), -1),
        (("security_sequence",), -1),
        (("commit",), "a" * 39),
        (("commit",), "a" * 41),
        (("commit",), "A" * 40),
        (("commit",), "a" * 40 + "\n"),
        (("created_at",), "2027-01-10T08:00:00"),
        (("created_at",), "2027-01-10T08:00:00+00:00"),
        (("created_at",), "2027-1-10T08:00:00Z"),
        (("created_at",), "2027-02-30T08:00:00Z"),
        (("created_at",), "2027-01-10T24:00:00Z"),
        (("created_at",), "2027-01-10T08:00:00.5Z"),
        (("created_at",), "2027-01-10T08:00:00Z\n"),
        (("images", "caddy", "amd64"), "d" * 64),
        (("images", "caddy", "amd64"), f"sha256:{'d' * 63}"),
        (("images", "caddy", "amd64"), f"sha256:{'D' * 64}"),
        (("images", "caddy", "amd64"), f"sha512:{HEX_64}"),
        (("images", "caddy", "amd64"), f"sha256:{HEX_64}\n"),
        (("files", "install.sh", "sha256"), "d" * 63),
        (("files", "install.sh", "sha256"), f"sha256:{HEX_64}"),
        (("files", "install.sh", "size"), 0),
        (("files", "install.sh", "size"), MAX_INSTALL_SCRIPT_BYTES + 1),
        (("files", "bundle.tar.gz", "size"), 0),
        (("files", "bundle.tar.gz", "size"), MAX_BUNDLE_BYTES + 1),
        (("notes",), "字" * (MAX_NOTES_LENGTH + 1)),
        (("notes",), "\x1b[2J"),
        (("notes",), "一\r\n二"),
        (("notes",), "\x9b2J"),
    ],
)
def test_out_of_range_value_is_rejected(path: FieldPath, value: Any) -> None:
    with pytest.raises(ManifestError):
        parse_manifest(_replace(path, value))


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("version",), "v0.0.0"),
        (("version",), "v9999.9999.9999"),
        (("sequence",), MAX_SEQUENCE),
        (("created_at",), "2028-02-29T23:59:59Z"),
        (("files", "install.sh", "size"), MAX_INSTALL_SCRIPT_BYTES),
        (("files", "bundle.tar.gz", "size"), MAX_BUNDLE_BYTES),
        (("notes",), ""),
        (("notes",), "字" * MAX_NOTES_LENGTH),
        (("notes",), "一\n\t二"),
    ],
)
def test_boundary_value_survives_round_trip(path: FieldPath, value: Any) -> None:
    manifest = parse_manifest(_replace(path, value))
    assert parse_manifest(dump_manifest(manifest)) == manifest


@pytest.mark.parametrize(
    ("sequence", "min_sequence", "security_sequence", "is_valid"),
    [
        (1, 0, 0, True),
        (1, 0, 1, True),
        (12, 11, 12, True),
        (12, 12, 0, False),
        (12, 13, 0, False),
        (12, 0, 13, False),
    ],
)
def test_sequence_relations(sequence: int, min_sequence: int, security_sequence: int, is_valid: bool) -> None:
    document = make_document()
    document.update(sequence=sequence, min_sequence=min_sequence, security_sequence=security_sequence)
    if is_valid:
        assert parse_manifest(encode(document)).sequence == sequence
        return
    with pytest.raises(ManifestError):
        parse_manifest(encode(document))


def test_size_limit_counts_every_byte(document: Document) -> None:
    raw = encode(document)
    padded = raw + b" " * (MAX_MANIFEST_BYTES - len(raw))
    assert parse_manifest(padded).sequence == document["sequence"]
    with pytest.raises(ManifestError):
        parse_manifest(padded + b" ")


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"{",
        b"null",
        b"[]",
        b'"text"',
        b"\xff\xfe",
        b"\xef\xbb\xbf" + encode(make_document()),
        encode(make_document()) + b"{}",
        encode(make_document()).replace(b'"sequence": 12', b'"sequence": NaN'),
        encode(make_document()).replace(b'"sequence": 12', b'"sequence": 1e999'),
        encode(make_document()).replace(b'"sequence": 12', b'"sequence": ' + b"9" * 5000),
        b"[" * MAX_MANIFEST_BYTES,
        b'{"a":' * (MAX_MANIFEST_BYTES // 5),
    ],
    ids=lambda raw: repr(raw[:12]),
)
def test_malformed_input_raises_manifest_error(raw: bytes) -> None:
    with pytest.raises(ManifestError):
        parse_manifest(raw)


def test_lone_surrogate_in_notes_is_rejected() -> None:
    """JSON 转义能写出无法编码成 UTF-8 的字符，放行的话之后存库或输出时才出错。"""
    raw = encode(make_document()).replace("修复".encode(), b"\\ud800")
    with pytest.raises(ManifestError):
        parse_manifest(raw)


@pytest.mark.parametrize("depth", [50, 300, 600, 900, 990, 2000, 5000])
@pytest.mark.parametrize("path", [("version",), ("format",), ("images",), ("notes",)], ids=_field_id)
def test_deeply_nested_value_raises_manifest_error(path: FieldPath, depth: int) -> None:
    """能解析的深度未必能 ``repr``，生成错误信息时也不能抛出别的异常。"""
    raw = _replace(path, "nested").replace(b'"nested"', b"[" * depth + b"]" * depth)
    with pytest.raises(ManifestError):
        parse_manifest(raw)


def test_error_message_stays_short(document: Document) -> None:
    document["x" * 10_000] = 1
    with pytest.raises(ManifestError) as caught:
        parse_manifest(encode(document))
    assert len(str(caught.value)) < 300


@pytest.mark.parametrize(
    "change",
    [
        lambda manifest: {"sequence": 0},
        lambda manifest: {"sequence": True},
        lambda manifest: {"min_sequence": manifest.sequence},
        lambda manifest: {"version": "latest"},
        lambda manifest: {"notes": "\ud800"},
        lambda manifest: {"notes": object()},
        lambda manifest: {"images": {}},
        lambda manifest: {"images": None},
        lambda manifest: {"files": {name: None for name in FILE_NAMES}},
        lambda manifest: {"created_at": "2027-01-10T08:00:00Z"},
        lambda manifest: {"created_at": datetime(2027, 1, 10, 8)},
        lambda manifest: {"created_at": manifest.created_at + timedelta(microseconds=1)},
    ],
)
def test_dump_refuses_invalid_manifest(change: Callable[[Any], Document], document: Document) -> None:
    """发布工具拼错清单时当场失败，不会签出一份节点不认的清单。"""
    manifest = parse_manifest(encode(document))
    with pytest.raises(ManifestError):
        dump_manifest(dataclasses.replace(manifest, **change(manifest)))


def test_dump_converts_created_at_to_utc(document: Document) -> None:
    manifest = parse_manifest(encode(document))
    local = manifest.created_at.astimezone(timezone(timedelta(hours=8)))
    assert dump_manifest(dataclasses.replace(manifest, created_at=local)) == dump_manifest(manifest)


@pytest.mark.parametrize("arch", ARCHITECTURES)
@pytest.mark.parametrize("name", IMAGE_NAMES)
def test_image_reference_uses_digest(name: str, arch: str, document: Document) -> None:
    manifest = parse_manifest(encode(document))
    assert image_reference(manifest, name, arch, PREFIX) == f"{PREFIX}/{name}@{document['images'][name][arch]}"


@pytest.mark.parametrize("prefix", ["ghcr.io", "localhost:5000/a", "mirror.example.com/a-b/c_d", "a" * 255])
def test_image_reference_accepts_registry_prefix(prefix: str, document: Document) -> None:
    assert image_reference(parse_manifest(encode(document)), "caddy", "arm64", prefix).startswith(f"{prefix}/caddy@")


@pytest.mark.parametrize(
    ("name", "arch", "prefix"),
    [
        ("nginx", "amd64", PREFIX),
        ("caddy", "riscv64", PREFIX),
        ("caddy", "amd64", ""),
        ("caddy", "amd64", "--privileged"),
        ("caddy", "amd64", "ghcr.io/Example"),
        ("caddy", "amd64", "https://ghcr.io/example"),
        ("caddy", "amd64", f"{PREFIX}/"),
        ("caddy", "amd64", f"{PREFIX}/../other"),
        ("caddy", "amd64", f"{PREFIX}\n"),
        ("caddy", "amd64", f"{PREFIX} x"),
        ("caddy", "amd64", "a" * (MAX_IMAGE_PREFIX_LENGTH + 1)),
    ],
)
def test_image_reference_rejects_bad_arguments(name: str, arch: str, prefix: str, document: Document) -> None:
    manifest = parse_manifest(encode(document))
    with pytest.raises(ValueError, match="镜像|架构"):
        image_reference(manifest, name, arch, prefix)


@pytest.mark.parametrize("prefix", ["ghcr.io", "localhost:5000/a", "mirror.example.com/a-b/c_d", "a" * 255])
def test_is_image_prefix_accepts_registry_prefix(prefix: str) -> None:
    assert is_image_prefix(prefix)


@pytest.mark.parametrize(
    "prefix",
    ["", f"{PREFIX}/", "ghcr.io/Example", "https://ghcr.io/a", "u@ghcr.io/a", f"{PREFIX}\n", f"{PREFIX} x", "a" * 256],
)
def test_is_image_prefix_rejects_others(prefix: str) -> None:
    assert not is_image_prefix(prefix)


def test_manifest_error_is_a_release_error() -> None:
    assert issubclass(ManifestError, ReleaseError)
