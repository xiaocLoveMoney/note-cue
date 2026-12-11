from note_cue.service.sanitizer import MASKED_NAME, MASKED_NUMBER, MASKED_PHONE, EventSanitizer, mask_text

SALT = b"test-salt"


def _group_event() -> dict:
    return {
        "post_type": "message",
        "message_type": "group",
        "self_id": 1234567890,
        "user_id": 987654321,
        "group_id": 55556666,
        "sender": {"user_id": 987654321, "nickname": "张三", "card": "班长-张三"},
        "message": [
            {"type": "at", "data": {"qq": "all"}},
            {"type": "at", "data": {"qq": "987654321", "name": "张三"}},
            {"type": "text", "data": {"text": "明天 14:00 开会，联系 13812345678 或 QQ 1122334455"}},
            {"type": "image", "data": {"url": "https://example.invalid/img?key=secret", "file": "abc.jpg"}},
        ],
        "raw_message": "明天 14:00 开会，联系 13812345678",
    }


def test_sanitize_replaces_ids_consistently_and_keeps_at_all() -> None:
    sanitizer = EventSanitizer(SALT)
    result = sanitizer.sanitize(_group_event())

    assert result["user_id"] != 987654321
    assert result["user_id"] == result["sender"]["user_id"]
    assert result["message"][1]["data"]["qq"] == str(result["user_id"])
    assert result["message"][0]["data"]["qq"] == "all"
    assert result["group_id"] != 55556666


def test_sanitize_masks_names_text_and_urls() -> None:
    result = EventSanitizer(SALT).sanitize(_group_event())

    assert result["sender"]["nickname"] == MASKED_NAME
    assert result["sender"]["card"] == MASKED_NAME
    text = result["message"][2]["data"]["text"]
    assert "13812345678" not in text and "1122334455" not in text
    assert "14:00" in text
    assert result["message"][3]["data"]["url"] == ""
    assert "13812345678" not in result["raw_message"]


def test_sanitize_does_not_mutate_input() -> None:
    event = _group_event()
    EventSanitizer(SALT).sanitize(event)
    assert event["user_id"] == 987654321


def test_different_salt_gives_different_pseudo_id() -> None:
    assert EventSanitizer(b"a").pseudo_id(123456) != EventSanitizer(b"b").pseudo_id(123456)


def test_mask_text_keeps_short_numbers() -> None:
    assert mask_text("11月25日 8:30 交 3 份材料") == "11月25日 8:30 交 3 份材料"
    assert mask_text("电话13912345678") == f"电话{MASKED_PHONE}"
    assert mask_text("找 123456 报名") == f"找 {MASKED_NUMBER} 报名"
