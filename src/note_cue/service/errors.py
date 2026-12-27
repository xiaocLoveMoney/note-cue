"""Service 层业务异常。"""


class ServiceError(Exception):
    """业务处理失败的基类。"""


class ItemNotFoundError(ServiceError):
    """事务不存在。"""


class InvalidInputError(ServiceError):
    """用户输入不合法。"""


class BulkLimitError(ServiceError):
    """批量操作逐条勾选的事务超过单次上限。"""


class BulkUndoUnavailableError(ServiceError):
    """批次已撤销过或已过撤销时限。"""


class BulkBatchNotFoundError(ServiceError):
    """批次不存在（含已清理），或不属于当前用户（两者不区分）。"""


class GroupNotFoundError(InvalidInputError):
    """批量设置里有群不存在，或不属于当前用户（两者不区分）。"""


class TooManyGroupsError(InvalidInputError):
    """一次批量设置涉及的群数超过上限。"""
