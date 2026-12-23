"""规则预筛：不花钱地决定一条消息是直通、交给模型，还是丢弃。"""

import re
import unicodedata

from note_cue.consts.group_consts import GroupTier
from note_cue.consts.message_consts import (
    ACKNOWLEDGEMENT_TEXTS,
    MIN_DISCUSSION_KEY_LENGTH,
    MIN_MEANINGFUL_TEXT_LENGTH,
    SEGMENT_PLACEHOLDERS,
    PrefilterResult,
)
from note_cue.model.schemas import ParsedMessage

_PLACEHOLDER_PATTERN = re.compile("|".join(re.escape(text) for text in SEGMENT_PLACEHOLDERS.values()))
_WHITESPACE_PATTERN = re.compile(r"\s+")
_WORD_CATEGORY_GROUPS = frozenset({"L", "N"})
"""``letters_and_numbers`` 保留的字符：Unicode 类别的首字母，L 是文字（含汉字），N 是数字（含 ①、Ⅳ、½）。"""


def meaningful_length(text: str) -> int:
    """去掉占位符与空白后的文本长度。"""
    return len(_WHITESPACE_PATTERN.sub("", _PLACEHOLDER_PATTERN.sub("", text)))


def letters_and_numbers(text: str) -> str:
    """只留文字与数字：Unicode 类别为 L*（Lu Ll Lt Lm Lo）或 N*（Nd Nl No）的字符。

    空白、标点、下划线、表情、变体选择符等都去掉。

    与 Python 正则 ``[\\W_]`` 要去掉的字符逐码点相同（``test_text_normalization.py`` 核对全部码点），库里已有的指纹
    因此不变。不用 ``\\W``：别的语言对它的定义不同，Rust 的 ``\\W`` 会去掉 ①、留下组合附标。别的语言要算出同样的结果，
    须按类别写（Rust 正则为 ``[^\\p{L}\\p{N}]``）；``\\s`` 也不必另写，空白都不是 L 或 N。类别取自运行时自带的
    Unicode 数据（Python 3.12 是 15.0），两边版本不同时，只有新版本才收录的字符结果会不同。
    """
    return "".join(char for char in text if unicodedata.category(char)[0] in _WORD_CATEGORY_GROUPS)


def discussion_key(text: str) -> str:
    """讨论发言的归一化键：去掉占位符、标点、表情与空白并转小写，用于识别「收到」类回复和刷屏重复。"""
    return letters_and_numbers(_PLACEHOLDER_PATTERN.sub("", text)).lower()


def is_discussion_noise(text: str) -> bool:
    """其他成员的讨论发言是否是噪声：纯表情/图片、单字、或「收到」「好的」「1」这类回复。"""
    key = discussion_key(text)
    return len(key) < MIN_DISCUSSION_KEY_LENGTH or key in ACKNOWLEDGEMENT_TEXTS


def contains_alert_keyword(text: str, keywords: list[str]) -> bool:
    """文本是否包含任一关注关键词（大小写不敏感）。"""
    lowered = text.lower()
    return any(keyword and keyword.lower() in lowered for keyword in keywords)


def prefilter(
    parsed: ParsedMessage,
    tier: GroupTier,
    is_announcement: bool,
    alert_keywords: list[str],
    is_sender_admin: bool = False,
) -> PrefilterResult:
    """按群分级与消息特征预筛。

    规则：``ignore`` 群一律丢弃；@我、@全体、群公告、命中关键词直通；
    ``notice_only`` 群其余消息丢弃；``full`` 群丢弃过短或只有表情/图片的消息，其余交给模型。

    转发来的通知（正文里是字面的「@全体成员」，在本群不提醒任何人）：群主 / 管理员转的按 @全体 直通；
    普通成员谁都能打出这几个字，所以只交给模型判断，不直通。

    Args:
        parsed: 解析后的消息。
        tier: 所在群分级。
        is_announcement: 是否为群公告。
        alert_keywords: 个人画像中的直通关键词。
        is_sender_admin: 发送者是否为群主或管理员。
    """
    if tier == GroupTier.IGNORE:
        return PrefilterResult.DROPPED_TIER
    is_direct = (
        parsed.is_at_me
        or parsed.is_at_all
        or is_announcement
        or (parsed.has_at_all_text and is_sender_admin)
        or contains_alert_keyword(parsed.plain_text, alert_keywords)
    )
    if is_direct:
        return PrefilterResult.DIRECT
    if parsed.has_at_all_text:
        return PrefilterResult.CANDIDATE
    if tier == GroupTier.NOTICE_ONLY:
        return PrefilterResult.DROPPED_TIER
    if meaningful_length(parsed.plain_text) < MIN_MEANINGFUL_TEXT_LENGTH:
        return PrefilterResult.DROPPED_NOISE
    return PrefilterResult.CANDIDATE
