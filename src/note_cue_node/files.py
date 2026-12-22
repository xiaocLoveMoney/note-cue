"""本机文件的读写：原子替换、限长读取、从严解析 JSON，以及操作锁。"""

import fcntl
import json
import os
import re
import secrets
import stat
import time
from collections.abc import Callable, Collection, Iterator
from contextlib import contextmanager
from enum import Enum
from pathlib import Path
from typing import Any, TypeVar

from note_cue_node.consts import LOCK_POLL_SECONDS, PRIVATE_FILE_MODE
from note_cue_node.errors import BusyError

_TEMPORARY_NAME_BYTES = 8
_MIN_LOCK_DESCRIPTOR = 100

EnumType = TypeVar("EnumType", bound=Enum)


def write_atomic(path: Path, content: bytes, mode: int) -> None:
    """写到同目录的临时文件并刷盘，再改名覆盖；任何时刻中断，看到的都是完整的旧内容或新内容。

    Args:
        path: 目标文件，上级目录必须已存在。
        content: 完整内容。
        mode: 文件权限，不受 umask 影响。

    Raises:
        OSError: 写不进去，原文件不变。
    """
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(_TEMPORARY_NAME_BYTES)}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    try:
        with open(descriptor, "wb") as output:
            os.fchmod(descriptor, mode)
            output.write(content)
            output.flush()
            os.fsync(descriptor)
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    sync_directory(path.parent)


def sync_directory(path: Path) -> None:
    """把目录项刷盘，断电后改名仍然有效。"""
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def read_limited(path: Path, max_bytes: int) -> bytes:
    """读取普通文件，不跟随符号链接。

    Raises:
        ValueError: 不是普通文件，或超过上限。
        OSError: 不存在或读不了。
    """
    # O_NONBLOCK：路径是命名管道时不会停在打开这一步
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with open(descriptor, "rb") as source:
        return read_descriptor(source.fileno(), max_bytes)


def read_descriptor(descriptor: int, max_bytes: int) -> bytes:
    """从已打开的描述符读取普通文件的全部内容。

    Raises:
        ValueError: 不是普通文件，或超过上限。
        OSError: 读不了。
    """
    if not stat.S_ISREG(os.fstat(descriptor).st_mode):
        raise ValueError("不是普通文件")
    content = bytearray()
    while chunk := os.read(descriptor, max_bytes + 1 - len(content)):
        content += chunk
        if len(content) > max_bytes:
            raise ValueError(f"超过 {max_bytes} 字节")
    return bytes(content)


def parse_object(raw: bytes, keys: Collection[str]) -> dict[str, Any]:
    """解析 JSON 对象，键必须与 ``keys`` 完全一致，不能重复。

    Raises:
        ValueError: 不符合要求；信息里不带内容。
    """
    try:
        document = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
    except RecursionError as error:
        raise ValueError("嵌套过深") from error
    return require_object(document, keys)


def require_object(value: Any, keys: Collection[str]) -> dict[str, Any]:
    """核对是 JSON 对象，且键与 ``keys`` 完全一致；不符时抛 ``ValueError``。"""
    if not isinstance(value, dict) or value.keys() != set(keys):
        raise ValueError("字段不符合约定")
    return value


def require_int(value: Any, maximum: int) -> int:
    """核对是 0 到 ``maximum`` 的整数，布尔值不算；不符时抛 ``ValueError``。"""
    if type(value) is not int or not 0 <= value <= maximum:
        raise ValueError("数字不在允许的范围内")
    return value


def require_bool(value: Any) -> bool:
    """核对是布尔值；不符时抛 ``ValueError``。"""
    if not isinstance(value, bool):
        raise ValueError("取值必须是 true 或 false")
    return value


def require_text(value: Any, pattern: re.Pattern[str]) -> str:
    """核对是整段匹配 ``pattern`` 的文字；不符时抛 ``ValueError``。"""
    if not isinstance(value, str) or pattern.fullmatch(value) is None:
        raise ValueError("文字格式不对")
    return value


def require_enum(value: Any, enum_type: type[EnumType]) -> EnumType:
    """核对是枚举里的取值；不符时抛 ``ValueError``。"""
    if not isinstance(value, str):
        raise ValueError("取值必须是文字")
    return enum_type(value)


def dump_json(document: Any) -> bytes:
    """输出 UTF-8 JSON，末尾换行。"""
    return f"{json.dumps(document, ensure_ascii=False)}\n".encode()


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("有重复的字段")
    return result


@contextmanager
def operation_lock(path: Path, wait_seconds: float, sleep: Callable[[float], None] = time.sleep) -> Iterator[int]:
    """独占操作锁，返回锁文件的描述符。

    描述符要传给部署脚本继承：更新程序被单独杀掉而部署脚本还在运行时，锁仍被它占着，下一次运行不会同时动手。

    Args:
        path: 锁文件，不存在时创建。
        wait_seconds: 拿不到时最多等多久。
        sleep: 等待用的函数。

    Raises:
        BusyError: 到时间仍拿不到。
    """
    opened = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, PRIVATE_FILE_MODE)
    try:
        # 换成大号描述符：部署脚本自己会用个位数的描述符，号码撞上会把继承来的锁关掉
        descriptor = fcntl.fcntl(opened, fcntl.F_DUPFD_CLOEXEC, _MIN_LOCK_DESCRIPTOR)
    finally:
        os.close(opened)
    try:
        deadline = time.monotonic() + wait_seconds
        while not _try_lock(descriptor):
            if time.monotonic() >= deadline:
                raise BusyError("另一个操作正在进行，请稍后再试")
            sleep(LOCK_POLL_SECONDS)
        yield descriptor
    finally:
        os.close(descriptor)


def _try_lock(descriptor: int) -> bool:
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True
