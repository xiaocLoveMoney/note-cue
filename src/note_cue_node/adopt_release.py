"""接管与演练共用：旧网站还在运行时，先把新版本的清单、发布包与镜像都准备好。"""

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from note_cue_node.adopt_files import AdoptFiles
from note_cue_node.adopt_host import AdoptHost
from note_cue_node.config import NodeConfig
from note_cue_node.consts import ADOPT_IMAGE_NAMES, BYTES_PER_GB, MIN_FREE_DISK_GB
from note_cue_node.context import NodeContext
from note_cue_node.deployment import DEPLOY_SCRIPT
from note_cue_node.errors import NodeError
from note_cue_node.state import NodeState, ReleaseTarget
from note_cue_node.updater import fetch_bundle, fetch_target_manifest, require_installable
from note_cue_release.bundle import extract_bundle
from note_cue_release.consts import BUNDLE_FILE_NAME
from note_cue_release.errors import ReleaseError

GEN_SLOTS_SCRIPT = Path("deploy/gen_slots.py")
_BUNDLE_DIR_NAME = "bundle"

_logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PreparedRelease:
    """已验签、已下载的版本。"""

    bundle_dir: Path
    """解开的发布包，只有 root 能读，用完要删。"""
    app_image: str
    """应用镜像，按摘要引用。"""
    pull_seconds: dict[str, int]
    """每个镜像的下载耗时。"""


def prepare_release(
    context: NodeContext,
    host: AdoptHost,
    files: AdoptFiles,
    config: NodeConfig,
    state: NodeState,
    target: ReleaseTarget,
    say: Callable[[str], None],
) -> PreparedRelease:
    """验签、下载发布包并拉取镜像，不改动正在运行的网站。

    Raises:
        NodeError: 清单、发布包或镜像不能用，或硬盘不够。
        OSError: 写不进去。
    """
    work_dir = context.paths.adopt_work_dir
    files.remove(work_dir)
    files.make_private_dir(work_dir)
    manifest, _, _ = fetch_target_manifest(context, config, target)
    images = require_installable(context, config, state, manifest)
    bundle_dir = work_dir / _BUNDLE_DIR_NAME
    try:
        files.write(work_dir / BUNDLE_FILE_NAME, fetch_bundle(context, config, manifest))
        extract_bundle(work_dir / BUNDLE_FILE_NAME, bundle_dir)
    except ReleaseError as error:
        raise NodeError(f"发布包不能用：{error}") from error
    if not all((bundle_dir / script).is_file() for script in (DEPLOY_SCRIPT, GEN_SLOTS_SCRIPT)):
        raise NodeError("发布包里缺少部署脚本")
    pull_seconds = {}
    for name in ADOPT_IMAGE_NAMES:
        say(f"正在下载镜像 {name}……")
        started = time.monotonic()
        host.pull(images[name])
        pull_seconds[name] = round(time.monotonic() - started)
        _logger.info("镜像 %s 已下载，用时 %s 秒", name, pull_seconds[name])
    for path in (context.paths.state_dir, host.docker_data_dir()):
        if context.free_bytes(path) < MIN_FREE_DISK_GB * BYTES_PER_GB:
            raise NodeError(f"下载镜像之后，{path} 剩余不足 {MIN_FREE_DISK_GB} GB")
    return PreparedRelease(bundle_dir, images["note-cue"], pull_seconds)
