"""上下文聚合：把同群同发送者在时间窗内的连续消息合并为一个候选，并收集候选所在的群内讨论。"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from note_cue.clock import to_local
from note_cue.consts.message_consts import (
    DUPLICATE_DISCUSSION_NOTE,
    MAX_CANDIDATE_TEXT_LENGTH,
    MAX_DISCUSSION_LINE_LENGTH,
    MAX_DISCUSSION_MESSAGES,
    MAX_DISCUSSION_TEXT_LENGTH,
    SPEAKER_INITIATOR,
    SPEAKER_LETTERS,
    SPEAKER_MEMBER_PREFIX,
    PrefilterResult,
    SegmentType,
)
from note_cue.consts.time_consts import (
    DISCUSSION_OTHER_DAY_FORMAT,
    DISCUSSION_OTHER_YEAR_FORMAT,
    DISCUSSION_TIME_FORMAT,
)
from note_cue.model.orm import RawMessage
from note_cue.model.schemas import Candidate, DiscussionLine
from note_cue.service.prefilter_service import discussion_key, is_discussion_noise
from note_cue.service.sanitizer import clean_display_name

MESSAGE_SEPARATOR = "\n"


def _can_extend(candidate: Candidate, message: RawMessage, window_millis: int, last_was_announcement: bool) -> bool:
    return (
        window_millis > 0
        and not message.is_announcement
        and not last_was_announcement
        and candidate.group_id == message.group_id
        and candidate.sender_id == message.sender_id
        and message.sent_at - candidate.last_sent_at <= window_millis
    )


def aggregate(
    messages: Sequence[RawMessage],
    window_millis: int,
    group_notes: Mapping[int, str],
    reply_texts: Mapping[str, str],
) -> list[Candidate]:
    """聚合消息。群公告总是单独成为一个候选。

    Args:
        messages: 待处理消息，按发送时间升序。
        window_millis: 聚合时间窗；为 0 时不聚合。
        group_notes: 群号到群备注的映射。
        reply_texts: 被回复消息 id 到其文本的映射。

    Returns:
        候选列表，顺序与首条消息的发送顺序一致。
    """
    open_candidates: dict[tuple[int, int], tuple[Candidate, bool]] = {}
    result: list[Candidate] = []
    for message in messages:
        key = (message.group_id, message.sender_id)
        is_direct = message.prefilter_result == PrefilterResult.DIRECT
        current = open_candidates.get(key)
        if current is not None and _can_extend(current[0], message, window_millis, current[1]):
            candidate = current[0]
            candidate.raw_message_ids.append(message.id)
            candidate.text = (candidate.text + MESSAGE_SEPARATOR + message.plain_text)[:MAX_CANDIDATE_TEXT_LENGTH]
            candidate.last_sent_at = message.sent_at
            candidate.is_direct = candidate.is_direct or is_direct
            candidate.is_at_me = candidate.is_at_me or message.is_at_me
        else:
            candidate = Candidate(
                group_id=message.group_id,
                sender_id=message.sender_id,
                raw_message_ids=[message.id],
                text=message.plain_text[:MAX_CANDIDATE_TEXT_LENGTH],
                first_sent_at=message.sent_at,
                last_sent_at=message.sent_at,
                is_direct=is_direct,
                is_at_me=message.is_at_me,
                group_note=group_notes.get(message.group_id, ""),
                reply_text=reply_texts.get(message.reply_to_message_id or "", ""),
                reply_to_message_id=message.reply_to_message_id,
            )
            result.append(candidate)
        open_candidates[key] = (candidate, message.is_announcement)
    return result


@dataclass(frozen=True, slots=True)
class Conversation:
    """候选所在的一段群对话。"""

    end_at: int
    """对话最后一条消息的时间；此后群里安静满一个窗口才算讨论结束。"""
    discussion: list[DiscussionLine]


def speaker_labels(messages: Sequence[RawMessage], initiator_id: int) -> dict[int, str]:
    """发言人显示名：优先用群名片 / 昵称，发起人后面标「（发起人）」；没有昵称时退回代称「发起人」「成员A」……

    Args:
        messages: 按时间升序的消息，用来取昵称与首次发言顺序。
        initiator_id: 发起人 QQ 号。

    Returns:
        发送者 QQ 号到显示名的映射（总包含发起人）。
    """
    names: dict[int, str] = {}
    for message in messages:
        if not names.get(message.sender_id):
            names[message.sender_id] = clean_display_name(message.sender_name or "")
    initiator_name = names.get(initiator_id, "")
    labels = {initiator_id: f"{initiator_name}（{SPEAKER_INITIATOR}）" if initiator_name else SPEAKER_INITIATOR}
    anonymous = 0
    for sender_id, name in names.items():
        if sender_id in labels:
            continue
        if name:
            labels[sender_id] = name
            continue
        suffix = SPEAKER_LETTERS[anonymous] if anonymous < len(SPEAKER_LETTERS) else str(anonymous + 1)
        labels[sender_id] = SPEAKER_MEMBER_PREFIX + suffix
        anonymous += 1
    return labels


def collect_conversation(
    candidate: Candidate, group_messages: Sequence[RawMessage], window_millis: int
) -> Conversation:
    """从候选首条消息起收集群内讨论，并算出这段对话何时结束。

    计时规则：只有和这条通知有关的发言才让窗口重新计时——发起人自己的发言、回复这段对话里某条消息的发言、
    @发起人 的发言。其余发言只要落在窗口内照样进讨论（是否相关交给模型判断），但不延长窗口，
    否则活跃大群里的无关闲聊会把通知一直拖到上限才发出去。

    去噪：其他成员的「收到」「好的」「1」、纯表情 / 图片、单字既不进讨论，也不让窗口重新计时；
    多人发的相同内容只保留第一条并注明人数。
    发起人自己的发言不去噪（发起人回一句「好」可能就是同意了修改）。

    Args:
        candidate: 候选。
        group_messages: 同群从候选首条消息起的消息，按发送时间升序，可以包含候选自身的消息。
        window_millis: 讨论窗口；每来一条相关发言重新计时。为 0 时不收集讨论。

    Returns:
        对话结束时间与讨论发言（不含候选自身的消息；超出上限时先舍弃最早的其他成员发言，发起人的发言尽量保留）。
    """
    if window_millis <= 0:
        return Conversation(end_at=candidate.last_sent_at, discussion=[])
    own_ids = set(candidate.raw_message_ids)
    initiator_target = str(candidate.sender_id)
    end_at = candidate.last_sent_at
    thread_message_ids: set[str] = set()
    kept: list[RawMessage] = []
    duplicates: dict[str, int] = {}
    seen_keys: set[str] = set()
    for message in group_messages:
        if message.sent_at > end_at + window_millis:
            break
        if message.id in own_ids:
            end_at = max(end_at, message.sent_at)
            _remember(thread_message_ids, message)
            continue
        text = message.plain_text.strip()
        is_initiator = message.sender_id == candidate.sender_id
        if not text or (not is_initiator and is_discussion_noise(text)):
            continue
        is_related = (
            is_initiator
            or message.reply_to_message_id in thread_message_ids
            or initiator_target in _at_targets(message)
        )
        if is_related:
            end_at = max(end_at, message.sent_at)
            _remember(thread_message_ids, message)
        key = discussion_key(text)
        if not is_initiator and key in seen_keys:
            duplicates[key] = duplicates.get(key, 0) + 1
            continue
        seen_keys.add(key)
        kept.append(message)
    kept = _trim_discussion(kept, candidate.sender_id)
    labels = speaker_labels(kept, candidate.sender_id)
    lines = [_discussion_line(message, labels, duplicates) for message in kept]
    return Conversation(end_at=end_at, discussion=lines)


def _remember(thread_message_ids: set[str], message: RawMessage) -> None:
    """把消息记进这段对话，之后回复它的发言也算相关。"""
    if message.message_id:
        thread_message_ids.add(message.message_id)


def _at_targets(message: RawMessage) -> set[str]:
    """消息 @ 到的 QQ 号。"""
    return {
        str((segment.get("data") or {}).get("qq", ""))
        for segment in message.segments or []
        if segment.get("type") == SegmentType.AT
    }


def _line_text(message: RawMessage) -> str:
    """单条发言压成一行并截断：换行会让一条消息在 prompt 里伪装成多条发言。"""
    return " ".join(message.plain_text.split())[:MAX_DISCUSSION_LINE_LENGTH]


def _trim_discussion(kept: list[RawMessage], initiator_id: int) -> list[RawMessage]:
    """控制讨论的条数与总字数：先舍弃最早的其他成员发言，发起人的发言（多半是结论）留到最后才舍弃。"""
    kept = list(kept)
    total = sum(len(_line_text(message)) for message in kept)
    while kept and (len(kept) > MAX_DISCUSSION_MESSAGES or total > MAX_DISCUSSION_TEXT_LENGTH):
        index = next((i for i, message in enumerate(kept) if message.sender_id != initiator_id), 0)
        total -= len(_line_text(kept.pop(index)))
    return kept


def _discussion_line(message: RawMessage, labels: Mapping[int, str], duplicates: Mapping[str, int]) -> DiscussionLine:
    text = _line_text(message)
    repeat = duplicates.get(discussion_key(message.plain_text.strip()), 0)
    if repeat:
        text += DUPLICATE_DISCUSSION_NOTE.format(count=repeat)
    return DiscussionLine(message.id, labels[message.sender_id], message.sent_at, text)


def _discussion_stamp(sent_at: int, anchor: datetime, tz: ZoneInfo) -> str:
    """发言时间标签：与原消息同一天只标时刻，不同天带月日，不同年带完整日期。"""
    local = to_local(sent_at, tz)
    if local.date() == anchor.date():
        return local.strftime(DISCUSSION_TIME_FORMAT)
    if local.year == anchor.year:
        return local.strftime(DISCUSSION_OTHER_DAY_FORMAT)
    return local.strftime(DISCUSSION_OTHER_YEAR_FORMAT)


def render_discussion(lines: Sequence[DiscussionLine], anchor_sent_at: int, tz: ZoneInfo) -> str:
    """渲染为「[HH:MM] 成员A: 文本」逐行文本，供 prompt 与事务原文使用（未脱敏，调用方负责）。

    Args:
        lines: 讨论发言。
        anchor_sent_at: 原消息发出时间（毫秒时间戳）；与它不在同一天的发言改标「[MM-DD HH:MM]」，
            讨论跨天时模型才能把发言里的「明天」「今晚」换算到正确日期。
        tz: 本地时区，「同一天」按本地日期判断。
    """
    anchor = to_local(anchor_sent_at, tz)
    return "\n".join(f"[{_discussion_stamp(line.sent_at, anchor, tz)}] {line.speaker}: {line.text}" for line in lines)
