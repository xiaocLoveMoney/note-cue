"""群分级相关常量。"""

from enum import StrEnum


class GroupTier(StrEnum):
    """群分级：决定一个群的消息进入流水线的范围。"""

    FULL = "full"
    """全量分析：所有非闲聊消息都交给模型判断。"""
    NOTICE_ONLY = "notice_only"
    """只看 @全体成员、@我 与群公告。"""
    IGNORE = "ignore"
    """完全忽略，不落库。"""


DEFAULT_GROUP_TIER = GroupTier.NOTICE_ONLY
"""未在 groups.yaml 中配置的群默认只看通知，避免把大量闲聊送给模型。"""


class GroupSortField(StrEnum):
    """群分级页的排序方式（白名单）。"""

    ACTIVITY = "activity"
    """近 7 天消息数多的在前，同数按群号。"""
    NAME = "name"
    """按显示名（备注优先，其次群名），同名按群号。"""


class GroupNotice(StrEnum):
    """群分级页操作后的提示（经查询参数传递，取值走白名单）。"""

    UPDATED = "updated"
    """批量设置成功，配合 ``done``、``done_tier`` 两个参数显示结果。"""
    EMPTY_SELECTION = "empty_selection"
    EMPTY_FILTER = "empty_filter"
    NO_TIER = "no_tier"
    TOO_MANY = "too_many"
    LIMIT_REACHED = "limit_reached"
    """改动会让关注的群数超过配额，没有保存；提示由 ``_group_quota.html`` 显示。"""


DEFAULT_GROUP_SORT = GroupSortField.ACTIVITY
MAX_GROUP_SEARCH_LENGTH = 32
"""群分级页搜索词长度上限；群名与备注都不长，超出没有意义。"""
MAX_BULK_GROUPS = 500
"""单次批量设置最多涉及的群数：既是勾选数量上限，也是按筛选批量时筛选结果的上限。"""
MAX_BULK_FORM_IDS = 1000
"""勾选群号表单字段的粗上限，与配置文件群数上限一致；超出直接按非法请求拒绝，不进入业务判断。"""
BULK_PREVIEW_NAME_COUNT = 10
"""按筛选批量的确认页列出前多少个群名。"""
MAX_TIER_FIELD_LENGTH = 16
"""分级表单字段进入白名单校验前的粗上限。"""
GROUP_SEARCH_PARAM = "q"
GROUP_TIER_PARAM = "tier"
GROUP_SORT_PARAM = "sort"
