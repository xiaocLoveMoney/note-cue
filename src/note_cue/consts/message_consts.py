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
    LEAD_IN = "lead_in"
    """本身会被丢弃，但同一发送者紧接着发了 @我 / @全体：先说内容、再 @ 人，作为通知正文并入同一候选。"""
    CORRECTION = "correction"
    """本身会被丢弃，但看起来在补充或修改一个已有的事务（回复了它的来源消息，或由发通知的人事后更正）。"""
    DROPPED_TIER = "dropped_tier"
    """群分级不需要这条消息。"""
    DROPPED_NOISE = "dropped_noise"
    """过短、纯表情、纯图片等闲聊。"""


PENDING_RESULTS = (
    PrefilterResult.DIRECT,
    PrefilterResult.CANDIDATE,
    PrefilterResult.FOLLOW_UP,
    PrefilterResult.LEAD_IN,
    PrefilterResult.CORRECTION,
)
"""需要交给流水线判断的预筛结果。"""
AT_ALL_QQ = "all"
AT_ALL_TEXT = "@全体成员"
"""@全体 被转发或复制后留下的字面文本：转到别的群后不再是 @ 消息段，也不会提醒任何人。"""
ADMIN_ROLES = frozenset({"owner", "admin"})
"""OneBot ``sender.role`` 中的群主与管理员。"""
MAX_FORWARD_NODES = 20
"""合并转发最多展开的消息条数。"""
FORWARD_NODE_SEPARATOR = ": "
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
MAX_LEAD_IN_MESSAGES = 5
"""@ 之前最多往回并入同一发送者的几条消息。"""
MAX_DISCUSSION_MESSAGES = 20
"""随候选一起交给模型的群内讨论最多条数；超出时保留最后的（结论通常在后面）。"""
MAX_DISCUSSION_TEXT_LENGTH = 2000
"""群内讨论渲染后的最大字数，超出时从最早的其他成员发言开始舍弃。"""
MAX_DISCUSSION_LINE_LENGTH = 300
"""单条讨论发言的最大字数；防止一条超长消息把其余讨论全部挤掉。"""
MAX_SENDER_NAME_LENGTH = 32
"""发言人昵称 / 群名片的最大显示长度。"""
DUPLICATE_DISCUSSION_NOTE = "（另有 {count} 人发了相同内容）"
MAX_CONVERSATION_MILLIS = 15 * 60 * 1000
"""一段对话从首条消息起最多等这么久；群里一直有人说话时到点也会处理，避免永远等不到安静。"""
ACKNOWLEDGEMENT_TEXTS = frozenset(
    {
        "收到",
        "收到收到",
        "收到谢谢",
        "收到谢谢老师",
        "好",
        "好的",
        "好滴",
        "好嘞",
        "好的好的",
        "嗯",
        "嗯嗯",
        "ok",
        "okk",
        "okay",
        "1",
        "11",
        "111",
        "1111",
        "了解",
        "明白",
        "知道了",
        "已阅",
        "谢谢",
        "谢谢老师",
        "辛苦了",
        "辛苦啦",
        "收",
        "行",
        "可以",
    }
)
"""群内讨论里其他成员的这类回复（归一化后）不交给模型，也不让讨论窗口重新计时。"""
MIN_DISCUSSION_KEY_LENGTH = 2
"""归一化后短于该长度的讨论发言（单字、纯表情、纯图片）视为噪声。"""
SPEAKER_INITIATOR = "发起人"
SPEAKER_MEMBER_PREFIX = "成员"
SPEAKER_LETTERS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
