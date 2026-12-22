"""发布清单的签名与验签，调用系统的 ``ssh-keygen -Y``（OpenSSH 8.1 及以上）。

只有退出码 0 算通过。工具缺失、超时、异常退出都抛 ``SignatureToolError``，不会当作通过。
"""

import os
import shutil
import subprocess
import tempfile
from collections.abc import Sequence
from pathlib import Path

from note_cue_release.consts import (
    MAX_MANIFEST_BYTES,
    MAX_SIGNATURE_BYTES,
    SIGNATURE_NAMESPACE,
    SIGNER_IDENTITY,
    VERIFY_TIMEOUT_SECONDS,
)
from note_cue_release.errors import SignatureError, SignatureToolError
from note_cue_release.manifest import ReleaseManifest, parse_manifest

_TOOL_NAME = "ssh-keygen"
_TOOL_DIRECTORIES = ("/usr/bin", "/bin")
"""只在这些由系统管理的目录里找，不看 ``PATH``：更新程序以 root 运行，``PATH`` 里若有别人可写的目录，
放一个总是返回 0 的假程序就能让任何签名通过。"""
_ALLOWED_SIGNERS_FILE_NAME = "allowed_signers"
_SIGNATURE_FILE_NAME = "manifest.json.sig"
_EXIT_OK = 0
# ssh-keygen 对「签名不符、密钥读不了」返回 -1；用法错误（包括 8.1 以前不认识 -Y）返回 1
_EXIT_REJECTED = 255
_MAX_STDERR_LENGTH = 300


def verify_signature(payload: bytes, signature: bytes, allowed_signers: str) -> None:
    """核对签名由允许的密钥、以约定的身份与命名空间签出；不通过就抛异常。

    Args:
        payload: 被签名的原文，不超过 ``MAX_MANIFEST_BYTES``。
        signature: ``ssh-keygen -Y sign`` 输出的签名文件内容。
        allowed_signers: OpenSSH allowed signers 格式的公钥名单，可以有多行。必须来自可信来源。

    Raises:
        SignatureError: 签名不对，或输入为空、超长。
        SignatureToolError: ``ssh-keygen`` 不可用，没有得出结论。
    """
    _require_payload_size(payload)
    if not signature:
        raise SignatureError("签名是空的")
    if len(signature) > MAX_SIGNATURE_BYTES:
        raise SignatureError(f"签名超过 {MAX_SIGNATURE_BYTES} 字节")
    try:
        with tempfile.TemporaryDirectory() as directory:
            signers_path = Path(directory) / _ALLOWED_SIGNERS_FILE_NAME
            signature_path = Path(directory) / _SIGNATURE_FILE_NAME
            signers_path.write_bytes(allowed_signers.encode())
            signature_path.write_bytes(signature)
            _run_tool(
                [
                    *("-Y", "verify"),
                    *("-f", str(signers_path)),
                    *("-I", SIGNER_IDENTITY),
                    *("-n", SIGNATURE_NAMESPACE),
                    *("-s", str(signature_path)),
                ],
                payload,
            )
    except OSError as error:
        raise SignatureToolError(f"无法准备验签用的临时文件：{error}") from error


def sign_payload(payload: bytes, key_path: Path) -> bytes:
    """用私钥签名，返回签名文件的内容。

    Args:
        payload: 要签名的原文，不超过 ``MAX_MANIFEST_BYTES``。
        key_path: OpenSSH 私钥文件，不能带口令；带口令时直接失败，不会停下来等输入。

    Returns:
        可以直接写成 ``manifest.json.sig`` 的内容。

    Raises:
        SignatureError: 原文为空或超长，或私钥不可用。
        SignatureToolError: ``ssh-keygen`` 不可用，或没有输出签名。
    """
    _require_payload_size(payload)
    signature = _run_tool(["-Y", "sign", "-P", "", "-f", str(key_path), "-n", SIGNATURE_NAMESPACE], payload)
    if not signature:
        raise SignatureToolError(f"{_TOOL_NAME} 没有输出签名")
    return signature


def load_verified_manifest(raw: bytes, signature: bytes, allowed_signers: str) -> ReleaseManifest:
    """先验签，通过后才解析清单。

    Args:
        raw: 清单原文。
        signature: 清单的签名。
        allowed_signers: 允许的公钥名单。

    Returns:
        已验签并校验过格式的清单。

    Raises:
        SignatureError: 签名不对；此时不解析内容。
        SignatureToolError: ``ssh-keygen`` 不可用；此时不解析内容。
        ManifestError: 签名正确，但清单不符合格式。
    """
    verify_signature(raw, signature, allowed_signers)
    return parse_manifest(raw)


def _require_payload_size(payload: bytes) -> None:
    if not payload:
        raise SignatureError("要签名或验签的内容是空的")
    if len(payload) > MAX_MANIFEST_BYTES:
        raise SignatureError(f"要签名或验签的内容超过 {MAX_MANIFEST_BYTES} 字节")


def _run_tool(arguments: Sequence[str], payload: bytes) -> bytes:
    """运行 ``ssh-keygen``，原文走标准输入，返回标准输出。"""
    tool_path = shutil.which(_TOOL_NAME, path=os.pathsep.join(_TOOL_DIRECTORIES))
    if tool_path is None:
        raise SignatureToolError(f"{'、'.join(_TOOL_DIRECTORIES)} 里没有 {_TOOL_NAME}")
    try:
        result = subprocess.run(  # noqa: S603 -- 参数列表，不经 shell
            [tool_path, *arguments],
            input=payload,
            capture_output=True,
            timeout=VERIFY_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise SignatureToolError(f"{_TOOL_NAME} 超时（{VERIFY_TIMEOUT_SECONDS} 秒）") from error
    except OSError as error:
        raise SignatureToolError(f"无法运行 {_TOOL_NAME}：{error}") from error
    if result.returncode == _EXIT_OK:
        return result.stdout
    detail = ascii(result.stderr.decode("utf-8", errors="replace").strip()[:_MAX_STDERR_LENGTH])
    if result.returncode == _EXIT_REJECTED:
        raise SignatureError(f"{_TOOL_NAME} 拒绝：{detail}")
    raise SignatureToolError(f"{_TOOL_NAME} 异常退出（{result.returncode}）：{detail}")
