"""从发布页取最新的清单与签名，验过签才解析。只访问配置的发布页，不调用别的接口。"""

from collections.abc import Callable
from pathlib import Path
from typing import Protocol

from note_cue_hub.consts.release_consts import (
    LATEST_DOWNLOAD_PATH,
    MANIFEST_FILE_NAME,
    MANIFEST_SIGNATURE_FILE_NAME,
)
from note_cue_release.consts import MAX_MANIFEST_BYTES, MAX_SIGNATURE_BYTES
from note_cue_release.fetch import fetch_file
from note_cue_release.manifest import ReleaseManifest
from note_cue_release.signature import load_verified_manifest

ALLOWED_SIGNERS_PATH = Path("deploy/node/allowed_signers")
"""验签公钥，随镜像带；相对工作目录，与迁移配置 ``alembic_hub.ini`` 的找法一致。"""
SIGNERS_COMMENT_PREFIX = "#"


class SignersUnavailableError(Exception):
    """验签公钥文件不存在、读不了，或还是没有公钥的占位内容。"""


class FetchFile(Protocol):
    """下载一个文件：``note_cue_release.fetch.fetch_file`` 满足这个协议。"""

    def __call__(self, url: str, *, max_bytes: int) -> bytes:
        """返回文件内容；失败抛 ``ReleaseError`` 的子类。"""
        ...


LoadManifest = Callable[[], ReleaseManifest]
"""取一次最新清单的同步函数，在线程里执行。"""


class ReleaseSource:
    """发布页（单例）。方法是同步的，调用方放到线程里执行。"""

    def __init__(
        self, base_url: str, *, signers_path: Path = ALLOWED_SIGNERS_PATH, fetch: FetchFile = fetch_file
    ) -> None:
        """
        Args:
            base_url: 发布页地址，末尾没有斜杠。
            signers_path: 验签公钥文件。
            fetch: 下载函数。
        """
        self._base_url = base_url
        self._signers_path = signers_path
        self._fetch = fetch

    def load_latest(self) -> ReleaseManifest:
        """取最新版本的清单，先验签后解析。

        Raises:
            SignersUnavailableError: 没有可用的验签公钥；此时不访问发布页。
            ReleaseError: 下载失败、签名不对、验签工具不可用或清单不合格式。
        """
        signers = self._read_signers()
        raw = self._fetch(self._latest_url(MANIFEST_FILE_NAME), max_bytes=MAX_MANIFEST_BYTES)
        signature = self._fetch(self._latest_url(MANIFEST_SIGNATURE_FILE_NAME), max_bytes=MAX_SIGNATURE_BYTES)
        return load_verified_manifest(raw, signature, signers)

    def _latest_url(self, name: str) -> str:
        return f"{self._base_url}/{LATEST_DOWNLOAD_PATH}/{name}"

    def _read_signers(self) -> str:
        try:
            text = self._signers_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as e:
            raise SignersUnavailableError(f"cannot read {self._signers_path}") from e
        lines = [line.strip() for line in text.splitlines()]
        if not any(line and not line.startswith(SIGNERS_COMMENT_PREFIX) for line in lines):
            raise SignersUnavailableError(f"no public key in {self._signers_path}")
        return text
