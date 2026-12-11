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
