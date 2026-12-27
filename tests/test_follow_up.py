"""跟进与群内讨论：@我 的通知之后，同一发送者的补充并入同一事务；其他人的讨论作为上下文一起交给模型。"""

import json
from zoneinfo import ZoneInfo

from sqlalchemy import select

from note_cue.clock import now_millis
from note_cue.consts.message_consts import PrefilterResult
from note_cue.consts.notify_consts import NotifyKind
from note_cue.model.orm import ItemSource, NoticeItem, RawMessage
from note_cue.service.item_service import ItemService
from note_cue.service.notify_service import NotifyService, format_item_mail
from note_cue.service.pipeline import Pipeline
from tests.conftest import NOTICE_GROUP
from tests.fakes import DEFAULT_JUDGEMENT, ScriptedCompleter
from tests.pipeline_support import make_classify, make_ingest
from tests.test_item_service import _owner_id

TZ = ZoneInfo("Asia/Shanghai")
SELF_ID = 10001
SENDER = 20002
OTHER_SENDER = 30003
MEMBER_BASE = 40000
WINDOW_MILLIS = 90_000
SECOND = 1000


def _event(
    message_id: int,
    sender: int,
    sent_at_millis: int,
    text: str,
    *,
    is_at_me: bool = False,
    name: str = "",
    reply_to: int | None = None,
    role: str = "member",
    segments: list[dict] | None = None,
) -> dict:
    if segments is not None:
        return _wrap(message_id, sender, sent_at_millis, name, role, segments)
    segments = [{"type": "at", "data": {"qq": str(SELF_ID)}}] if is_at_me else []
    if reply_to is not None:
        segments.append({"type": "reply", "data": {"id": str(reply_to)}})
    segments.append({"type": "text", "data": {"text": text}})
    return _wrap(message_id, sender, sent_at_millis, name, role, segments)


def _wrap(message_id: int, sender: int, sent_at_millis: int, name: str, role: str, segments: list[dict]) -> dict:
    return {
        "post_type": "message",
        "message_type": "group",
        "group_id": NOTICE_GROUP,
        "message_id": message_id,
        "user_id": sender,
        "sender": {"user_id": sender, "nickname": name, "card": "", "role": role},
        "time": sent_at_millis // SECOND,
        "message": segments,
    }


async def _results(session_factory) -> dict[str, str]:
    async with session_factory() as session:
        rows = await session.scalars(select(RawMessage).order_by(RawMessage.id))
        return {row.plain_text.strip(): row.prefilter_result for row in rows}


def _pipeline(session_factory, profile, completer) -> Pipeline:
    classify = make_classify(session_factory, completer)
    notify = NotifyService(session_factory, [], TZ)
    return Pipeline(session_factory, classify, ItemService(session_factory, TZ), notify, WINDOW_MILLIS)


async def test_follow_ups_in_notice_only_group_join_the_item(
    session_factory, owner_user, profile, groups_config
) -> None:
    ingest = await make_ingest(session_factory, owner_user.id, profile, groups_config, WINDOW_MILLIS)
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
    stats = await _pipeline(session_factory, profile, completer).run_once(owner_user.id)
    assert stats.candidates == 1 and stats.created == 1 and stats.messages == 3
    _, user_prompt = completer.calls[0]
    assert "大概到五点半" in user_prompt and "晚上我们再一起吃个饭" in user_prompt and "收到" not in user_prompt
    async with session_factory() as session:
        assert len(list(await session.scalars(select(NoticeItem)))) == 1


async def test_content_sent_before_the_mention_joins_the_item(
    session_factory, owner_user, profile, groups_config
) -> None:
    ingest = await make_ingest(session_factory, owner_user.id, profile, groups_config, WINDOW_MILLIS)
    ingest.self_id = SELF_ID
    start = now_millis() - 600 * SECOND
    events = [
        # 距下一条超过窗口：不算这次通知的内容
        _event(1, SENDER, start - 300 * SECOND, "今天天气不错"),
        _event(2, SENDER, start, "明天下午三点在 A301 开班会"),
        _event(3, OTHER_SENDER, start + 5 * SECOND, "晚上一起打球吗"),
        _event(4, SENDER, start + 20 * SECOND, "记得带学生证"),
        # 只有 @，没有正文
        _event(5, SENDER, start + 40 * SECOND, "", is_at_me=True),
    ]
    for event in events:
        await ingest.ingest_event(event)

    results = await _results(session_factory)
    assert results["今天天气不错"] == PrefilterResult.DROPPED_TIER
    assert results["明天下午三点在 A301 开班会"] == PrefilterResult.LEAD_IN
    assert results["记得带学生证"] == PrefilterResult.LEAD_IN
    assert results["晚上一起打球吗"] == PrefilterResult.DROPPED_TIER
    assert results[""] == PrefilterResult.DIRECT

    completer = ScriptedCompleter([json.dumps(DEFAULT_JUDGEMENT)])
    stats = await _pipeline(session_factory, profile, completer).run_once(owner_user.id)
    assert stats.candidates == 1 and stats.created == 1 and stats.messages == 3
    content = json.loads(completer.calls[0][1])["消息内容"]
    assert "明天下午三点在 A301 开班会" in content and "记得带学生证" in content and "今天天气不错" not in content


async def test_chain_waits_until_sender_is_quiet(session_factory, owner_user, profile, groups_config) -> None:
    ingest = await make_ingest(session_factory, owner_user.id, profile, groups_config, WINDOW_MILLIS)
    ingest.self_id = SELF_ID
    now = now_millis()
    # 第一条已超过窗口，但同一发送者 30 秒前还在补充：整段要等最后一条也静置满窗口
    await ingest.ingest_event(_event(1, SENDER, now - 100 * SECOND, "周五晚上七点开班会", is_at_me=True))
    await ingest.ingest_event(_event(2, SENDER, now - 30 * SECOND, "地点在 A301"))

    completer = ScriptedCompleter([json.dumps(DEFAULT_JUDGEMENT)])
    stats = await _pipeline(session_factory, profile, completer).run_once(owner_user.id)
    assert stats.candidates == 0 and completer.calls == []


async def test_follow_up_disabled_without_window(session_factory, owner_user, profile, groups_config) -> None:
    ingest = await make_ingest(session_factory, owner_user.id, profile, groups_config)
    ingest.self_id = SELF_ID
    start = now_millis() - 600 * SECOND
    await ingest.ingest_event(_event(1, SENDER, start, "明天下午三点半图书馆开个短会", is_at_me=True))
    await ingest.ingest_event(_event(2, SENDER, start + 10 * SECOND, "大概到五点半"))
    assert (await _results(session_factory))["大概到五点半"] == PrefilterResult.DROPPED_TIER


async def _ingest_all(session_factory, profile, groups_config, events: list[dict]) -> None:
    ingest = await make_ingest(session_factory, await _owner_id(session_factory), profile, groups_config, WINDOW_MILLIS)
    ingest.self_id = SELF_ID
    for event in events:
        await ingest.ingest_event(event)


async def test_discussion_reaches_model_and_mail(session_factory, owner_user, profile, groups_config) -> None:
    start = now_millis() - 600 * SECOND
    events = [
        _event(1, SENDER, start, "后天中午记得搞访谈", is_at_me=True, name="小王"),
        _event(2, SENDER, start + 8 * SECOND, "总共8个人去", name="小王"),
        _event(3, SENDER, start + 20 * SECOND, "4个人一组", name="小王"),
        _event(4, OTHER_SENDER, start + 39 * SECOND, "要不两两分吧", name="小李"),
        _event(5, SENDER, start + 49 * SECOND, "好", name="小王"),
    ]
    await _ingest_all(session_factory, profile, groups_config, events)

    completer = ScriptedCompleter([json.dumps({**DEFAULT_JUDGEMENT, "title": "访谈分组"})])
    stats = await _pipeline(session_factory, profile, completer).run_once(owner_user.id)
    assert stats.created == 1
    payload = json.loads(completer.calls[0][1])
    assert "要不两两分吧" not in payload["消息内容"]
    assert "小李: 要不两两分吧" in payload["群内讨论"]

    async with session_factory() as session:
        item = await session.scalar(select(NoticeItem))
        sources = list(
            await session.scalars(select(RawMessage).join(ItemSource, ItemSource.raw_message_id == RawMessage.id))
        )
    assert "要不两两分吧" in item.source_text
    assert len(sources) == len(events)
    mail = format_item_mail(item, NotifyKind.IMMEDIATE, sources, TZ)
    assert "群消息 · 小王（发起人）\n> 后天中午记得搞访谈" in mail
    assert "群消息 · 小李\n> 要不两两分吧" in mail


async def test_discussion_drops_acknowledgements_and_duplicates(
    session_factory, owner_user, profile, groups_config
) -> None:
    start = now_millis() - 600 * SECOND
    events = [_event(1, SENDER, start, "周五晚上七点在 A301 开班会", is_at_me=True)]
    replies = ["收到", "好的！", "1", "[图片]", "收到收到~", "嗯嗯", "👌"]
    events += [
        _event(10 + index, MEMBER_BASE + index, start + (index + 1) * SECOND, text)
        for index, text in enumerate(replies * 5)
    ]
    for index in range(3):
        events.append(_event(100 + index, MEMBER_BASE + 200 + index, start + (40 + index) * SECOND, "要带电脑吗？"))
    await _ingest_all(session_factory, profile, groups_config, events)

    completer = ScriptedCompleter([json.dumps(DEFAULT_JUDGEMENT)])
    await _pipeline(session_factory, profile, completer).run_once(owner_user.id)
    discussion = json.loads(completer.calls[0][1])["群内讨论"]
    assert discussion.count("\n") == 0
    assert "要带电脑吗？（另有 2 人发了相同内容）" in discussion
    assert "收到" not in discussion and "好的" not in discussion


async def test_discussion_window_restarts_on_each_reply(session_factory, owner_user, profile, groups_config) -> None:
    now = now_millis()
    events = [
        _event(1, SENDER, now - 300 * SECOND, "周五晚上七点开班会", is_at_me=True),
        _event(2, OTHER_SENDER, now - 220 * SECOND, "能改到八点吗", reply_to=1),
        _event(3, MEMBER_BASE, now - 140 * SECOND, "八点我也可以", reply_to=2),
        # 讨论还在继续：距最后一条相关发言不到一个窗口
        _event(4, MEMBER_BASE + 1, now - 60 * SECOND, "那就八点吧", reply_to=3),
    ]
    await _ingest_all(session_factory, profile, groups_config, events)
    completer = ScriptedCompleter([json.dumps(DEFAULT_JUDGEMENT)])
    stats = await _pipeline(session_factory, profile, completer).run_once(owner_user.id)
    assert stats.candidates == 0 and completer.calls == []


async def test_unrelated_chatter_does_not_keep_window_open(session_factory, owner_user, profile, groups_config) -> None:
    now = now_millis()
    events = [_event(1, SENDER, now - 300 * SECOND, "周五晚上七点开班会", is_at_me=True)]
    # 活跃大群：没人回复这条通知，闲聊一直持续到现在
    events += [_event(10 + i, MEMBER_BASE + i, now - (280 - i * 20) * SECOND, f"今晚吃什么 {i}") for i in range(14)]
    await _ingest_all(session_factory, profile, groups_config, events)
    completer = ScriptedCompleter([json.dumps(DEFAULT_JUDGEMENT)])
    stats = await _pipeline(session_factory, profile, completer).run_once(owner_user.id)
    assert stats.created == 1
    assert "今晚吃什么 13" not in json.loads(completer.calls[0][1])["群内讨论"]


async def test_acknowledgements_do_not_keep_window_open(session_factory, owner_user, profile, groups_config) -> None:
    now = now_millis()
    events = [_event(1, SENDER, now - 300 * SECOND, "周五晚上七点开班会", is_at_me=True)]
    # 大群里「收到」一直刷到现在，但最后一条有效发言早已超过窗口
    events += [_event(10 + i, MEMBER_BASE + i, now - (280 - i * 20) * SECOND, "收到") for i in range(14)]
    await _ingest_all(session_factory, profile, groups_config, events)
    completer = ScriptedCompleter([json.dumps(DEFAULT_JUDGEMENT)])
    stats = await _pipeline(session_factory, profile, completer).run_once(owner_user.id)
    assert stats.created == 1


async def test_long_discussion_is_processed_after_max_wait(session_factory, owner_user, profile, groups_config) -> None:
    now = now_millis()
    start = now - 16 * 60 * SECOND
    events = [_event(1, SENDER, start, "周五晚上七点开班会", is_at_me=True)]
    events += [
        _event(10 + i, MEMBER_BASE + i, start + (i + 1) * 60 * SECOND, f"第{i}个问题：要带什么", reply_to=1)
        for i in range(16)
    ]
    await _ingest_all(session_factory, profile, groups_config, events)
    completer = ScriptedCompleter([json.dumps(DEFAULT_JUDGEMENT)])
    stats = await _pipeline(session_factory, profile, completer).run_once(owner_user.id)
    assert stats.created == 1
    assert "第14个问题" in json.loads(completer.calls[0][1])["群内讨论"]


FORWARDED_NOTICE = "@全体成员 明天下午三点在 A301 开年级大会，务必参加"


async def test_forwarded_at_all_text_is_not_dropped(session_factory, owner_user, profile, groups_config) -> None:
    start = now_millis() - 600 * SECOND
    events = [
        # 逐条转发：@全体 变成了字面文本，在本群不提醒任何人
        _event(1, SENDER, start, FORWARDED_NOTICE, role="admin"),
        # 普通成员谁都能打出这几个字：交给模型判断，不直通
        _event(2, OTHER_SENDER, start + 200 * SECOND, FORWARDED_NOTICE + "（转）"),
        _event(3, MEMBER_BASE, start + 400 * SECOND, "今天食堂的麻辣烫还不错"),
    ]
    await _ingest_all(session_factory, profile, groups_config, events)
    results = await _results(session_factory)
    assert results[FORWARDED_NOTICE] == PrefilterResult.DIRECT
    assert results[FORWARDED_NOTICE + "（转）"] == PrefilterResult.CANDIDATE
    assert results["今天食堂的麻辣烫还不错"] == PrefilterResult.DROPPED_TIER


async def test_merged_forward_is_expanded(session_factory, owner_user, profile, groups_config) -> None:
    ingest = await make_ingest(session_factory, owner_user.id, profile, groups_config, WINDOW_MILLIS)
    ingest.self_id = SELF_ID
    calls: list[str] = []

    async def resolver(forward_id: str):
        calls.append(forward_id)
        return [
            {
                "sender": {"nickname": "教务处"},
                "message": [
                    {"type": "at", "data": {"qq": "all"}},
                    {"type": "text", "data": {"text": "明天下午三点在 A301 开年级大会"}},
                ],
            },
            {"sender": {"nickname": "教务处"}, "content": "务必参加"},
            "看不懂的条目",
        ]

    ingest.forward_resolver = resolver
    start = now_millis() - 600 * SECOND
    event = _event(1, SENDER, start, "", role="owner", segments=[{"type": "forward", "data": {"id": "res-1"}}])
    await ingest.ingest_event(event)
    # 补漏时再次遇到同一条：不重复取
    await ingest.ingest_event(event)
    assert calls == ["res-1"]

    async with session_factory() as session:
        row = await session.scalar(select(RawMessage))
    assert row.prefilter_result == PrefilterResult.DIRECT
    assert row.plain_text == "[合并转发]\n教务处: @全体成员 明天下午三点在 A301 开年级大会\n教务处: 务必参加"

    completer = ScriptedCompleter([json.dumps(DEFAULT_JUDGEMENT)])
    stats = await _pipeline(session_factory, profile, completer).run_once(owner_user.id)
    assert stats.created == 1
    assert "年级大会" in json.loads(completer.calls[0][1])["消息内容"]


async def test_merged_forward_without_resolver_keeps_placeholder(
    session_factory, owner_user, profile, groups_config
) -> None:
    event = _event(1, SENDER, now_millis(), "", segments=[{"type": "forward", "data": {"id": "res-1"}}])
    await _ingest_all(session_factory, profile, groups_config, [event])
    async with session_factory() as session:
        row = await session.scalar(select(RawMessage))
    assert row.plain_text == "[合并转发]" and row.prefilter_result == PrefilterResult.DROPPED_TIER
