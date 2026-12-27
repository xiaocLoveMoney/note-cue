"""接管备份：停掉旧容器之后制作，撤回时按它恢复。

目录里没有 ``COMPLETE`` 的备份不能用来恢复。备份含全部密钥与 QQ 登录态，与 ``.env`` 同等敏感。
"""

import hashlib
import os
import sqlite3
import stat
from contextlib import closing
from pathlib import Path

from note_cue_node.adopt_files import (
    CONFIG_DIR_NAME,
    DATA_DIR,
    DATABASE_FILE,
    DATABASE_FILES,
    ENV_FILES,
    LLBOT_DATA_DIR,
    AdoptFiles,
    dump_entries,
    file_digest,
    load_entries,
    tree_bytes,
    walk,
)
from note_cue_node.consts import MAX_BACKUP_INDEX_BYTES, PRIVATE_FILE_MODE, SINGLE_USER_REVISION
from note_cue_node.errors import NodeError
from note_cue_node.files import read_limited, sync_directory

RELEASES_DIR = "releases"
_ENTRIES_FILE = "ENTRIES.json"
_DIGESTS_FILE = "SHA256SUMS"
_COMPLETE_FILE = "COMPLETE"
_AFTER_DIR = "after-adopt"
_MOVED_FILE = "MOVED"
_UNLISTED = frozenset({_DIGESTS_FILE, _COMPLETE_FILE, _AFTER_DIR})
_SETTINGS = (*ENV_FILES, "compose.yaml", "deploy", CONFIG_DIR_NAME)
_DIRECTORIES = frozenset({LLBOT_DATA_DIR, "deploy", CONFIG_DIR_NAME})
_NODE_DATA = ("data/llbot-slots", "data/proxy-slots")
_FIXED_NAMES = (*DATABASE_FILES, LLBOT_DATA_DIR, *_SETTINGS)
"""要备份的各项，另加旧版本的源码。"""
_DEPLOY_STATE_PREFIX = ".deploy"
"""部署脚本自己的文件：现场、记录、锁与旧文件快照。"""


def backup_bytes(source: Path, old_tag: str) -> int:
    """备份大约要占多少空间。"""
    return sum(tree_bytes(source / name) for name in _backed_up_names(old_tag))


def irregular_names(source: Path) -> list[str]:
    """要备份的各项里，存在却不是普通文件（或普通目录）的。符号链接指向的内容不会进备份，撤回时就找不回来。"""
    return [name for name in _FIXED_NAMES if not _is_plain_or_missing(source / name, name in _DIRECTORIES)]


class AdoptBackup:
    """一次接管的备份。"""

    def __init__(self, directory: Path, old_tag: str, files: AdoptFiles) -> None:
        """``directory`` 是这次接管专用的目录，``old_tag`` 是旧应用的版本。"""
        self._directory = directory
        self._old_tag = old_tag
        self._files = files

    @property
    def is_complete(self) -> bool:
        """有没有做完；没做完说明还没走到移动目录那一步。"""
        return (self._directory / _COMPLETE_FILE).is_file()

    def create(self, source: Path, work_dir: Path) -> None:
        """备份 ``source``，核对数据库副本之后才标记完成。

        Raises:
            NodeError: 有要备份的东西是符号链接，或数据库的副本不完整。
            OSError: 读写失败。
        """
        if irregular := irregular_names(source):
            raise NodeError(f"不是普通文件或目录，没法备份：{'、'.join(irregular)}")
        self._files.make_private_dir(self._directory)
        for name in _backed_up_names(self._old_tag):
            if os.path.lexists(source / name):
                self._files.make_private_dir((self._directory / name).parent)
                self._files.copy(source / name, self._directory / name)
        self._require_same_database(source)
        self._check_database(work_dir)
        self._files.write(self._directory / _ENTRIES_FILE, dump_entries(self._files.read_entries(source)))
        digests = self._digests()
        self._files.write(self._directory / _DIGESTS_FILE, digests)
        # 先让全部内容落盘，再写完成标记
        os.sync()
        self._files.write(self._directory / _COMPLETE_FILE, f"{_digest_of(digests)}\n".encode())
        sync_directory(self._directory.parent)

    def verify(self) -> None:
        """核对备份没有缺损。

        Raises:
            NodeError: 与制作时不一样。
        """
        try:
            raw = read_limited(self._directory / _DIGESTS_FILE, MAX_BACKUP_INDEX_BYTES)
            expected = read_limited(self._directory / _COMPLETE_FILE, MAX_BACKUP_INDEX_BYTES).decode().strip()
            is_intact = _digest_of(raw) == expected and self._digests() == raw
        except (OSError, ValueError) as error:
            raise NodeError(f"接管备份读不了（{type(error).__name__}）：{self._directory}") from error
        if not is_intact:
            raise NodeError(f"接管备份与制作时不一样，没有用它恢复：{self._directory}")

    def restore(self, target: Path) -> None:
        """把部署目录改回接管之前的样子：数据库、设置、部署文件、属主。可以重复执行，备份本身不变。

        接管之后产生的数据移到备份目录的 ``after-adopt/``，只移一次。

        Raises:
            NodeError: 备份缺损。
            OSError: 读写失败。
        """
        self.verify()
        entries = load_entries(self._directory / _ENTRIES_FILE)
        self._set_aside(target)
        for name in (*DATABASE_FILES, *_SETTINGS):
            self._files.replace_from(self._directory / name, target / name, entries, name)
        old_release = f"{RELEASES_DIR}/{self._old_tag}"
        if not (target / old_release).exists():
            (target / RELEASES_DIR).mkdir(exist_ok=True)
            self._files.replace_from(self._directory / old_release, target / old_release, entries, old_release)
        for path in [*target.iterdir(), *(target / RELEASES_DIR).iterdir()]:
            if path.relative_to(target).as_posix() not in entries and (path.parent != target or _is_leftover(path)):
                self._files.remove(path)
        self._files.apply_entries(target, entries)
        os.sync()

    def _set_aside(self, target: Path) -> None:
        """移走新版本的数据。全部移完才写标记；有标记说明现在的数据库是恢复到一半的，不能再当成新版本的。"""
        after = self._directory / _AFTER_DIR
        if (after / _MOVED_FILE).exists():
            return
        self._files.make_private_dir(after / DATA_DIR)
        for name in (*DATABASE_FILES, *_NODE_DATA):
            if os.path.lexists(target / name) and not os.path.lexists(after / name):
                self._files.rename(target / name, after / name)
        self._files.write(after / _MOVED_FILE, b"", PRIVATE_FILE_MODE)

    def _digests(self) -> bytes:
        """每个文件一行「SHA-256、两个空格、路径」。只整份比较，不逐行解析：文件名里可以有换行或不是 UTF-8。"""
        digests = {
            path.relative_to(self._directory).as_posix(): file_digest(path)
            for name in sorted(set(os.listdir(self._directory)) - _UNLISTED)
            for path in walk(self._directory / name)
            if stat.S_ISREG(path.lstat().st_mode)
        }
        return os.fsencode("".join(f"{digest}  {name}\n" for name, digest in sorted(digests.items())))

    def _require_same_database(self, source: Path) -> None:
        """旧网站已经停了，库文件不会再变：副本必须一个不少，内容逐字节相同。"""
        originals, copies = (_database_digests(root) for root in (source, self._directory))
        if DATABASE_FILE not in copies or copies != originals:
            raise NodeError("备份里的数据库与原来的不一样")

    def _check_database(self, work_dir: Path) -> None:
        """打开数据库会改动 ``-wal`` 与 ``-shm``，所以另外复制一份来检查。"""
        copy_dir = work_dir / "integrity"
        self._files.remove(copy_dir)
        self._files.make_private_dir(copy_dir)
        for name in DATABASE_FILES:
            if (self._directory / name).exists():
                self._files.copy(self._directory / name, copy_dir / Path(name).name)
        try:
            # rw 不会新建文件：库不在时要报错，不能去检查一个空库
            address = f"{(copy_dir / Path(DATABASE_FILE).name).absolute().as_uri()}?mode=rw"
            with closing(sqlite3.connect(address, uri=True)) as connection:
                is_intact = connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
                revisions = connection.execute("SELECT version_num FROM alembic_version").fetchall()
        except sqlite3.Error as error:
            raise NodeError(f"备份出来的数据库打不开（{type(error).__name__}）") from error
        finally:
            self._files.remove(copy_dir)
        if not is_intact:
            raise NodeError("备份出来的数据库没有通过完整性检查")
        if revisions != [(SINGLE_USER_REVISION,)]:
            raise NodeError(f"备份出来的数据库版本不是 {SINGLE_USER_REVISION}")


def _backed_up_names(old_tag: str) -> tuple[str, ...]:
    return (*_FIXED_NAMES, f"{RELEASES_DIR}/{old_tag}")


def _is_plain_or_missing(path: Path, is_directory: bool) -> bool:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        # 网站在运行时 -wal 与 -shm 随时会出现或消失
        return True
    return stat.S_ISDIR(mode) if is_directory else stat.S_ISREG(mode)


def _database_digests(root: Path) -> dict[str, str]:
    return {name: file_digest(root / name) for name in DATABASE_FILES if os.path.lexists(root / name)}


def _is_leftover(path: Path) -> bool:
    """部署脚本的文件，或原子写入时断电留下的临时文件；后者可能是带着密钥的 ``.env``。"""
    return path.name.startswith(_DEPLOY_STATE_PREFIX) or (path.name.startswith(".") and path.name.endswith(".tmp"))


def _digest_of(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()
