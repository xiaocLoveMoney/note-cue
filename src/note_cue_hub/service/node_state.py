"""一台服务器现在的状态：用户端、管理端与灰度共用同一套判断。纯函数，不读库。"""

from enum import StrEnum

from note_cue.consts.time_consts import MILLIS_PER_MINUTE
from note_cue_hub.consts.node_consts import NODE_STALE_MINUTES
from note_cue_hub.model.orm import Node

STALE_MILLIS = NODE_STALE_MINUTES * MILLIS_PER_MINUTE


class NodeStatus(StrEnum):
    """一台服务器的状态；文案与徽章样式在 ``nodes/_nodes.html``。"""

    REVOKED = "revoked"
    NOT_READY = "not_ready"
    """还没装好。"""
    STALE = "stale"
    """很久没有消息。"""
    UNHEALTHY = "unhealthy"
    HEALTHY = "healthy"


def is_stale(last_seen_at: int | None, now: int) -> bool:
    """是不是很久没有消息；一次都没有上报过的也算。

    Args:
        last_seen_at: 最近一次上报的时间，毫秒时间戳。
        now: 当前时间，毫秒时间戳。
    """
    return last_seen_at is None or now - last_seen_at > STALE_MILLIS


def node_status(node: Node, now: int) -> NodeStatus:
    """一台服务器在各个列表与详情页上的状态。

    Args:
        node: 节点。
        now: 当前时间，毫秒时间戳。
    """
    if node.revoked_at is not None:
        return NodeStatus.REVOKED
    if not node.version or node.last_seen_at is None:
        return NodeStatus.NOT_READY
    if is_stale(node.last_seen_at, now):
        return NodeStatus.STALE
    return NodeStatus.HEALTHY if node.is_healthy else NodeStatus.UNHEALTHY
