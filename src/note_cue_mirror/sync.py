"""一次同步：取清单并验签 → 存文件 → 复制镜像 → 切换 ``latest`` → 删除不再常驻的镜像。

某个版本失败时继续处理其他版本，失败逐条记日志并写进报告。只有全部成功才删除镜像。
"""

import hashlib
import logging
import shutil
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

from note_cue_mirror.config import MirrorConfig
from note_cue_mirror.consts import BYTES_PER_GB, GC_MARKER_NAME, MIN_FREE_DISK_GB
from note_cue_mirror.errors import MirrorError
from note_cue_mirror.images import ImageRegistry
from note_cue_mirror.lock import operation_lock
from note_cue_mirror.plan import ImageKey, plan_images, select_resident
from note_cue_mirror.store import ReleaseStore
from note_cue_mirror.upstream import has_signing_key, list_versions
from note_cue_release.consts import MANIFEST_FILE_NAME, SIGNATURE_FILE_NAME
from note_cue_release.errors import ReleaseError, SignatureError
from note_cue_release.fetch import fetch_file
from note_cue_release.manifest import ReleaseManifest
from note_cue_release.source import fetch_verified_manifest, latest_url, version_url

SignedManifest = tuple[ReleaseManifest, bytes, bytes]
"""已验签的清单、清单原文、签名原文。"""

_logger = logging.getLogger(__name__)


@dataclass
class SyncReport:
    """一次同步做了什么。"""

    latest_version: str | None = None
    """上游的最新版本；没有版本或没有公钥时为空值。"""
    added_versions: list[str] = field(default_factory=list)
    skipped_versions: list[str] = field(default_factory=list)
    """验签没通过的旧版本，不算失败。"""
    copied_images: list[ImageKey] = field(default_factory=list)
    removed_images: list[ImageKey] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)

    @property
    def is_successful(self) -> bool:
        """没有任何一步失败。"""
        return not self.failures


def run_sync(
    config: MirrorConfig, *, fetch: Callable[..., bytes] = fetch_file, registry: ImageRegistry | None = None
) -> SyncReport:
    """同步一次。

    Args:
        config: 镜像站的配置。
        fetch: 下载函数，参数同 ``fetch_file``。
        registry: 常驻仓库；默认按配置建立。

    Returns:
        做了什么、哪些步骤失败。

    Raises:
        BusyError: 另一次同步或垃圾回收正在进行。
        MirrorError: 列不出上游版本，或本机的文件不可用。
        ReleaseError: 最新版本的清单取不到或没通过验签。
        OSError: 本机文件读写失败。
    """
    with operation_lock(config.lock_path):
        allowed_signers = config.allowed_signers_path.read_text(encoding="utf-8")
        if not has_signing_key(allowed_signers):
            _logger.info("还没有发布用的公钥，不同步")
            return SyncReport()
        active_registry = registry or ImageRegistry(config.upstream_image_prefix, config.pinned_image_prefix)
        return _Synchronizer(config, allowed_signers, fetch, active_registry).run()


class _Synchronizer:
    """一次同步的全部步骤，持有操作锁时使用。"""

    def __init__(
        self, config: MirrorConfig, allowed_signers: str, fetch: Callable[..., bytes], registry: ImageRegistry
    ) -> None:
        self._config = config
        self._allowed_signers = allowed_signers
        self._fetch = fetch
        self._registry = registry
        self._store = ReleaseStore(config.releases_dir)
        self._report = SyncReport()

    def run(self) -> SyncReport:
        listed_versions = list_versions(self._config.upstream_api_url, self._fetch)
        if not listed_versions:
            _logger.info("上游还没有正式版本")
            return self._report

        latest = self._fetch_manifest(latest_url(self._config.upstream_releases_url))
        latest_version = latest[0].version
        self._report.latest_version = latest_version
        # 列表与最新版本是两次请求，中间可能刚发布了新版本
        formal_versions = tuple(dict.fromkeys((latest_version, *listed_versions)))
        self._add_missing_versions(formal_versions, latest)

        known = self._store.list_manifests()
        formal = [manifest for manifest in known if manifest.version in formal_versions]
        if all(manifest.version != latest_version for manifest in formal):
            # 没存入的原因已经记过
            return self._report
        resident = select_resident(formal, latest_version, self._config.history_versions)
        plan = plan_images(resident, known)
        missing = self._copy_images(plan.required)
        if missing.isdisjoint(plan_images(resident[:1], ()).required):
            self._switch_latest(latest_version)
        if self._report.is_successful:
            self._remove_images(plan.removable)
        return self._report

    def _add_missing_versions(self, versions: Iterable[str], latest: SignedManifest) -> None:
        stored = {manifest.version: manifest for manifest in self._store.list_manifests()}
        latest_version = latest[0].version
        if latest_version in stored and stored[latest_version] != latest[0]:
            raise MirrorError(f"上游的 {latest_version} 与本机已有的内容不同：同一个版本号不应发布两次")
        for version in versions:
            if version in stored:
                continue
            try:
                self._add_version(version, latest if version == latest_version else None)
            except SignatureError as error:
                # 只会是旧版本：最新版本的清单已经验过
                _logger.warning("跳过 %s：没通过验签（换过签名密钥时，更早的版本会这样）：%s", version, error)
                self._report.skipped_versions.append(version)
            except (ReleaseError, MirrorError, OSError) as error:
                self._fail(f"{version} 的文件没能存入：{error}")

    def _add_version(self, version: str, signed: SignedManifest | None) -> None:
        files_url = version_url(self._config.upstream_releases_url, version)
        manifest, raw, signature = signed or self._fetch_manifest(files_url)
        if manifest.version != version:
            raise MirrorError(f"清单里的版本是 {manifest.version}，与发布页的不符")
        files = {MANIFEST_FILE_NAME: raw, SIGNATURE_FILE_NAME: signature}
        for name, expected in manifest.files.items():
            content = self._fetch(f"{files_url}/{name}", max_bytes=expected.size)
            if len(content) != expected.size or hashlib.sha256(content).hexdigest() != expected.sha256:
                raise MirrorError(f"{name} 的大小或校验值与清单不符")
            files[name] = content
        self._store.add(manifest, files)
        self._report.added_versions.append(version)
        _logger.info("已存入 %s 的文件", version)

    def _fetch_manifest(self, files_url: str) -> SignedManifest:
        return fetch_verified_manifest(files_url, self._allowed_signers, self._fetch)

    def _copy_images(self, required: Iterable[ImageKey]) -> set[ImageKey]:
        """复制缺少的镜像，返回仍然缺少的。"""
        missing: set[ImageKey] = set()
        is_disk_low = False
        for name, digest in required:
            try:
                if self._registry.has(name, digest):
                    continue
                missing.add((name, digest))
                if is_disk_low:
                    continue
                if _free_disk_bytes(self._config.releases_dir) < MIN_FREE_DISK_GB * BYTES_PER_GB:
                    is_disk_low = True
                    self._fail(f"磁盘剩余不足 {MIN_FREE_DISK_GB} GB，不再复制镜像")
                    continue
                self._registry.copy(name, digest)
                if not self._registry.has(name, digest):
                    raise MirrorError("复制完成后常驻仓库里仍然没有")
            except MirrorError as error:
                missing.add((name, digest))
                self._fail(f"镜像 {name}@{digest} 没能就绪：{error}")
                continue
            missing.discard((name, digest))
            self._report.copied_images.append((name, digest))
            _logger.info("已复制镜像 %s@%s", name, digest)
        return missing

    def _switch_latest(self, version: str) -> None:
        if self._store.get_latest() == version:
            return
        self._store.set_latest(version)
        _logger.info("latest 已指向 %s", version)

    def _remove_images(self, removable: Iterable[ImageKey]) -> None:
        for name, digest in removable:
            try:
                if not self._registry.has(name, digest):
                    continue
                # 先写标记再删：中途被打断时，删掉的镜像也会被回收
                (self._config.state_dir / GC_MARKER_NAME).touch()
                self._registry.delete(name, digest)
            except MirrorError as error:
                self._fail(f"镜像 {name}@{digest} 没能删除：{error}")
                continue
            self._report.removed_images.append((name, digest))
            _logger.info("已删除不再常驻的镜像 %s@%s", name, digest)

    def _fail(self, message: str) -> None:
        _logger.error("%s", message)
        self._report.failures.append(message)


def _free_disk_bytes(path: Path) -> int:
    """静态目录所在磁盘的剩余空间；两个仓库的数据与它在同一个上级目录下。"""
    return shutil.disk_usage(path).free
