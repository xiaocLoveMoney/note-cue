from note_cue.consts.group_consts import GroupTier
from note_cue.consts.message_consts import PrefilterResult
from note_cue.service.message_parser import parse_segments, segment_list
from note_cue.service.prefilter_service import meaningful_length, prefilter

SELF_ID = 800000001


def _text(value: str) -> dict:
    return {"type": "text", "data": {"text": value}}


def test_parse_flags_and_placeholders() -> None:
    segments = [
        {"type": "reply", "data": {"id": "77"}},
        {"type": "at", "data": {"qq": "all"}},
        {"type": "at", "data": {"qq": str(SELF_ID)}},
        _text(" 交材料 "),
        {"type": "image", "data": {"file": "x"}},
        {"type": "face", "data": {"id": "1"}},
    ]
    parsed = parse_segments(segments, [SELF_ID])
    assert parsed.is_at_all and parsed.is_at_me
    assert parsed.reply_to_message_id == "77"
    assert parsed.plain_text == "交材料 [图片]"
    assert parsed.segment_types == ("reply", "at", "at", "text", "image", "face")


def test_at_me_requires_self_id() -> None:
    parsed = parse_segments([{"type": "at", "data": {"qq": str(SELF_ID)}}], [])
    assert not parsed.is_at_me


def test_segment_list_ignores_string_format() -> None:
    assert segment_list("[CQ:at,qq=all] hi") == []
    assert segment_list([_text("a"), "bad"]) == [_text("a")]


def test_prefilter_rules() -> None:
    chat = parse_segments([_text("今天食堂的麻辣烫还不错")], [SELF_ID])
    short = parse_segments([_text("收到")], [SELF_ID])
    image_only = parse_segments([{"type": "image", "data": {}}], [SELF_ID])
    at_all = parse_segments([{"type": "at", "data": {"qq": "all"}}, _text("开会")], [SELF_ID])
    keyword = parse_segments([_text("奖学金名单公示了")], [SELF_ID])

    assert prefilter(at_all, GroupTier.IGNORE, False, []) == PrefilterResult.DROPPED_TIER
    assert prefilter(at_all, GroupTier.NOTICE_ONLY, False, []) == PrefilterResult.DIRECT
    assert prefilter(chat, GroupTier.NOTICE_ONLY, False, []) == PrefilterResult.DROPPED_TIER
    assert prefilter(chat, GroupTier.NOTICE_ONLY, True, []) == PrefilterResult.DIRECT
    assert prefilter(chat, GroupTier.FULL, False, []) == PrefilterResult.CANDIDATE
    assert prefilter(short, GroupTier.FULL, False, []) == PrefilterResult.DROPPED_NOISE
    assert prefilter(image_only, GroupTier.FULL, False, []) == PrefilterResult.DROPPED_NOISE
    assert prefilter(keyword, GroupTier.NOTICE_ONLY, False, ["奖学金"]) == PrefilterResult.DIRECT
    assert meaningful_length("[图片] a b") == 2
