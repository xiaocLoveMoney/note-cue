"""决定哪些版本常驻，以及常驻仓库里该有与不该有哪些镜像。只做计算，不读写任何东西。"""

from collections.abc import Collection, Iterable
from dataclasses import dataclass

from note_cue_mirror.errors import MirrorError
from note_cue_release.manifest import ReleaseManifest

ImageKey = tuple[str, str]
"""（镜像名，摘要）。"""


@dataclass(frozen=True)
class ImagePlan:
    """常驻仓库的目标状态。"""

    required: tuple[ImageKey, ...]
    """要有的镜像，最新版本的排在前面。"""
    removable: tuple[ImageKey, ...]
    """已知版本里出现过、但没有任何常驻版本在用的镜像。"""


def select_resident(
    manifests: Collection[ReleaseManifest], latest_version: str, history_versions: int
) -> tuple[ReleaseManifest, ...]:
    """常驻版本：最新版本，加上序号小于它的最近几个版本。

    序号比最新版本大的不算：那是被撤回的版本。

    Args:
        manifests: 可以常驻的正式版本。
        latest_version: 最新版本的版本号，必须在 ``manifests`` 里。
        history_versions: 历史版本的个数，可以是 0。

    Returns:
        按序号从大到小，第一个是最新版本。

    Raises:
        MirrorError: ``manifests`` 里没有最新版本。
    """
    latest = next((manifest for manifest in manifests if manifest.version == latest_version), None)
    if latest is None:
        raise MirrorError(f"没有最新版本 {latest_version} 的清单")
    older = [manifest for manifest in manifests if manifest.sequence < latest.sequence]
    older.sort(key=lambda manifest: manifest.sequence, reverse=True)
    return (latest, *older[:history_versions])


def plan_images(resident: Iterable[ReleaseManifest], known: Iterable[ReleaseManifest]) -> ImagePlan:
    """算出要有的与要删的镜像。

    按（名字，摘要）去重，不按版本：Caddy 与 PostgreSQL 的镜像常被多个版本共用，按版本删会误删。

    Args:
        resident: 常驻版本。
        known: 本机已知的全部版本。
    """
    required = _image_keys(resident)
    removable = tuple(key for key in _image_keys(known) if key not in required)
    return ImagePlan(required=tuple(required), removable=removable)


def _image_keys(manifests: Iterable[ReleaseManifest]) -> dict[ImageKey, None]:
    """去重并保持顺序。"""
    return {
        (name, digest): None
        for manifest in manifests
        for name, digests in manifest.images.items()
        for digest in digests.values()
    }
