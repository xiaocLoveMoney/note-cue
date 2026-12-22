"""发布页的网址规则，以及「下载清单与签名、先验签再解析」。"""

from collections.abc import Callable

from note_cue_release.consts import (
    MANIFEST_FILE_NAME,
    MAX_MANIFEST_BYTES,
    MAX_SIGNATURE_BYTES,
    SIGNATURE_FILE_NAME,
)
from note_cue_release.fetch import fetch_file
from note_cue_release.manifest import ReleaseManifest
from note_cue_release.signature import load_verified_manifest


def latest_url(base_url: str) -> str:
    """最新版本的文件所在的网址前缀。

    Args:
        base_url: 发布页地址，末尾没有斜杠。
    """
    return f"{base_url}/latest/download"


def version_url(base_url: str, version: str) -> str:
    """某个版本的文件所在的网址前缀。

    Args:
        base_url: 发布页地址，末尾没有斜杠。
        version: 版本号，例如 ``v1.2.3``。
    """
    return f"{base_url}/download/{version}"


def fetch_verified_manifest(
    files_url: str, allowed_signers: str, fetch: Callable[..., bytes] = fetch_file
) -> tuple[ReleaseManifest, bytes, bytes]:
    """下载清单与签名，先验签再解析。

    Args:
        files_url: 清单所在的网址前缀，由 ``latest_url`` 或 ``version_url`` 得出。
        allowed_signers: 允许的公钥名单。
        fetch: 下载函数，参数同 ``fetch_file``。

    Returns:
        已验签的清单、清单原文、签名原文。

    Raises:
        ReleaseError: 下载、验签或解析失败，一律当作拒绝。
    """
    raw = fetch(f"{files_url}/{MANIFEST_FILE_NAME}", max_bytes=MAX_MANIFEST_BYTES)
    signature = fetch(f"{files_url}/{SIGNATURE_FILE_NAME}", max_bytes=MAX_SIGNATURE_BYTES)
    return load_verified_manifest(raw, signature, allowed_signers), raw, signature
