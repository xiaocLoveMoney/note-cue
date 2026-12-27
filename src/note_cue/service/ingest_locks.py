"""落库用的进程内锁：同一账号的几个 QQ 各有自己的接入服务，写同一个群时要互相排队。

整个应用是单进程（见部署文档），所以用 asyncio 锁即可。锁只能包住数据库事务，不得跨网络请求持有。
"""

import asyncio
from weakref import WeakValueDictionary

ACCOUNT_SCOPE = None
"""键里群号的位置为它时，表示账号级的锁。"""


class IngestLocks:
    """按（用户, 群）与按用户取锁；同一个键在有人使用期间总是同一把，没人用了自动回收。

    一个事务只持有其中一把，不嵌套，因此不会互相等待。
    """

    def __init__(self) -> None:
        self._locks: WeakValueDictionary[tuple[int, int | None], asyncio.Lock] = WeakValueDictionary()

    def for_group(self, user_id: int, group_id: int) -> asyncio.Lock:
        """落库某个群的消息或公告时用：补充说明、引导消息、更正的判断依赖先后顺序。"""
        return self._get((user_id, group_id))

    def for_account(self, user_id: int) -> asyncio.Lock:
        """同步群列表时用：一个事务要改多个群，两个 QQ 同时改相同的群可能在数据库里互锁。"""
        return self._get((user_id, ACCOUNT_SCOPE))

    def _get(self, key: tuple[int, int | None]) -> asyncio.Lock:
        # setdefault 期间 fresh 仍被引用，不会在返回之前被回收
        fresh = asyncio.Lock()
        return self._locks.setdefault(key, fresh)
