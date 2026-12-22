"""清单签名：用真的 ``ssh-keygen`` 签与验；工具缺失、超时、异常退出用替身脚本。"""

import secrets
import subprocess
from pathlib import Path
from typing import Any

import pytest

from note_cue_release import signature as signature_module
from note_cue_release.consts import MAX_MANIFEST_BYTES, MAX_SIGNATURE_BYTES, SIGNATURE_NAMESPACE, SIGNER_IDENTITY
from note_cue_release.errors import ManifestError, ReleaseError, SignatureError, SignatureToolError
from note_cue_release.signature import load_verified_manifest, sign_payload, verify_signature
from tests.release.conftest import KEYGEN_TIMEOUT_SECONDS, SigningKey, encode

PAYLOAD = b"payload to sign\n"
SHORT_TIMEOUT_SECONDS = 0.2


def _sign_with_namespace(key: SigningKey, namespace: str) -> bytes:
    result = subprocess.run(  # noqa: S603
        ["ssh-keygen", "-Y", "sign", "-f", str(key.path), "-n", namespace],  # noqa: S607
        input=PAYLOAD,
        check=True,
        capture_output=True,
        timeout=KEYGEN_TIMEOUT_SECONDS,
    )
    return result.stdout


def _use_fake_tool(directory: Path, monkeypatch: pytest.MonkeyPatch, body: str) -> None:
    tool = directory / "ssh-keygen"
    tool.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    tool.chmod(0o755)
    monkeypatch.setattr(signature_module, "_TOOL_DIRECTORIES", (str(directory),))


@pytest.fixture(scope="module")
def signed(signing_key: SigningKey) -> bytes:
    return sign_payload(PAYLOAD, signing_key.path)


def test_valid_signature_passes(signed: bytes, signing_key: SigningKey) -> None:
    assert signed.startswith(b"-----BEGIN SSH SIGNATURE-----")
    assert len(signed) <= MAX_SIGNATURE_BYTES
    verify_signature(PAYLOAD, signed, signing_key.allowed_line())


def test_largest_payload_passes(signing_key: SigningKey) -> None:
    payload = b"x" * MAX_MANIFEST_BYTES
    verify_signature(payload, sign_payload(payload, signing_key.path), signing_key.allowed_line())


@pytest.mark.parametrize("index", [0, len(PAYLOAD) // 2, len(PAYLOAD) - 1])
def test_changed_byte_is_rejected(index: int, signed: bytes, signing_key: SigningKey) -> None:
    changed = bytearray(PAYLOAD)
    changed[index] ^= 1
    with pytest.raises(SignatureError):
        verify_signature(bytes(changed), signed, signing_key.allowed_line())


@pytest.mark.parametrize("payload", [PAYLOAD + b"\n", PAYLOAD[:-1], b""])
def test_changed_length_is_rejected(payload: bytes, signed: bytes, signing_key: SigningKey) -> None:
    with pytest.raises(SignatureError):
        verify_signature(payload, signed, signing_key.allowed_line())


def test_changed_signature_is_rejected(signed: bytes, signing_key: SigningKey) -> None:
    lines = signed.splitlines(keepends=True)
    middle = lines[2]
    lines[2] = (b"B" if middle[:1] == b"A" else b"A") + middle[1:]
    with pytest.raises(SignatureError):
        verify_signature(PAYLOAD, b"".join(lines), signing_key.allowed_line())


def test_other_namespace_is_rejected(signing_key: SigningKey) -> None:
    """允许名单不限制命名空间时也拒绝，校验不依赖名单写得对不对。"""
    unrestricted = f"{SIGNER_IDENTITY} {signing_key.public_key}\n"
    verify_signature(PAYLOAD, _sign_with_namespace(signing_key, SIGNATURE_NAMESPACE), unrestricted)
    with pytest.raises(SignatureError):
        verify_signature(PAYLOAD, _sign_with_namespace(signing_key, "file"), unrestricted)


def test_other_key_is_rejected(signed: bytes, other_key: SigningKey) -> None:
    with pytest.raises(SignatureError):
        verify_signature(PAYLOAD, signed, other_key.allowed_line())


def test_other_identity_is_rejected(signed: bytes, signing_key: SigningKey) -> None:
    with pytest.raises(SignatureError):
        verify_signature(PAYLOAD, signed, signing_key.allowed_line(identity="someone-else"))


@pytest.mark.parametrize("signature", [b"", b"\n", b"not a signature", b"x" * (MAX_SIGNATURE_BYTES + 1)])
def test_malformed_signature_is_rejected(signature: bytes, signing_key: SigningKey) -> None:
    with pytest.raises(SignatureError):
        verify_signature(PAYLOAD, signature, signing_key.allowed_line())


@pytest.mark.parametrize("allowed_signers", ["", "# 只有注释\n", "garbage\n"])
def test_unusable_allowed_signers_is_rejected(allowed_signers: str, signed: bytes) -> None:
    with pytest.raises(SignatureError):
        verify_signature(PAYLOAD, signed, allowed_signers)


def test_oversized_input_never_reaches_the_tool(
    signed: bytes, signing_key: SigningKey, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """替身对任何输入都返回通过，所以抛错只能来自长度检查。"""
    _use_fake_tool(tmp_path, monkeypatch, "exit 0")
    allowed = signing_key.allowed_line()
    verify_signature(PAYLOAD, signed, allowed)
    with pytest.raises(SignatureError):
        verify_signature(b"x" * (MAX_MANIFEST_BYTES + 1), signed, allowed)
    with pytest.raises(SignatureError):
        verify_signature(PAYLOAD, b"x" * (MAX_SIGNATURE_BYTES + 1), allowed)
    with pytest.raises(SignatureError):
        verify_signature(PAYLOAD, b"", allowed)
    with pytest.raises(SignatureError):
        sign_payload(b"x" * (MAX_MANIFEST_BYTES + 1), signing_key.path)


def test_both_keys_pass_during_rotation(signed: bytes, signing_key: SigningKey, other_key: SigningKey) -> None:
    allowed = f"# 换密钥期间两行都在\n{signing_key.allowed_line()}{other_key.allowed_line()}"
    verify_signature(PAYLOAD, signed, allowed)
    verify_signature(PAYLOAD, sign_payload(PAYLOAD, other_key.path), allowed)


def test_missing_tool_is_not_a_pass(
    signed: bytes, signing_key: SigningKey, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(signature_module, "_TOOL_DIRECTORIES", (str(tmp_path),))
    with pytest.raises(SignatureToolError):
        verify_signature(PAYLOAD, signed, signing_key.allowed_line())
    with pytest.raises(SignatureToolError):
        sign_payload(PAYLOAD, signing_key.path)


def test_tool_on_path_is_ignored(signing_key: SigningKey, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``PATH`` 最前面放一个总是返回 0 的假程序：不会用到它，乱写的签名仍被拒绝。"""
    marker = tmp_path / "called"
    tool = tmp_path / "ssh-keygen"
    tool.write_text(f"#!/bin/sh\n: > '{marker}'\nexit 0\n", encoding="utf-8")
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=":")
    with pytest.raises(SignatureError):
        verify_signature(PAYLOAD, b"garbage", signing_key.allowed_line())
    assert not marker.exists()


def test_timeout_is_not_a_pass(
    signed: bytes, signing_key: SigningKey, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use_fake_tool(tmp_path, monkeypatch, "exec /bin/sleep 30")
    monkeypatch.setattr(signature_module, "VERIFY_TIMEOUT_SECONDS", SHORT_TIMEOUT_SECONDS)
    with pytest.raises(SignatureToolError, match="超时"):
        verify_signature(PAYLOAD, signed, signing_key.allowed_line())
    with pytest.raises(SignatureToolError, match="超时"):
        sign_payload(PAYLOAD, signing_key.path)


@pytest.mark.parametrize("body", ["exit 1", "kill -9 $$"], ids=["usage-error", "killed"])
def test_abnormal_exit_is_a_tool_error(
    body: str, signed: bytes, signing_key: SigningKey, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """8.1 以前的 ``ssh-keygen`` 不认识 ``-Y``，打印用法后以 1 退出；这不能说明签名是假的。"""
    _use_fake_tool(tmp_path, monkeypatch, body)
    with pytest.raises(SignatureToolError):
        verify_signature(PAYLOAD, signed, signing_key.allowed_line())


def test_unusable_temporary_directory_is_a_tool_error(
    signed: bytes, signing_key: SigningKey, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path / "missing"))
    with pytest.raises(SignatureToolError):
        verify_signature(PAYLOAD, signed, signing_key.allowed_line())


def test_signing_failure_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, signing_key: SigningKey) -> None:
    with pytest.raises(SignatureError):
        sign_payload(PAYLOAD, tmp_path / "missing")
    _use_fake_tool(tmp_path, monkeypatch, "exit 0")
    with pytest.raises(SignatureToolError):
        sign_payload(PAYLOAD, signing_key.path)


def test_key_with_passphrase_fails_without_prompting(tmp_path: Path) -> None:
    key = SigningKey(tmp_path, "locked", passphrase=secrets.token_hex())
    with pytest.raises(SignatureError):
        sign_payload(PAYLOAD, key.path)


def test_errors_are_distinct() -> None:
    """节点对两者的处理不同：签名不对是拒绝，工具不可用是环境问题。"""
    assert issubclass(SignatureError, ReleaseError)
    assert issubclass(SignatureToolError, ReleaseError)
    assert not issubclass(SignatureToolError, SignatureError)


def test_verified_manifest_is_loaded(document: dict[str, Any], signing_key: SigningKey) -> None:
    raw = encode(document)
    manifest = load_verified_manifest(raw, sign_payload(raw, signing_key.path), signing_key.allowed_line())
    assert manifest.sequence == document["sequence"]


def test_signed_but_invalid_manifest_is_rejected(signing_key: SigningKey) -> None:
    with pytest.raises(ManifestError):
        load_verified_manifest(PAYLOAD, sign_payload(PAYLOAD, signing_key.path), signing_key.allowed_line())


def test_unverified_content_is_never_parsed(
    document: dict[str, Any], signing_key: SigningKey, other_key: SigningKey, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = encode(document)
    good, bad = sign_payload(raw, signing_key.path), sign_payload(raw, other_key.path)
    parsed: list[bytes] = []
    monkeypatch.setattr(signature_module, "parse_manifest", parsed.append)

    with pytest.raises(SignatureError):
        load_verified_manifest(raw, bad, signing_key.allowed_line())
    assert parsed == []
    load_verified_manifest(raw, good, signing_key.allowed_line())
    assert parsed == [raw]
