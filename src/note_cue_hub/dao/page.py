"""分页结果。"""

import math
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Page[T]:
    """一页数据。``page`` ``page_count`` ``total`` 与共用模板 ``_macros.pager`` 要求的名字一致。"""

    rows: list[T]
    total: int
    page: int
    size: int

    @property
    def page_count(self) -> int:
        """总页数，至少 1。"""
        return max(1, math.ceil(self.total / self.size))
