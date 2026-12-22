"""读别的程序写的小文件：对方可能被攻破，不跟随链接、不等待管道、限长。会阻塞，异步代码里经线程调用。"""

import os
import stat
from pathlib import Path

OPEN_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


def read_regular_file(path: Path, max_bytes: int) -> bytes:
    """读一个普通文件的全部内容。

    Args:
        path: 文件路径；最后一级是符号链接时拒绝。
        max_bytes: 允许的最大字节数。

    Raises:
        OSError: 打不开或读不了；不存在时是 ``FileNotFoundError``。
        ValueError: 不是普通文件，或超过 ``max_bytes``；信息里不含路径与内容。
    """
    with os.fdopen(os.open(path, OPEN_FLAGS), "rb") as file:
        if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
            raise ValueError("not a regular file")
        content = file.read(max_bytes + 1)
    if len(content) > max_bytes:
        raise ValueError("file too large")
    return content
