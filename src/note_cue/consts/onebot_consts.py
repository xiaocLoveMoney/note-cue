"""OneBot 11 协议相关常量。

动作名在 LuckyLilliaBot 源码 src/onebot11/action/types.ts 中均已核对（2026-11-21，v8.3.2）。
"""

from enum import StrEnum


class ActionName(StrEnum):
    """本项目用到的 OneBot 动作名。"""

    GET_LOGIN_INFO = "get_login_info"
    GET_STATUS = "get_status"
    GET_GROUP_LIST = "get_group_list"
    GET_GROUP_MSG_HISTORY = "get_group_msg_history"
    GET_GROUP_NOTICE = "_get_group_notice"
    GET_FORWARD_MSG = "get_forward_msg"
    SEND_PRIVATE_MSG = "send_private_msg"


class PostType(StrEnum):
    """OneBot 事件的 post_type。"""

    MESSAGE = "message"
    NOTICE = "notice"
    REQUEST = "request"
    META_EVENT = "meta_event"


META_EVENT_HEARTBEAT = "heartbeat"
RESPONSE_STATUS_OK = "ok"
RETCODE_OK = 0

AUTH_HEADER = "Authorization"
AUTH_SCHEME = "Bearer"

ACTION_TIMEOUT_SECONDS = 15.0
EVENT_QUEUE_SIZE = 1000
"""已收到、尚未处理的事件上限；队列满时接收循环等待，断线后未处理的事件由重连后的补漏取回。"""
RECONNECT_INITIAL_DELAY_SECONDS = 1.0
RECONNECT_MAX_DELAY_SECONDS = 60.0
RECONNECT_BACKOFF_FACTOR = 2.0

HISTORY_FETCH_COUNT = 50
"""每次连上后每个群拉取的最近历史消息条数，用于补漏。"""
