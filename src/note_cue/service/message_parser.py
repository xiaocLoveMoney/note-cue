"""OneBot 11 消息段解析：纯文本、@ 标记、回复引用、合并转发。"""

import logging
from collections.abc import Collection, Mapping
from typing import Any

from note_cue.consts.message_consts import (
    AT_ALL_QQ,
    AT_ALL_TEXT,
    FORWARD_NODE_SEPARATOR,
    MAX_FORWARD_NODES,
    MAX_STORED_TEXT_LENGTH,
    SEGMENT_PLACEHOLDERS,
    SegmentType,
)
from note_cue.model.schemas import ParsedMessage

logger = logging.getLogger(__name__)

_string_format_warned = False
"""string 格式的告警只记一次：上报格式配错时每条消息都会命中，没必要刷屏。"""


def segment_list(message: Any) -> list[dict[str, Any]]:
    """取出 array 格式的消息段列表；string 格式或缺失时返回空列表。

    收到 string 格式（CQ 码字符串）时记一次告警：这说明 OneBot 实现的上报格式被设成了 string，
    所有消息都会解析成空文本而被丢弃。告警里不带消息内容。
    """
    if isinstance(message, str):
        _warn_string_format_once()
        return []
    if not isinstance(message, list):
        return []
    return [segment for segment in message if isinstance(segment, dict)]


def _warn_string_format_once() -> None:
    global _string_format_warned
    if _string_format_warned:
        return
    _string_format_warned = True
    logger.warning("onebot message is in string (CQ code) format, expected array; set the message post format to array")


def forward_ids(segments: list[dict[str, Any]]) -> list[str]:
    """消息里合并转发段的 id。"""
    ids = [
        str((segment.get("data") or {}).get("id", ""))
        for segment in segments
        if segment.get("type") == SegmentType.FORWARD
    ]
    return [forward_id for forward_id in ids if forward_id]


def render_forward(nodes: Any) -> str:
    """把合并转发里的消息逐条渲染成「昵称: 文本」。

    ``get_forward_msg`` 的返回值各实现略有出入：单条消息的内容可能在 ``message`` 或 ``content`` 里，
    可能是消息段数组也可能是字符串，这里都接受；认不出的条目跳过。原消息里真正的 @全体 写成字面文本。

    Args:
        nodes: 转发里的消息列表。

    Returns:
        多行文本；没有可读内容时为空串。
    """
    if not isinstance(nodes, list):
        return ""
    lines: list[str] = []
    for node in nodes[:MAX_FORWARD_NODES]:
        if not isinstance(node, dict):
            continue
        inner = node.get("data") if isinstance(node.get("data"), dict) else node
        content = inner.get("message") or inner.get("content")
        if isinstance(content, list):
            parsed = parse_segments(segment_list(content), ())
            text = (AT_ALL_TEXT + " " if parsed.is_at_all else "") + parsed.plain_text
        else:
            text = str(content or "")
        text = " ".join(text.split())
        if not text:
            continue
        sender = inner.get("sender") if isinstance(inner.get("sender"), dict) else {}
        name = str(sender.get("card") or sender.get("nickname") or inner.get("nickname") or "").strip()
        lines.append(f"{name}{FORWARD_NODE_SEPARATOR}{text}" if name else text)
    return "\n".join(lines)


def parse_segments(
    segments: list[dict[str, Any]], self_ids: Collection[int], forward_texts: Mapping[str, str] | None = None
) -> ParsedMessage:
    """解析消息段。

    Args:
        segments: array 格式消息段。
        self_ids: 该账号的全部 QQ 号，@ 其中任何一个都算 @我；为空时不识别 @我。
        forward_texts: 合并转发 id 到其展开文本的映射；有的话接在占位符后面。

    Returns:
        解析结果；纯文本已截断到 ``MAX_STORED_TEXT_LENGTH``。
    """
    own_targets = {str(self_id) for self_id in self_ids}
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
            is_at_me = is_at_me or target in own_targets
        elif segment_type == SegmentType.REPLY:
            reply_to = str(data.get("id", "")) or None
        elif segment_type in SEGMENT_PLACEHOLDERS:
            parts.append(SEGMENT_PLACEHOLDERS[segment_type])
            forward_text = (forward_texts or {}).get(str(data.get("id", "")), "")
            if segment_type == SegmentType.FORWARD and forward_text:
                parts.append("\n" + forward_text)
    plain_text = "".join(parts).strip()[:MAX_STORED_TEXT_LENGTH]
    segment_types = tuple(str(segment.get("type", "")) for segment in segments)
    has_at_all_text = not is_at_all and AT_ALL_TEXT in plain_text
    return ParsedMessage(plain_text, reply_to, is_at_me, is_at_all, segment_types, has_at_all_text)
