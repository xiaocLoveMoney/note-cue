"""出口边车的配置与状态文件：兼容性检查、百分号编码、原子写入与权限、状态解析、等待生效。"""

import json
import os
import re
import secrets
import stat
from pathlib import Path
from urllib.parse import quote, unquote_to_bytes

import pytest

from note_cue.clock import now_millis
from note_cue.consts.slot_consts import (
    MAX_EGRESS_CONFIG_BYTES,
    MAX_SIDECAR_STATUS_BYTES,
    SIDECAR_STALE_SECONDS,
    SidecarMode,
    SidecarState,
)
from note_cue.consts.time_consts import MILLIS_PER_SECOND
from note_cue.manager import egress_sidecar
from note_cue.manager.egress import parse_proxy_url
from note_cue.manager.egress_sidecar import (
    EGRESS_CONFIG_NAME,
    EGRESS_TEMP_NAME,
    SIDECAR_STATUS_NAME,
    SidecarConfig,
    SidecarConfigError,
    check_sidecar_compatible,
    read_config,
    read_status,
    remove_config,
    render_config,
    wait_applied,
    write_config,
)
from tests.fakes_sidecar import FakeSidecar

SPECIAL_CHARS = '@ : / % " \\ # ? = + 中'
DIRECT = SidecarConfig(SidecarMode.DIRECT)
HOST = "203.0.113.10"
USERINFO_PATTERN = re.compile(r"(?:[A-Za-z0-9._~-]|%[0-9A-Fa-f]{2})+")
HOST_PORT_PATTERN = re.compile(r"([A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?):([0-9]{1,5})")


def _word() -> str:
    return secrets.token_hex(8)


def _proxy(user: str = "", word: str = "", *, scheme: str = "socks5", host: str = HOST) -> SidecarConfig:
    userinfo = f"{quote(user, safe='')}:{quote(word, safe='')}@" if user or word else ""
    return SidecarConfig(SidecarMode.PROXY, f"{scheme}://{userinfo}{host}:1080")


def strict_parse(raw: bytes) -> dict[str, str]:
    """按 proxy-slot.md §3.1 独立写的严格解析器；不合规就断言失败。"""
    assert len(raw) <= 4096
    text = raw.decode("utf-8")
    assert not any((ord(char) < 0x20 and char not in "\r\n\t") or ord(char) == 0x7F for char in text)
    values: dict[str, str] = {}
    for line in filter(None, (item.strip() for item in text.split("\n"))):
        key, separator, value = line.partition("=")
        assert separator and key in {"mode", "proxy", "allow_private"} and key not in values
        values[key] = value
    assert values["mode"] in {"direct", "proxy"}
    assert ("proxy" in values) == (values["mode"] == "proxy")
    if values["mode"] == "direct":
        assert set(values) == {"mode"}
        return values
    scheme, rest = values["proxy"].split("://", 1)
    assert scheme in {"http", "socks5", "socks5h"}
    userinfo, at, host_port = rest.rpartition("@")
    match = HOST_PORT_PATTERN.fullmatch(host_port)
    assert match is not None and 1 <= int(match[2]) <= 65535
    result = {**values, "scheme": scheme, "host": match[1], "port": match[2]}
    if at:
        parts = userinfo.split(":")
        assert len(parts) == 2 and all(USERINFO_PATTERN.fullmatch(part) for part in parts)
        result["user"], result["word"] = (unquote_to_bytes(part).decode("utf-8") for part in parts)
    return result


@pytest.fixture
def egress_dir(tmp_path: Path) -> Path:
    path = tmp_path / "1"
    path.mkdir(mode=0o700)
    return path


def _status(**overrides: object) -> dict[str, object]:
    now = now_millis() // MILLIS_PER_SECOND
    base = {"state": "active", "mode": "proxy", "detail": "", "proxy": "socks5://h:1", "config_sha256": "a" * 64}
    return {**base, "since": now, "checked_at": now, **overrides}


def _write_status(egress_dir: Path, document: object) -> None:
    (egress_dir / SIDECAR_STATUS_NAME).write_text(json.dumps(document), encoding="utf-8")


# ---------- 内容 ----------


def test_render_direct_and_proxy() -> None:
    assert render_config(DIRECT) == b"mode=direct\n"
    assert strict_parse(render_config(_proxy())) == {
        "mode": "proxy",
        "proxy": f"socks5://{HOST}:1080",
        "scheme": "socks5",
        "host": HOST,
        "port": "1080",
    }


@pytest.mark.parametrize("scheme", ["http", "socks5", "socks5h"])
def test_special_characters_survive_encoding(scheme: str) -> None:
    user, word = f"u{SPECIAL_CHARS}{_word()}", f"{SPECIAL_CHARS}{_word()}"
    parsed = strict_parse(render_config(_proxy(user, word, scheme=scheme, host="proxy.example.com")))
    assert (parsed["scheme"], parsed["user"], parsed["word"]) == (scheme, user, word)


def test_allow_private_is_only_written_when_asked() -> None:
    assert "allow_private" not in strict_parse(render_config(_proxy()))
    allowed = SidecarConfig(SidecarMode.PROXY, f"socks5://{HOST}:1080", is_private_allowed=True)
    assert strict_parse(render_config(allowed))["allow_private"] == "1"


@pytest.mark.parametrize(
    "raw",
    [
        "socks5://[2001:db8::1]:1080",
        "socks5://only-user@proxy.example.com:1080",
        "socks5://:only-word@proxy.example.com:1080",
        "socks5://bad_host.example.com:1080",
        "socks5://代理.example.com:1080",
        "socks5://proxy.example.com.:1080",
        f"socks5://{'a' * 254}:1080",
        f"socks5://u:{'x' * 256}@proxy.example.com:1080",
        "socks5://u:a%0Ab@proxy.example.com:1080",
        "socks5://u:a%7Fb@proxy.example.com:1080",
    ],
)
def test_incompatible_proxies_are_rejected(raw: str) -> None:
    with pytest.raises(SidecarConfigError):
        check_sidecar_compatible(parse_proxy_url(raw))
    with pytest.raises(SidecarConfigError):
        render_config(SidecarConfig(SidecarMode.PROXY, raw))


def test_errors_and_repr_never_carry_the_password() -> None:
    word = _word()
    config = SidecarConfig(SidecarMode.PROXY, f"socks5://u:{word}@[::1]:1080")
    assert word not in repr(config)
    for raw in (config.proxy_url, f"socks5://u:{word}/x@h:1", f"ftp://u:{word}@h:1", f"socks5://{word}:{word}"):
        with pytest.raises(SidecarConfigError) as caught:
            render_config(SidecarConfig(SidecarMode.PROXY, raw))
        assert word not in str(caught.value) and caught.value.__cause__ is None
    with pytest.raises(SidecarConfigError):
        render_config(SidecarConfig(SidecarMode.DIRECT, f"socks5://{HOST}:1"))


# ---------- 写入与删除 ----------


def test_write_is_private_and_matches_digest(egress_dir: Path) -> None:
    egress_dir.chmod(0o755)
    previous_umask = os.umask(0)
    try:
        digest = write_config(egress_dir, _proxy("u", _word()))
    finally:
        os.umask(previous_umask)
    target = egress_dir / EGRESS_CONFIG_NAME
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert stat.S_IMODE(egress_dir.stat().st_mode) == 0o700
    assert os.listdir(egress_dir) == [EGRESS_CONFIG_NAME]
    sidecar = FakeSidecar(egress_dir)
    sidecar.step()
    assert read_status(egress_dir).config_sha256 == digest


@pytest.mark.parametrize("broken", ["replace", "fsync"])
def test_interrupted_write_keeps_the_old_file(egress_dir: Path, monkeypatch: pytest.MonkeyPatch, broken: str) -> None:
    write_config(egress_dir, DIRECT)

    def fail(*_: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(egress_sidecar.os, broken, fail)
    word = _word()
    with pytest.raises(SidecarConfigError) as caught:
        write_config(egress_dir, _proxy("u", word))
    assert word not in str(caught.value)
    assert (egress_dir / EGRESS_CONFIG_NAME).read_bytes() == b"mode=direct\n"
    assert os.listdir(egress_dir) == [EGRESS_CONFIG_NAME]


def test_symlinks_are_refused(egress_dir: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.write_text("keep", encoding="utf-8")
    (egress_dir / EGRESS_CONFIG_NAME).symlink_to(outside)
    with pytest.raises(SidecarConfigError):
        write_config(egress_dir, DIRECT)
    remove_config(egress_dir)
    assert outside.read_text(encoding="utf-8") == "keep" and os.listdir(egress_dir) == []

    linked_dir = tmp_path / "linked"
    linked_dir.symlink_to(egress_dir)
    with pytest.raises(SidecarConfigError):
        write_config(linked_dir, DIRECT)
    with pytest.raises(SidecarConfigError):
        write_config(tmp_path / "missing", DIRECT)


def test_read_config_only_returns_regular_small_files(egress_dir: Path, tmp_path: Path) -> None:
    path = egress_dir / EGRESS_CONFIG_NAME
    assert read_config(egress_dir) is None
    write_config(egress_dir, DIRECT)
    assert read_config(egress_dir) == render_config(DIRECT)
    path.write_bytes(b"#" * (MAX_EGRESS_CONFIG_BYTES + 1))
    assert read_config(egress_dir) is None
    path.unlink()
    outside = tmp_path / "outside"
    outside.write_text("keep", encoding="utf-8")
    path.symlink_to(outside)
    assert read_config(egress_dir) is None


def test_leftover_temp_file_is_cleaned(egress_dir: Path) -> None:
    leftover = egress_dir / EGRESS_TEMP_NAME
    leftover.write_text(_word(), encoding="utf-8")
    write_config(egress_dir, DIRECT)
    assert not leftover.exists()
    leftover.write_text(_word(), encoding="utf-8")
    remove_config(egress_dir)
    remove_config(egress_dir)
    assert os.listdir(egress_dir) == []


# ---------- 状态 ----------


@pytest.mark.parametrize("state", list(SidecarState))
def test_every_state_is_parsed(egress_dir: Path, state: SidecarState) -> None:
    _write_status(egress_dir, _status(state=state.value, since=1_797_858_272))
    status = read_status(egress_dir)
    assert status.state == state and status.since_millis == 1_797_858_272_000
    assert status.is_ready(SidecarMode.DIRECT) == (state == SidecarState.DIRECT)
    assert status.is_ready(SidecarMode.PROXY) == (state == SidecarState.ACTIVE)


def test_unknown_or_malformed_fields_do_not_raise(egress_dir: Path) -> None:
    _write_status(egress_dir, {"state": "brand_new", "mode": 1, "since": "x", "checked_at": True, "proxy": None})
    status = read_status(egress_dir)
    assert (status.state, status.mode, status.since_millis, status.checked_at_millis) == (None, "", 0, 0)
    assert status.is_stale(now_millis())


@pytest.mark.parametrize(
    "raw",
    [b"", b"not json", b"[]", b"\xff\xfe", b"[" * MAX_SIDECAR_STATUS_BYTES, b" " * MAX_SIDECAR_STATUS_BYTES + b"{}"],
)
def test_bad_status_files_read_as_none(egress_dir: Path, raw: bytes) -> None:
    (egress_dir / SIDECAR_STATUS_NAME).write_bytes(raw)
    assert read_status(egress_dir) is None


def test_status_must_be_a_regular_file(egress_dir: Path, tmp_path: Path) -> None:
    assert read_status(egress_dir) is None
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps(_status()), encoding="utf-8")
    (egress_dir / SIDECAR_STATUS_NAME).symlink_to(outside)
    assert read_status(egress_dir) is None
    (egress_dir / SIDECAR_STATUS_NAME).unlink()
    os.mkfifo(egress_dir / SIDECAR_STATUS_NAME)
    assert read_status(egress_dir) is None


async def test_wait_applied(egress_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(egress_sidecar, "EGRESS_STATUS_POLL_SECONDS", 0.01)
    digest = write_config(egress_dir, _proxy())
    sidecar = FakeSidecar(egress_dir)
    sidecar.proxy_state = SidecarState.PROXY_UNREACHABLE
    async with sidecar.run():
        assert (await wait_applied(egress_dir, digest, 5)).state == SidecarState.PROXY_UNREACHABLE
    stale = now_millis() // MILLIS_PER_SECOND - SIDECAR_STALE_SECONDS - 5
    for document in (
        _status(),
        _status(config_sha256=digest, state="starting"),
        _status(config_sha256=digest, checked_at=stale),
    ):
        _write_status(egress_dir, document)
        with pytest.raises(TimeoutError):
            await wait_applied(egress_dir, digest, 0.05)
