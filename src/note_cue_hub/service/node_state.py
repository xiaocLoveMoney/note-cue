"""一台服务器现在的状态：用户端、管理端与灰度共用同一套判断。纯函数，不读库。"""

from note_cue_hub.consts.node_consts import NODE_STALE_MILLIS, NodeStatus
from note_cue_hub.model.orm import Node


def is_stale(last_seen_at: int | None, now: int) -> bool:
    """是不是很久没有消息；一次都没有上报过的也算。

    Args:
        last_seen_at: 最近一次上报的时间，毫秒时间戳。
        now: 当前时间，毫秒时间戳。
    """
    return last_seen_at is None or now - last_seen_at > NODE_STALE_MILLIS


def node_status(node: Node, now: int) -> NodeStatus:
    """一台服务器在各个列表与详情页上的状态。

    ``node_dao`` 有同一套判断的 SQL 写法，改这里要一起改；两边用同一组样例核对（``test_nodes_list.py``）。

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
