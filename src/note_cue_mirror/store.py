"""发布文件的静态目录，由入口网关只读挂载对外提供。

::

    download/v1.4.0/{manifest.json,manifest.json.sig,bundle.tar.gz,install.sh}
    latest/download  →  ../download/v1.4.0
"""

import os
import shutil
import tempfile
from collections.abc import Mapping
from pathlib import Path

from note_cue_mirror.errors import MirrorError
from note_cue_release.consts import FILE_NAMES, MANIFEST_FILE_NAME, MAX_MANIFEST_BYTES, SIGNATURE_FILE_NAME
from note_cue_release.errors import ManifestError
from note_cue_release.manifest import ReleaseManifest, parse_manifest
from note_cue_release.patterns import VERSION_PATTERN

_VERSIONS_DIR_NAME = "download"
_LATEST_DIR_NAME = "latest"
_LATEST_LINK_NAME = "download"
_TEMPORARY_PREFIX = ".incoming-"
_STORED_NAMES = frozenset({MANIFEST_FILE_NAME, SIGNATURE_FILE_NAME, *FILE_NAMES})
_DIRECTORY_MODE = 0o755
_FILE_MODE = 0o644


class ReleaseStore:
    """本机已有的发布文件。写入时要持有操作锁。

    Args:
        root: 静态目录，必须已存在。
    """

    def __init__(self, root: Path) -> None:
        self._versions_dir = root / _VERSIONS_DIR_NAME
        self._latest_link = root / _LATEST_DIR_NAME / _LATEST_LINK_NAME

    def list_manifests(self) -> tuple[ReleaseManifest, ...]:
        """本机已有版本的清单，按序号从大到小。

        不重新验签：入库前已经验过，而换过签名密钥后旧版本本来就验不过。

        Raises:
            MirrorError: 某个版本的清单读不了，或与目录名不符。
        """
        if not self._versions_dir.is_dir():
            return ()
        manifests = [
            self._read_manifest(path) for path in self._versions_dir.iterdir() if VERSION_PATTERN.fullmatch(path.name)
        ]
        return tuple(sorted(manifests, key=lambda manifest: manifest.sequence, reverse=True))

    def add(self, manifest: ReleaseManifest, files: Mapping[str, bytes]) -> None:
        """存入一个版本：先在临时目录里写完并刷盘，再改名，对外看不到写了一半的版本。

        Args:
            manifest: 已验签的清单。
            files: 文件名 → 内容，必须恰好是清单、签名与清单列出的文件，内容由调用方核对过。

        Raises:
            ValueError: 文件不齐或多出文件。
            OSError: 写不进去，或这个版本已经存在；不留下半个目录。
        """
        if files.keys() != _STORED_NAMES:
            raise ValueError("要存入的文件与约定的不一致")
        self._make_directory(self._versions_dir)
        self._remove_leftovers()
        temporary = Path(tempfile.mkdtemp(prefix=_TEMPORARY_PREFIX, dir=self._versions_dir))
        try:
            for name, content in files.items():
                _write_file(temporary / name, content)
            temporary.chmod(_DIRECTORY_MODE)
            _sync_directory(temporary)
            temporary.rename(self._versions_dir / manifest.version)
        except BaseException:
            shutil.rmtree(temporary, ignore_errors=True)
            raise
        _sync_directory(self._versions_dir)

    def set_latest(self, version: str) -> None:
        """让 ``latest`` 指向某个已有的版本，原子替换。

        Raises:
            MirrorError: 本机没有这个版本。
            OSError: 写不进去，原来的指向不变。
        """
        if not VERSION_PATTERN.fullmatch(version) or not (self._versions_dir / version).is_dir():
            raise MirrorError(f"本机没有版本 {ascii(version)}，不能设为最新")
        directory = self._latest_link.parent
        self._make_directory(directory)
        temporary = directory / f"{_TEMPORARY_PREFIX}{_LATEST_LINK_NAME}"
        temporary.unlink(missing_ok=True)
        temporary.symlink_to(Path("..") / _VERSIONS_DIR_NAME / version)
        temporary.replace(self._latest_link)
        _sync_directory(directory)

    def get_latest(self) -> str | None:
        """``latest`` 指向的版本号；还没有设置过时为空值。

        Raises:
            MirrorError: ``latest`` 不是这个程序建立的样子。
        """
        try:
            target = Path(os.readlink(self._latest_link))
        except FileNotFoundError:
            return None
        except OSError as error:
            raise MirrorError(f"{self._latest_link} 不是符号链接或读不了") from error
        if target != Path("..") / _VERSIONS_DIR_NAME / target.name or not VERSION_PATTERN.fullmatch(target.name):
            raise MirrorError(f"{self._latest_link} 指向了意料之外的位置")
        return target.name

    def _read_manifest(self, directory: Path) -> ReleaseManifest:
        try:
            with open(directory / MANIFEST_FILE_NAME, "rb") as source:
                manifest = parse_manifest(source.read(MAX_MANIFEST_BYTES + 1))
        except (OSError, ManifestError) as error:
            raise MirrorError(f"{directory} 里的清单不可用（{error}），请删除这个目录后重新同步") from error
        if manifest.version != directory.name:
            raise MirrorError(f"{directory} 里的清单是另一个版本的，请删除这个目录后重新同步")
        return manifest

    def _remove_leftovers(self) -> None:
        """删掉上次被强行中断时留下的临时目录。"""
        for path in self._versions_dir.glob(f"{_TEMPORARY_PREFIX}*"):
            shutil.rmtree(path)

    @staticmethod
    def _make_directory(path: Path) -> None:
        path.mkdir(exist_ok=True)
        path.chmod(_DIRECTORY_MODE)


def _write_file(path: Path, content: bytes) -> None:
    with open(path, "xb") as output:
        os.fchmod(output.fileno(), _FILE_MODE)
        output.write(content)
        output.flush()
        os.fsync(output.fileno())


def _sync_directory(path: Path) -> None:
    """把目录项刷盘，断电后改名仍然有效。"""
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
