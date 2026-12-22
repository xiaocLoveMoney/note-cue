"""槽位数据目录的回收清理：删掉上一个占用者留下的文件，保留槽位自己的（``llbot-instances.md`` §11.2）。

槽位里的 LLBot 与 note-cue 同为 uid 1000，可以在自己的数据目录里放任意符号链接、硬链接，也可以在清理途中替换目录，
所以这里从数据目录的文件描述符往下逐级打开（不跟随符号链接），不按路径字符串操作：目录被换掉时，
已打开的描述符仍指向原目录，删不到数据目录以外。

文件名里有 QQ 号（如会话文件、消息库），异常信息只写清理项与系统错误，不带具体文件名。
"""

import errno
import os
import shutil
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path

WEBUI_PASSWORD_FILE_NAME = "webui_token.txt"  # noqa: S105 文件名，不是口令
WIPE_DIR_NAMES = ("plugin-data", "temp", "instances")
"""整个清空的目录：实例目录（OneBot token、插件配置与数据）、插件的全局数据（Auth Token、QQ 会话、设备信息、消息库）
与收发的临时文件。实例目录正常由 LLBot 的删除接口清掉；接口答「没有实例」而目录仍在时靠这里兜底。"""
USER_DATA_DIR_NAMES = ("plugin-data", "temp")
"""有文件就说明有人用过的目录；``instances`` 不在内，全新实例也有自己的配置与数据库。"""
LOGS_DIR_NAME = "logs"
INSTANCE_LOG_PATTERN = "llbot-*.log"
ACCESS_LOG_NAME = "webui_access.log"
PARENT_DIR_PART = ".."
OPEN_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
OPEN_LOG_FLAGS = os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK
NOT_REAL_DIR_ERRNOS = frozenset({errno.ELOOP, errno.ENOTDIR})
"""以 ``O_DIRECTORY | O_NOFOLLOW`` 打开符号链接或普通文件时的错误码（各系统不同）。"""
SINGLE_LINK = 1
REPLACED_REASON = "entry was replaced while wiping"


class SlotFilesError(Exception):
    """槽位数据目录不合法，或清理没有完成。信息里不含具体文件名。"""


@dataclass(frozen=True, slots=True)
class WipeReport:
    """清理结果。"""

    removed: int
    """删除的条目数；一个子目录连同里面的内容算一个。"""
    truncated: int
    """清空（保留文件本身）的日志数。"""


def webui_password_file(data_dir: Path) -> Path:
    """槽位的 WebUI 口令文件路径（LLBot 数据目录根下，明文，回收时保留）。"""
    return data_dir / WEBUI_PASSWORD_FILE_NAME


def wipe_user_data(data_dir: Path, *, data_root: Path) -> WipeReport:
    """删除槽位数据目录里属于占用者的文件，并清空访问日志。

    删除的是 ``instances/*``、``plugin-data/*``、``temp/*`` 与 ``logs/llbot-*.log``。

    其余一律不动，包括 ``webui_token.txt``、``manager.json``、``state/``、``plugins/``。
    必须在用 LLBot 接口删除实例之后调用：实例进程还在时会把内存里的设备信息写回来。可以重复执行。
    本函数阻塞，异步代码里用 ``asyncio.to_thread`` 调用。

    Args:
        data_dir: 槽位数据目录，必须是 ``data_root`` 的直接子目录，且不是符号链接。
        data_root: 全部槽位数据目录的根（配置 ``SLOT_DATA_ROOT``）。

    Returns:
        删除与清空的数量。

    Raises:
        SlotFilesError: 目录越界、不存在或是符号链接；平台不支持安全删除；任何一项删除失败（此时可能已删掉一部分）。
    """
    if not shutil.rmtree.avoids_symlink_attacks:
        raise SlotFilesError("refuse to wipe: this platform has no symlink-safe rmtree")
    _check_inside_root(data_dir, data_root)
    removed = truncated = 0
    with _open_slot_dir(data_dir, data_root) as slot_fd:
        for name in WIPE_DIR_NAMES:
            with _wrap_os_error(name):
                removed += _wipe_children(slot_fd, name, _match_all)
        with _wrap_os_error(LOGS_DIR_NAME):
            removed += _wipe_children(slot_fd, LOGS_DIR_NAME, _is_instance_log)
            log_removed, truncated = _reset_access_log(slot_fd)
    return WipeReport(removed=removed + log_removed, truncated=truncated)


def has_user_data(data_dir: Path, *, data_root: Path) -> bool:
    """槽位里是否留有用户数据：``plugin-data`` 或 ``temp`` 下有任何文件（会话、设备信息、消息库、收发的图片）。

    全新的槽位在有人提交 Auth Token 之前，这两个目录里没有文件。``logs`` 不算：全新实例自己也写日志。
    本函数阻塞，异步代码里用 ``asyncio.to_thread`` 调用。

    Args:
        data_dir: 槽位数据目录；还不存在时返回 False。
        data_root: 全部槽位数据目录的根。

    Raises:
        SlotFilesError: 目录越界、是符号链接或读不了，无法判断。
    """
    if not data_dir.is_symlink() and not data_dir.exists():
        return False
    _check_inside_root(data_dir, data_root)
    with _open_slot_dir(data_dir, data_root) as slot_fd:
        return any(_holds_files(slot_fd, name) for name in USER_DATA_DIR_NAMES)


def _holds_files(slot_fd: int, dir_name: str) -> bool:
    with _wrap_os_error(dir_name):
        dir_fd = _open_child_dir(slot_fd, dir_name)
        if dir_fd is None:
            return False
        try:
            walked = os.fwalk(".", dir_fd=dir_fd, onerror=_raise_walk_error)
            # fwalk 把指向目录的符号链接列在子目录里，它不是空目录，同样算残留
            return any(files or any(_is_symlink(fd, name) for name in dirs) for _, dirs, files, fd in walked)
        finally:
            os.close(dir_fd)


def _is_symlink(dir_fd: int, name: str) -> bool:
    return stat.S_ISLNK(os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode)


def _raise_walk_error(error: OSError) -> None:
    raise error


def _check_inside_root(data_dir: Path, data_root: Path) -> None:
    """确认 ``data_dir`` 是 ``data_root`` 的直接子目录，解析符号链接后仍然是。"""
    if PARENT_DIR_PART in data_dir.parts or not data_dir.name:
        raise SlotFilesError(f"slot data dir is not a plain path under the data root: {data_dir}")
    try:
        is_direct_child = data_dir.resolve(strict=True) == data_root.resolve(strict=True) / data_dir.name
    except (OSError, RuntimeError) as e:
        raise SlotFilesError(f"cannot resolve slot data dir: {data_dir}") from e
    if not is_direct_child:
        raise SlotFilesError(f"slot data dir is outside the data root or is a symlink: {data_dir}")


@contextmanager
def _open_slot_dir(data_dir: Path, data_root: Path) -> Iterator[int]:
    """打开槽位数据目录的描述符。根目录由部署者掌握，允许是符号链接；槽位目录本身不允许。"""
    try:
        root_fd = os.open(data_root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            slot_fd = os.open(data_dir.name, OPEN_DIR_FLAGS, dir_fd=root_fd)
        finally:
            os.close(root_fd)
    except OSError as e:
        raise SlotFilesError(f"cannot open slot data dir: {data_dir}") from e
    try:
        yield slot_fd
    finally:
        os.close(slot_fd)


@contextmanager
def _wrap_os_error(area: str) -> Iterator[None]:
    """把系统错误转成 ``SlotFilesError``，只带清理项与错误原因。"""
    try:
        yield
    except OSError as e:
        # 用 from None：原异常的文本里有含 QQ 号的文件名，会随堆栈进日志
        raise SlotFilesError(f"wipe failed, area={area}, reason={e.strerror or REPLACED_REASON}") from None


def _match_all(_name: str) -> bool:
    return True


def _is_instance_log(name: str) -> bool:
    return fnmatchcase(name, INSTANCE_LOG_PATTERN)


def _open_child_dir(parent_fd: int, name: str) -> int | None:
    """打开子目录；不存在或不是真实目录（符号链接、普通文件）时返回 None。"""
    try:
        return os.open(name, OPEN_DIR_FLAGS, dir_fd=parent_fd)
    except FileNotFoundError:
        return None
    except OSError as e:
        if e.errno in NOT_REAL_DIR_ERRNOS:
            return None
        raise


def _wipe_children(slot_fd: int, dir_name: str, is_target: Callable[[str], bool]) -> int:
    """删除子目录里名字符合条件的条目，保留子目录本身；它不是真实目录时只删这个条目（链接本身）。"""
    dir_fd = _open_child_dir(slot_fd, dir_name)
    if dir_fd is None:
        return _unlink(slot_fd, dir_name)
    try:
        with os.scandir(dir_fd) as entries:
            targets = [entry for entry in entries if is_target(entry.name)]
        return sum(_remove_entry(dir_fd, entry) for entry in targets)
    finally:
        os.close(dir_fd)


def _remove_entry(dir_fd: int, entry: os.DirEntry[str]) -> int:
    """删除一个条目：目录递归删除，其余（含符号链接、硬链接）只删目录项，不影响链接指向的内容。"""
    if not entry.is_dir(follow_symlinks=False):
        return _unlink(dir_fd, entry.name)
    shutil.rmtree(entry.name, dir_fd=dir_fd, onexc=_raise_unless_missing)
    return 1


def _raise_unless_missing(_func: Callable[..., object], _path: str, error: BaseException) -> None:
    """``rmtree`` 的错误回调：条目已经不在就当作删掉了，其余原样抛出。"""
    if not isinstance(error, FileNotFoundError):
        raise error


def _unlink(dir_fd: int, name: str) -> int:
    """删除一个非目录条目，返回删掉的个数；已经不在时为 0。"""
    try:
        os.unlink(name, dir_fd=dir_fd)
    except FileNotFoundError:
        return 0
    return 1


def _reset_access_log(slot_fd: int) -> tuple[int, int]:
    """清空访问日志，返回 (删除数, 清空数)。

    只对没有其他硬链接的普通文件做清空；符号链接和硬链接的内容可能在数据目录之外，只删目录项。
    """
    logs_fd = _open_child_dir(slot_fd, LOGS_DIR_NAME)
    if logs_fd is None:
        return 0, 0
    try:
        try:
            found = os.stat(ACCESS_LOG_NAME, dir_fd=logs_fd, follow_symlinks=False)
        except FileNotFoundError:
            return 0, 0
        if not _is_unshared_file(found):
            return _unlink(logs_fd, ACCESS_LOG_NAME), 0
        log_fd = os.open(ACCESS_LOG_NAME, OPEN_LOG_FLAGS, dir_fd=logs_fd)
        try:
            # 打开之后再核对一次：检查与打开之间可能被换成硬链接
            if not _is_unshared_file(os.fstat(log_fd)):
                raise OSError(REPLACED_REASON)
            os.ftruncate(log_fd, 0)
        finally:
            os.close(log_fd)
        return 0, 1
    finally:
        os.close(logs_fd)


def _is_unshared_file(info: os.stat_result) -> bool:
    return stat.S_ISREG(info.st_mode) and info.st_nlink == SINGLE_LINK
