"""消息解析、预筛与聚合相关常量。"""

from enum import StrEnum


class SegmentType(StrEnum):
    """OneBot 11 消息段类型（array 格式）。"""

    TEXT = "text"
    AT = "at"
    FACE = "face"
    IMAGE = "image"
    REPLY = "reply"
    FORWARD = "forward"
    JSON = "json"
    FILE = "file"


class PrefilterResult(StrEnum):
    """规则预筛结果。"""

    DIRECT = "direct"
    """@我 / @全体 / 群公告 / 命中关键词：必定生成事务。"""
    CANDIDATE = "candidate"
    """交给模型判断是否相关。"""
    FOLLOW_UP = "follow_up"
    """本身会被丢弃，但同一发送者在聚合窗口内紧接着上一条待处理消息发出：作为补充说明并入同一候选。"""
    DROPPED_TIER = "dropped_tier"
    """群分级不需要这条消息。"""
    DROPPED_NOISE = "dropped_noise"
    """过短、纯表情、纯图片等闲聊。"""


AT_ALL_QQ = "all"
GROUP_MESSAGE_TYPE = "group"
ANNOUNCEMENT_MESSAGE_ID_PREFIX = "notice:"
"""群公告与普通消息共用 raw_message 表，用前缀区分 message_id。"""

SEGMENT_PLACEHOLDERS: dict[str, str] = {
    SegmentType.IMAGE: "[图片]",
    SegmentType.FORWARD: "[合并转发]",
    SegmentType.JSON: "[卡片消息]",
    SegmentType.FILE: "[文件]",
}
"""非文本消息段在纯文本中的占位符；未列出的类型（表情、@ 等）不产生文本。"""

MIN_MEANINGFUL_TEXT_LENGTH = 6
"""去掉占位符和空白后短于该长度的消息视为闲聊。"""
MAX_STORED_TEXT_LENGTH = 4000
"""单条消息纯文本落库上限，防止超长消息撑大数据库与 prompt。"""
MAX_CANDIDATE_TEXT_LENGTH = 2000
"""聚合后发给模型的文本上限。"""
