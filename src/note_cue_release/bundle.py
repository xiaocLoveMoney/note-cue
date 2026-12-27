"""解开发布包 ``bundle.tar.gz``。

逐个成员检查，只接受普通文件与目录；不依赖 ``tarfile`` 的 ``filter`` 参数（Python 3.10 的早期小版本没有）。
"""

import gzip
import os
import re
import shutil
import tarfile
import zlib
from pathlib import Path, PurePosixPath
from typing import IO

from note_cue_release.consts import MAX_BUNDLE_MEMBERS, MAX_UNPACKED_BYTES
from note_cue_release.errors import BundleError

_DIRECTORY_MODE = 0o755
_FILE_MODE = 0o644
_EXECUTABLE_FILE_MODE = 0o755
_EXECUTABLE_BITS = 0o111
_CHUNK_BYTES = 64 * 1024
_MAX_NAME_LENGTH = 255
_MAX_QUOTED_LENGTH = 60
_PARENT_PART = ".."
_FORBIDDEN_NAME_PATTERN = re.compile(r"[\x00-\x1f\x7f\\]")
_REGULAR_TYPES = (tarfile.REGTYPE, tarfile.AREGTYPE)
# tar 自身的开销：每个成员的头、扩展头与补齐，加上结尾的空块
_TAR_OVERHEAD_BYTES = (MAX_BUNDLE_MEMBERS + 1) * 8 * tarfile.BLOCKSIZE + tarfile.RECORDSIZE


class _LimitedReader:
    """限制解压出来的总字节数：扩展头由 ``tarfile`` 整段读进内存，只查成员大小挡不住压缩炸弹。"""

    def __init__(self, stream: IO[bytes], limit: int) -> None:
        self._stream = stream
        self._remaining = limit

    def read(self, size: int) -> bytes:
        """读取至多 ``size`` 字节，累计超过上限时抛 ``BundleError``。"""
        data = self._stream.read(min(size, self._remaining + 1))
        self._remaining -= len(data)
        if self._remaining < 0:
            raise BundleError(f"发布包解压后超过 {MAX_UNPACKED_BYTES} 字节")
        return data


def extract_bundle(path: Path, target: Path) -> None:
    """把发布包解到一个新目录。失败时删掉已经解出来的内容。

    Args:
        path: 发布包，应当已按清单核对过校验值。
        target: 目标目录，必须还不存在，上级目录必须已存在。

    Raises:
        BundleError: 包损坏、超过大小或数量上限，或含有绝对路径、``..``、链接、设备文件等不允许的成员。
        OSError: 目标目录已存在，或磁盘写不进去。
    """
    target.mkdir(mode=_DIRECTORY_MODE)
    try:
        target.chmod(_DIRECTORY_MODE)
        _extract_members(path, target)
    except (tarfile.TarError, EOFError, zlib.error, gzip.BadGzipFile, ValueError) as error:
        shutil.rmtree(target)
        raise BundleError(f"发布包损坏：{type(error).__name__}") from error
    except BaseException:
        shutil.rmtree(target)
        raise


def _extract_members(path: Path, target: Path) -> None:
    directories: set[PurePosixPath] = {PurePosixPath(".")}
    files: set[PurePosixPath] = set()
    count = 0
    total = 0
    with gzip.open(path, "rb") as stream:
        reader = _LimitedReader(stream, MAX_UNPACKED_BYTES + _TAR_OVERHEAD_BYTES)
        with tarfile.open(fileobj=reader, mode="r|") as archive:  # type: ignore[call-overload]
            for member in archive:
                count += 1
                total += member.size
                if count > MAX_BUNDLE_MEMBERS:
                    raise BundleError(f"发布包里的文件超过 {MAX_BUNDLE_MEMBERS} 个")
                if total > MAX_UNPACKED_BYTES:
                    raise BundleError(f"发布包解压后超过 {MAX_UNPACKED_BYTES} 字节")
                name = _checked_name(member)
                if name in files or files.intersection(name.parents):
                    raise BundleError(f"发布包里有重复的成员：{_quote(member.name)}")
                _make_directories(target, name if member.isdir() else name.parent, directories)
                if member.isdir():
                    continue
                if name in directories:
                    raise BundleError(f"发布包里有重复的成员：{_quote(member.name)}")
                files.add(name)
                _write_file(archive, member, target / name)
        # tar 读到结尾标记就停；读完剩下的内容，gzip 才会核对校验值
        while reader.read(_CHUNK_BYTES):
            pass
    if not files:
        raise BundleError("发布包是空的")


def _checked_name(member: tarfile.TarInfo) -> PurePosixPath:
    is_plain_file = member.type in _REGULAR_TYPES and member.sparse is None
    if not is_plain_file and member.type != tarfile.DIRTYPE:
        raise BundleError(f"发布包里只能有普通文件与目录：{_quote(member.name)}")
    name = PurePosixPath(member.name)
    is_unsafe = (
        not member.name
        or len(member.name) > _MAX_NAME_LENGTH
        or name.is_absolute()
        or _PARENT_PART in name.parts
        or _FORBIDDEN_NAME_PATTERN.search(member.name) is not None
        or (is_plain_file and not name.parts)
    )
    if is_unsafe:
        raise BundleError(f"发布包里有不安全的路径：{_quote(member.name)}")
    return name


def _make_directories(target: Path, name: PurePosixPath, known: set[PurePosixPath]) -> None:
    for directory in (*reversed(name.parents), name):
        if directory in known:
            continue
        path = target / directory
        path.mkdir(mode=_DIRECTORY_MODE)
        path.chmod(_DIRECTORY_MODE)
        known.add(directory)


def _write_file(archive: tarfile.TarFile, member: tarfile.TarInfo, path: Path) -> None:
    source = archive.extractfile(member)
    if source is None:
        raise BundleError(f"发布包里的文件读不出来：{_quote(member.name)}")
    mode = _EXECUTABLE_FILE_MODE if member.mode & _EXECUTABLE_BITS else _FILE_MODE
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    with source, open(descriptor, "wb") as output:
        os.fchmod(descriptor, mode)
        shutil.copyfileobj(source, output, _CHUNK_BYTES)
        if output.tell() != member.size:
            raise BundleError(f"发布包里的文件不完整：{_quote(member.name)}")
        # 断电后目录改名可能已生效而内容没落盘，所以逐个刷盘
        output.flush()
        os.fsync(descriptor)


def _quote(name: str) -> str:
    return ascii(name[:_MAX_QUOTED_LENGTH])
