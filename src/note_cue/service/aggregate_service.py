"""上下文聚合：把同群同发送者在时间窗内的连续消息合并为一个候选。"""

from collections.abc import Mapping, Sequence

from note_cue.consts.message_consts import MAX_CANDIDATE_TEXT_LENGTH, PrefilterResult
from note_cue.model.orm import RawMessage
from note_cue.model.schemas import Candidate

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
            )
            result.append(candidate)
        open_candidates[key] = (candidate, message.is_announcement)
    return result
