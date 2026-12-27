"""同步与垃圾回收共用的互斥锁。"""

import fcntl
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from note_cue_mirror.errors import BusyError, MirrorError


@contextmanager
def operation_lock(path: Path) -> Iterator[None]:
    """独占锁，拿不到时立即放弃。

    Args:
        path: 锁文件。由 tmpfiles.d 建好，这里不创建：在错误的位置建出一个新文件，就起不到互斥的作用。

    Raises:
        BusyError: 另一次同步或垃圾回收正在进行。
        MirrorError: 锁文件不存在或打不开。
    """
    try:
        # flock 不要求可写，只读打开就不必在服务的沙箱里放开 /run
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as error:
        raise MirrorError(f"打不开锁文件 {path}（{error.strerror}），请重新运行 deploy/mirror/setup.sh") from error
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise BusyError("另一次同步或垃圾回收正在进行") from error
        yield
    finally:
        os.close(descriptor)
