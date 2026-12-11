from note_cue.consts.message_consts import PrefilterResult
from note_cue.model.orm import RawMessage
from note_cue.service.aggregate_service import aggregate

WINDOW = 60_000


def _msg(raw_id: int, sender: int, sent_at: int, text: str, *, direct=False, announcement=False, reply=None):
    return RawMessage(
        id=raw_id,
        group_id=1,
        sender_id=sender,
        sent_at=sent_at,
        plain_text=text,
        is_at_me=False,
        is_announcement=announcement,
        reply_to_message_id=reply,
        prefilter_result=PrefilterResult.DIRECT if direct else PrefilterResult.CANDIDATE,
    )


def test_merge_consecutive_messages_from_same_sender() -> None:
    messages = [
        _msg(1, 10, 0, "明天下午"),
        _msg(2, 20, 5_000, "插话"),
        _msg(3, 10, 30_000, "三点开会", direct=True, reply="99"),
        _msg(4, 10, 200_000, "另一件事"),
    ]
    candidates = aggregate(messages, WINDOW, {1: "班级群"}, {"99": "被回复"})
    assert [c.raw_message_ids for c in candidates] == [[1, 3], [2], [4]]
    first = candidates[0]
    assert first.text == "明天下午\n三点开会" and first.is_direct and first.group_note == "班级群"


def test_announcement_is_never_merged() -> None:
    messages = [_msg(1, 10, 0, "公告", announcement=True, direct=True), _msg(2, 10, 1_000, "补充")]
    assert [c.raw_message_ids for c in aggregate(messages, WINDOW, {}, {})] == [[1], [2]]
