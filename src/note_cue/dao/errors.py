"""DAO 层异常：把 SQLAlchemy 异常统一包装为 DAOError，DAO 层本身不打日志。"""

import functools
from collections.abc import Awaitable, Callable

from sqlalchemy.exc import SQLAlchemyError


class DAOError(Exception):
    """数据访问失败。"""


def wrap_dao_errors[**P, R](func: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]:
    """装饰异步 DAO 函数，把 ``SQLAlchemyError`` 转为带函数名上下文的 ``DAOError``。"""

    @functools.wraps(func)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return await func(*args, **kwargs)
        except SQLAlchemyError as e:
            raise DAOError(f"{func.__name__} failed") from e

    return wrapper
