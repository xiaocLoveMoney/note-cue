"""跟进消息：@我 的通知之后，同一发送者紧接着补充的没有 @ 的消息要并入同一事务。"""

import json
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import select

from note_cue.clock import now_millis
from note_cue.consts.message_consts import PrefilterResult
from note_cue.model.orm import NoticeItem, RawMessage
from note_cue.service.classify_service import ClassifyService
from note_cue.service.ingest_service import IngestService
from note_cue.service.item_service import ItemService
from note_cue.service.notify_service import NotifyService
from note_cue.service.pipeline import Pipeline
from tests.conftest import NOTICE_GROUP
from tests.fakes import DEFAULT_JUDGEMENT, ScriptedCompleter

TZ = ZoneInfo("Asia/Shanghai")
SELF_ID = 10001
SENDER = 20002
OTHER_SENDER = 30003
WINDOW_MILLIS = 90_000
SECOND = 1000


def _event(message_id: int, sender: int, sent_at_millis: int, text: str, *, is_at_me: bool = False) -> dict:
    segments = [{"type": "at", "data": {"qq": str(SELF_ID)}}] if is_at_me else []
    segments.append({"type": "text", "data": {"text": text}})
    return {
        "post_type": "message",
        "message_type": "group",
        "group_id": NOTICE_GROUP,
        "message_id": message_id,
        "user_id": sender,
        "time": sent_at_millis // SECOND,
        "message": segments,
    }


async def _results(session_factory) -> dict[str, str]:
    async with session_factory() as session:
        rows = await session.scalars(select(RawMessage).order_by(RawMessage.id))
        return {row.plain_text.strip(): row.prefilter_result for row in rows}


def _pipeline(session_factory, profile, completer) -> Pipeline:
    classify = ClassifyService(session_factory, completer, profile, Decimal("1"), TZ)
    notify = NotifyService(session_factory, [], TZ)
    return Pipeline(session_factory, classify, ItemService(session_factory, TZ), notify, WINDOW_MILLIS)


async def test_follow_ups_in_notice_only_group_join_the_item(session_factory, profile, groups_config) -> None:
    ingest = IngestService(session_factory, profile, groups_config, WINDOW_MILLIS)
    ingest.self_id = SELF_ID
    start = now_millis() - 600 * SECOND
    events = [
        _event(1, SENDER, start, "明天下午三点半图书馆开个短会", is_at_me=True),
        _event(2, OTHER_SENDER, start + 20 * SECOND, "收到"),
        _event(3, SENDER, start + 46 * SECOND, "大概到五点半"),
        _event(4, SENDER, start + 60 * SECOND, "晚上我们再一起吃个饭"),
        # 距上一条超过窗口：不再算跟进
        _event(5, SENDER, start + 300 * SECOND, "今天天气不错"),
    ]
    for event in events:
        await ingest.ingest_event(event)

    results = await _results(session_factory)
    assert results["明天下午三点半图书馆开个短会"] == PrefilterResult.DIRECT
    assert results["收到"] == PrefilterResult.DROPPED_TIER
    assert results["大概到五点半"] == PrefilterResult.FOLLOW_UP
    assert results["晚上我们再一起吃个饭"] == PrefilterResult.FOLLOW_UP
    assert results["今天天气不错"] == PrefilterResult.DROPPED_TIER

    completer = ScriptedCompleter([json.dumps({**DEFAULT_JUDGEMENT, "title": "图书馆短会"})])
    stats = await _pipeline(session_factory, profile, completer).run_once()
    assert stats.candidates == 1 and stats.created == 1 and stats.messages == 3
    _, user_prompt = completer.calls[0]
    assert "大概到五点半" in user_prompt and "晚上我们再一起吃个饭" in user_prompt and "收到" not in user_prompt
    async with session_factory() as session:
        assert len(list(await session.scalars(select(NoticeItem)))) == 1


async def test_chain_waits_until_sender_is_quiet(session_factory, profile, groups_config) -> None:
    ingest = IngestService(session_factory, profile, groups_config, WINDOW_MILLIS)
    ingest.self_id = SELF_ID
    now = now_millis()
    # 第一条已超过窗口，但同一发送者 30 秒前还在补充：整段要等最后一条也静置满窗口
    await ingest.ingest_event(_event(1, SENDER, now - 100 * SECOND, "周五晚上七点开班会", is_at_me=True))
    await ingest.ingest_event(_event(2, SENDER, now - 30 * SECOND, "地点在 A301"))

    completer = ScriptedCompleter([json.dumps(DEFAULT_JUDGEMENT)])
    stats = await _pipeline(session_factory, profile, completer).run_once()
    assert stats.candidates == 0 and completer.calls == []


async def test_follow_up_disabled_without_window(session_factory, profile, groups_config) -> None:
    ingest = IngestService(session_factory, profile, groups_config)
    ingest.self_id = SELF_ID
    start = now_millis() - 600 * SECOND
    await ingest.ingest_event(_event(1, SENDER, start, "明天下午三点半图书馆开个短会", is_at_me=True))
    await ingest.ingest_event(_event(2, SENDER, start + 10 * SECOND, "大概到五点半"))
    assert (await _results(session_factory))["大概到五点半"] == PrefilterResult.DROPPED_TIER
