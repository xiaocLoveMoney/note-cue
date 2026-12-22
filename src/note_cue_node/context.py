"""一次运行用到的外部依赖，测试时逐项替换。"""

import logging
import platform
import shutil
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from note_cue_node.config import NodeConfig, NodePaths
from note_cue_node.consts import (
    MANIFEST_FILE_NAME,
    MAX_ALLOWED_SIGNERS_BYTES,
    MILLIS_PER_SECOND,
    PRIVATE_DIR_MODE,
    PUBLIC_DIR_MODE,
    SIGNATURE_FILE_NAME,
    RunningStep,
)
from note_cue_node.deployment import Deployment
from note_cue_node.errors import StateError
from note_cue_node.exchange import write_status
from note_cue_node.files import read_limited
from note_cue_node.hub_client import HubClient
from note_cue_node.state import NodeState, load_state, save_state
from note_cue_release.consts import MAX_MANIFEST_BYTES, MAX_SIGNATURE_BYTES
from note_cue_release.fetch import fetch_file
from note_cue_release.manifest import ReleaseManifest
from note_cue_release.signature import load_verified_manifest

_logger = logging.getLogger(__name__)

_ARCHITECTURES = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}


def detect_arch() -> str:
    """本机架构，取值与清单一致；不支持时返回空串。"""
    return _ARCHITECTURES.get(platform.machine().lower(), "")


def free_disk_bytes(path: Path) -> int:
    """目录所在磁盘的剩余字节数。"""
    return shutil.disk_usage(path).free


@dataclass
class NodeContext:
    """路径与外部依赖。"""

    paths: NodePaths
    deployment: Deployment
    fetch: Callable[..., bytes] = fetch_file
    create_hub_client: Callable[[str], HubClient] = HubClient
    arch: str = field(default_factory=detect_arch)
    free_bytes: Callable[[Path], int] = free_disk_bytes
    now: Callable[[], int] = lambda: time.time_ns() // (1_000_000_000 // MILLIS_PER_SECOND)
    sleep: Callable[[float], None] = time.sleep

    def prepare_directories(self) -> None:
        """建好本机目录。请求目录归前台容器所有，由安装脚本创建，这里不碰。"""
        self.paths.state_dir.mkdir(mode=PUBLIC_DIR_MODE, parents=True, exist_ok=True)
        self.paths.public_dir.mkdir(mode=PUBLIC_DIR_MODE, exist_ok=True)
        self.paths.log_dir.mkdir(mode=PRIVATE_DIR_MODE, parents=True, exist_ok=True)

    def load_state(self) -> NodeState:
        """读取状态，见 ``state.load_state``。"""
        return load_state(self.paths.state_file)

    def save_state(self, state: NodeState) -> None:
        """落盘状态，见 ``state.save_state``。"""
        save_state(self.paths.state_file, state)

    def publish_status(self, state: NodeState, running_step: RunningStep = RunningStep.NONE) -> None:
        """写出供前台显示的状态。只影响显示，写不进去时记日志，不打断正在进行的操作。"""
        try:
            write_status(self.paths.public_dir, state, running_step, self.now())
        except OSError as error:
            _logger.error("状态文件没能写入：%s", error)

    def allowed_signers(self) -> str:
        """读取验签公钥。

        Raises:
            StateError: 文件缺失或读不了。
        """
        try:
            return read_limited(self.paths.allowed_signers, MAX_ALLOWED_SIGNERS_BYTES).decode("utf-8")
        except (OSError, ValueError) as error:
            raise StateError(f"验签公钥 {self.paths.allowed_signers} 不可用（{error}），请重新运行安装命令") from error

    def fetch_manifest(self, base_url: str) -> tuple[ReleaseManifest, bytes, bytes]:
        """下载清单与签名，先验签再解析。

        Args:
            base_url: 清单所在的网址前缀，末尾不带斜杠。

        Returns:
            已验签的清单、清单原文、签名原文。

        Raises:
            ReleaseError: 下载、验签或解析失败，一律当作拒绝。
            StateError: 验签公钥不可用。
        """
        raw = self.fetch(f"{base_url}/{MANIFEST_FILE_NAME}", max_bytes=MAX_MANIFEST_BYTES)
        signature = self.fetch(f"{base_url}/{SIGNATURE_FILE_NAME}", max_bytes=MAX_SIGNATURE_BYTES)
        return load_verified_manifest(raw, signature, self.allowed_signers()), raw, signature

    def fetch_latest_manifest(self, config: NodeConfig) -> ReleaseManifest:
        """取发布页上最新的清单，异常同 ``fetch_manifest``。"""
        return self.fetch_manifest(f"{config.release_base_url}/latest/download")[0]


def release_url(config: NodeConfig, version: str) -> str:
    """某个版本的文件所在的网址前缀。"""
    return f"{config.release_base_url}/download/{version}"
