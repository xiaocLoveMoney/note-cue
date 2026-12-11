"""OneBot 11 消息段解析：纯文本、@ 标记、回复引用。"""

from typing import Any

from note_cue.consts.message_consts import (
    AT_ALL_QQ,
    MAX_STORED_TEXT_LENGTH,
    SEGMENT_PLACEHOLDERS,
    SegmentType,
)
from note_cue.model.schemas import ParsedMessage


def segment_list(message: Any) -> list[dict[str, Any]]:
    """取出 array 格式的消息段列表；string 格式或缺失时返回空列表。"""
    if not isinstance(message, list):
        return []
    return [segment for segment in message if isinstance(segment, dict)]


def parse_segments(segments: list[dict[str, Any]], self_id: int | None) -> ParsedMessage:
    """解析消息段。

    Args:
        segments: array 格式消息段。
        self_id: 当前登录账号；为 None 时不识别 @我。

    Returns:
        解析结果；纯文本已截断到 ``MAX_STORED_TEXT_LENGTH``。
    """
    parts: list[str] = []
    reply_to: str | None = None
    is_at_me = False
    is_at_all = False
    for segment in segments:
        segment_type = segment.get("type", "")
        data = segment.get("data") or {}
        if segment_type == SegmentType.TEXT:
            parts.append(str(data.get("text", "")))
        elif segment_type == SegmentType.AT:
            target = str(data.get("qq", ""))
            is_at_all = is_at_all or target == AT_ALL_QQ
            is_at_me = is_at_me or (self_id is not None and target == str(self_id))
        elif segment_type == SegmentType.REPLY:
            reply_to = str(data.get("id", "")) or None
        elif segment_type in SEGMENT_PLACEHOLDERS:
            parts.append(SEGMENT_PLACEHOLDERS[segment_type])
    plain_text = "".join(parts).strip()[:MAX_STORED_TEXT_LENGTH]
    segment_types = tuple(str(segment.get("type", "")) for segment in segments)
    return ParsedMessage(plain_text, reply_to, is_at_me, is_at_all, segment_types)
