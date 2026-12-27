"""接管时对文件的改动。每个改动先核对目标在允许写的位置里（契约 N8），不跟随符号链接。"""

import errno
import hashlib
import json
import os
import shutil
import stat
from collections.abc import Callable, Iterator, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from note_cue_node.consts import MAX_BACKUP_INDEX_BYTES, PRIVATE_DIR_MODE, PRIVATE_FILE_MODE, PUBLIC_DIR_MODE
from note_cue_node.errors import NodeError
from note_cue_node.files import read_limited, require_int, sync_directory, write_atomic

DATA_DIR = "data"
DATABASE_FILE = "data/note_cue.db"
DATABASE_FILES = (DATABASE_FILE, f"{DATABASE_FILE}-wal", f"{DATABASE_FILE}-shm")
LLBOT_DATA_DIR = "data/llbot"
ENV_FILES = (".env", ".env.save")
CONFIG_DIR_NAME = "config"
_CHUNK_BYTES = 1024 * 1024
_PERMISSION_BITS = 0o7777
_SAFE_FILE_BITS = 0o755
"""root 接手后，普通文件去掉别人的写权限与 setuid 之类的特殊位。"""
_READABLE_BITS = 0o444
_MAX_ID = 2**32 - 1
_ENTRY_LENGTH = 3
_ROOT = 0


@dataclass(frozen=True)
class Entry:
    """一个文件原来的权限与属主；符号链接另记指向哪里。"""

    mode: int
    uid: int
    gid: int
    target: str | None = None


class AdoptFiles:
    """改动文件的唯一入口。"""

    def __init__(
        self,
        writable: Sequence[Path],
        get_owner: Callable[[Path], tuple[int, int]],
        set_owner: Callable[[Path, int, int], None],
    ) -> None:
        """
        Args:
            writable: 允许写的位置，含其下的全部内容。
            get_owner: 查属主，不跟随符号链接。
            set_owner: 改属主，不跟随符号链接。
        """
        self._writable = tuple(writable)
        self._get_owner = get_owner
        self._set_owner = set_owner

    # ---------- 改动 ----------

    def write(self, path: Path, content: bytes, mode: int = PRIVATE_FILE_MODE) -> None:
        """原子写入一个文件。"""
        self._check(path)
        write_atomic(path, content, mode)

    def make_private_dir(self, path: Path) -> None:
        """建只有 root 能进的目录，上级没有时一并建。"""
        self._check(path)
        path.mkdir(mode=PRIVATE_DIR_MODE, parents=True, exist_ok=True)
        path.chmod(PRIVATE_DIR_MODE)

    def remove(self, path: Path) -> None:
        """删除文件、链接或整个目录；已经没有时什么都不做。"""
        self._check(path)
        try:
            is_directory = stat.S_ISDIR(path.lstat().st_mode)
        except FileNotFoundError:
            return
        if is_directory:
            shutil.rmtree(path)
        else:
            path.unlink()

    def rename(self, source: Path, target: Path) -> None:
        """在同一文件系统内改名，并把两边的目录刷盘。目标不能已有内容。"""
        self._check(source)
        self._check(target)
        # 目标是已有的文件时 rename 会悄悄覆盖它
        if os.path.lexists(target) and not stat.S_ISDIR(target.lstat().st_mode):
            raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), str(target))
        source.rename(target)
        sync_directory(target.parent)
        sync_directory(source.parent)

    def copy(self, source: Path, target: Path) -> None:
        """复制文件或目录，目标不能已存在。副本的文件一律 0600、目录 0700；链接、设备等特殊文件跳过。"""
        self._check(target)
        mode = source.lstat().st_mode
        if stat.S_ISREG(mode):
            _copy_file(source, target)
        elif stat.S_ISDIR(mode):
            target.mkdir(mode=PRIVATE_DIR_MODE)
            for name in sorted(os.listdir(source)):
                self.copy(source / name, target / name)

    def replace_from(self, source: Path, target: Path, entries: dict[str, Entry], name: str) -> None:
        """用备份里的一项换掉 ``target``，权限与属主照 ``entries``；备份里没有它就只删除。可以重复执行。

        Args:
            source: 备份里的文件或目录。
            target: 要换掉的位置。
            entries: ``read_entries`` 的结果。
            name: 这一项在 ``entries`` 里的路径。
        """
        candidate = target.with_name(f"{target.name}.restoring")
        self.remove(candidate)
        if not os.path.lexists(source):
            self.remove(target)
            return
        self.copy(source, candidate)
        self._restore_links(candidate, entries, name)
        self.apply_entries(candidate, entries, name)
        if stat.S_ISDIR(source.lstat().st_mode):
            self.remove(target)
        os.replace(candidate, target)

    def _restore_links(self, root: Path, entries: dict[str, Entry], name: str) -> None:
        for path, entry in entries.items():
            if entry.target is not None and path.startswith(f"{name}/"):
                (root / path[len(name) + 1 :]).symlink_to(entry.target)

    def set_tree_owner(self, root: Path, uid: int, gid: int) -> None:
        """整棵目录改属主。"""
        self._check(root)
        for path in walk(root):
            self._set_owner(path, uid, gid)

    def seize(self, root: Path) -> None:
        """部署目录改为 root 所有，``data/`` 除外：以后 root 会执行里面的脚本。

        从上往下改：目录先归 root，别的用户就换不掉里面还没改到的文件。
        """
        self._check(root)
        for path in walk(root, skipped=DATA_DIR):
            self._set_owner(path, _ROOT, _ROOT)
            mode = path.lstat().st_mode
            if stat.S_ISDIR(mode):
                path.chmod(PUBLIC_DIR_MODE)
            elif stat.S_ISREG(mode):
                path.chmod(_seized_mode(path.relative_to(root), stat.S_IMODE(mode)))

    def apply_entries(self, root: Path, entries: dict[str, Entry], name: str = "") -> None:
        """把 ``root`` 下的权限与属主改回记录的样子，没有记录的沿用最近的上级目录的属主。

        不碰部署目录里的 ``data/``。从下往上改，做到一半时目录仍归 root。
        """
        self._check(root)
        for path in reversed(list(walk(root, skipped=DATA_DIR if not name else None))):
            relative = "/".join((*([name] if name else []), *path.relative_to(root).parts)) or "."
            entry = entries.get(relative)
            if entry is None:
                parent = _nearest(entries, relative)
                self._set_owner(path, parent.uid, parent.gid)
                continue
            if not stat.S_ISLNK(path.lstat().st_mode):
                path.chmod(entry.mode)
            self._set_owner(path, entry.uid, entry.gid)

    # ---------- 读取 ----------

    def read_entries(self, root: Path) -> dict[str, Entry]:
        """记下部署目录的权限与属主；``data/`` 里只记数据库与 LLBot 的数据。"""
        paths = list(walk(root, skipped=DATA_DIR))
        paths += [path for name in DATABASE_FILES if os.path.lexists(path := root / name)]
        if (llbot := root / LLBOT_DATA_DIR).is_dir():
            paths += walk(llbot)
        return {path.relative_to(root).as_posix(): self._entry_of(path) for path in paths}

    def _entry_of(self, path: Path) -> Entry:
        mode = path.lstat().st_mode
        uid, gid = self._get_owner(path)
        return Entry(mode & _PERMISSION_BITS, uid, gid, os.readlink(path) if stat.S_ISLNK(mode) else None)

    def _check(self, path: Path) -> None:
        if ".." in path.parts or not any(path == root or root in path.parents for root in self._writable):
            raise NodeError(f"不允许写这个位置：{path}")


def walk(root: Path, skipped: str | None = None) -> Iterator[Path]:
    """自上而下列出目录里的全部内容，含它自己；不进符号链接。

    Args:
        root: 目录或文件。
        skipped: 最外层要跳过的名字。
    """
    yield root
    if not stat.S_ISDIR(root.lstat().st_mode):
        return
    for name in sorted(os.listdir(root)):
        if name != skipped:
            yield from walk(root / name)


def tree_bytes(path: Path) -> int:
    """文件或目录里普通文件的总字节数；不存在时为 0。"""
    with suppress(FileNotFoundError):
        return sum(item.lstat().st_size for item in walk(path) if stat.S_ISREG(item.lstat().st_mode))
    return 0


def file_digest(path: Path) -> str:
    """普通文件的 SHA-256，不跟随符号链接。"""
    digest = hashlib.sha256()
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with open(descriptor, "rb") as source:
        while chunk := source.read(_CHUNK_BYTES):
            digest.update(chunk)
    return digest.hexdigest()


def dump_entries(entries: dict[str, Entry]) -> bytes:
    """输出 JSON：路径 → [权限, uid, gid]，链接多一项目标。"""
    document = {
        path: [entry.mode, entry.uid, entry.gid, *([] if entry.target is None else [entry.target])]
        for path, entry in entries.items()
    }
    # 全部转义成 ASCII：不是 UTF-8 的文件名也要能写进去、原样读回来
    return json.dumps(document).encode("ascii")


def load_entries(path: Path) -> dict[str, Entry]:
    """读回 ``dump_entries`` 的内容。

    Raises:
        ValueError: 格式不对。
    """
    document = json.loads(read_limited(path, MAX_BACKUP_INDEX_BYTES))
    if not isinstance(document, dict) or "." not in document:
        raise ValueError("权限记录的格式不对")
    return {name: _parse_entry(value) for name, value in document.items()}


def _parse_entry(value: Any) -> Entry:
    if not isinstance(value, list) or len(value) not in (_ENTRY_LENGTH, _ENTRY_LENGTH + 1):
        raise ValueError("权限记录的格式不对")
    target = value[_ENTRY_LENGTH] if len(value) > _ENTRY_LENGTH else None
    if target is not None and not isinstance(target, str):
        raise ValueError("权限记录的格式不对")
    return Entry(
        require_int(value[0], _PERMISSION_BITS), require_int(value[1], _MAX_ID), require_int(value[2], _MAX_ID), target
    )


def _nearest(entries: dict[str, Entry], relative: str) -> Entry:
    path = Path(relative)
    return next(entries[parent.as_posix()] for parent in path.parents if parent.as_posix() in entries)


def _seized_mode(relative: Path, mode: int) -> int:
    if relative.as_posix() in ENV_FILES:
        return PRIVATE_FILE_MODE
    if relative.parts[0] == CONFIG_DIR_NAME:
        # 容器以 uid 1000 读它；原来靠属主才读得到的，换成 root 之后要放开读
        return mode & _SAFE_FILE_BITS | _READABLE_BITS
    return mode & _SAFE_FILE_BITS


def _copy_file(source: Path, target: Path) -> None:
    descriptor = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with open(descriptor, "rb") as reader:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError(f"{source} 不是普通文件")
        created = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, PRIVATE_FILE_MODE)
        with open(created, "wb") as writer:
            os.fchmod(created, PRIVATE_FILE_MODE)
            shutil.copyfileobj(reader, writer, _CHUNK_BYTES)
