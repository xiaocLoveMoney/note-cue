"""事后修改并入已有事务、指纹合并的范围、失败推送的补发。"""

import json

from sqlalchemy import select

from note_cue.clock import now_millis
from note_cue.consts.item_consts import ItemStatus, Urgency
from note_cue.consts.message_consts import PrefilterResult
from note_cue.consts.notify_consts import MAX_NOTIFY_ATTEMPTS, NotifyKind, NotifyResult
from note_cue.model.orm import NoticeItem, NotificationLog
from note_cue.service.notify_service import NotifyService
from tests.fakes import DEFAULT_JUDGEMENT, ScriptedCompleter
from tests.test_follow_up import OTHER_SENDER, SECOND, SELF_ID, SENDER, TZ, _event, _ingest_all, _pipeline, _results
from tests.test_item_service import _owner_id
from tests.test_notify_service import RecordingNotifier, _item

HOUR = 3600 * SECOND
NOTICE_TEXT = "明天下午三点在A301开班会"
NOTICE = {**DEFAULT_JUDGEMENT, "start_time": "2099-01-01 15:00", "location": "A301"}


def _reply_event(message_id: int, sender: int, sent_at: int, text: str, reply_to: int) -> dict:
    event = _event(message_id, sender, sent_at, text)
    event["message"].insert(0, {"type": "reply", "data": {"id": str(reply_to)}})
    return event


def _image_event(message_id: int, sent_at: int) -> dict:
    event = _event(message_id, SENDER, sent_at, "", is_at_me=True)
    event["message"] = [{"type": "at", "data": {"qq": str(SELF_ID)}}, {"type": "image", "data": {"file": "a.png"}}]
    return event


async def _items(session_factory) -> list[NoticeItem]:
    async with session_factory() as session:
        return list(await session.scalars(select(NoticeItem).order_by(NoticeItem.id)))


async def _create_notice(session_factory, profile, groups_config, start: int) -> None:
    await _ingest_all(session_factory, profile, groups_config, [_event(1, SENDER, start, NOTICE_TEXT, is_at_me=True)])
    completer = ScriptedCompleter([json.dumps(NOTICE)])
    assert (
        await _pipeline(session_factory, profile, completer).run_once(await _owner_id(session_factory))
    ).created == 1


async def test_late_change_by_notice_sender_updates_the_item(
    session_factory, owner_user, profile, groups_config
) -> None:
    start = now_millis() - 2 * HOUR
    await _create_notice(session_factory, profile, groups_config, start)

    late = [_event(2, SENDER, start + HOUR, "时间改到四点"), _event(3, OTHER_SENDER, start + HOUR, "那改到五点吧")]
    await _ingest_all(session_factory, profile, groups_config, late)
    results = await _results(session_factory)
    assert results["时间改到四点"] == PrefilterResult.CORRECTION
    # 别人没有回复原通知，只凭措辞不算
    assert results["那改到五点吧"] == PrefilterResult.DROPPED_TIER

    update = {**NOTICE, "is_update": True, "start_time": "2099-01-01 16:00", "summary": "班会改到四点"}
    completer = ScriptedCompleter([json.dumps(update)])
    stats = await _pipeline(session_factory, profile, completer).run_once(owner_user.id)
    assert stats.rescheduled == 1 and stats.created == 0
    assert json.loads(completer.calls[0][1])["可能相关的已有事务"]["标题"] == NOTICE["title"]
    items = await _items(session_factory)
    assert len(items) == 1 and items[0].reschedule_count == 1 and items[0].summary == "班会改到四点"


async def test_reply_to_notice_changes_location(session_factory, owner_user, profile, groups_config) -> None:
    start = now_millis() - 2 * HOUR
    await _create_notice(session_factory, profile, groups_config, start)

    reply = _reply_event(2, OTHER_SENDER, start + HOUR, "A301 被占了，去 B204", reply_to=1)
    await _ingest_all(session_factory, profile, groups_config, [reply])
    assert PrefilterResult.CORRECTION in (await _results(session_factory)).values()

    update = {**NOTICE, "is_update": True, "location": "B204", "summary": "班会地点改到 B204"}
    stats = await _pipeline(session_factory, profile, ScriptedCompleter([json.dumps(update)])).run_once(owner_user.id)
    assert stats.rescheduled == 1
    assert (await _items(session_factory))[0].location == "B204"


async def test_model_can_reject_a_suspected_change(session_factory, owner_user, profile, groups_config) -> None:
    start = now_millis() - 2 * HOUR
    await _create_notice(session_factory, profile, groups_config, start)

    await _ingest_all(session_factory, profile, groups_config, [_event(2, SENDER, start + HOUR, "我改了个头像")])
    chatter = {**DEFAULT_JUDGEMENT, "is_relevant": False, "confidence": 0.95, "title": "闲聊"}
    stats = await _pipeline(session_factory, profile, ScriptedCompleter([json.dumps(chatter)])).run_once(owner_user.id)
    assert stats.skipped == 1
    items = await _items(session_factory)
    assert len(items) == 1 and items[0].reschedule_count == 0


async def test_image_only_notices_are_not_merged_by_fingerprint(
    session_factory, owner_user, profile, groups_config
) -> None:
    start = now_millis() - 2 * HOUR
    events = [_image_event(1, start), _image_event(2, start + HOUR)]
    await _ingest_all(session_factory, profile, groups_config, events)
    # 模型看不到图片，两次起的标题一样、还判成无关：仍然是两条事务，并且至少进每日摘要
    unreadable = {**DEFAULT_JUDGEMENT, "title": "通知群图片消息", "is_relevant": False, "confidence": 0.3}
    stats = await _pipeline(session_factory, profile, ScriptedCompleter([json.dumps(unreadable)])).run_once(
        owner_user.id
    )
    assert stats.created == 2 and stats.merged == 0
    items = await _items(session_factory)
    assert all(item.urgency == Urgency.DIGEST and "查看原消息" in item.summary for item in items)


async def test_repeated_text_after_expiry_is_a_new_item(session_factory, owner_user, profile, groups_config) -> None:
    start = now_millis() - 2 * HOUR
    await _create_notice(session_factory, profile, groups_config, start)
    async with session_factory() as session:
        (await session.scalar(select(NoticeItem))).status = ItemStatus.EXPIRED
        await session.commit()

    await _ingest_all(
        session_factory, profile, groups_config, [_event(2, SENDER, start + HOUR, NOTICE_TEXT, is_at_me=True)]
    )
    completer = ScriptedCompleter([json.dumps({**NOTICE, "title": "下周班会"})])
    assert (await _pipeline(session_factory, profile, completer).run_once(owner_user.id)).created == 1


async def test_failed_notification_is_retried_until_sent(session_factory, owner_user) -> None:
    notifier = RecordingNotifier(fail_times=1)
    service = NotifyService(session_factory, [notifier], TZ)
    item_id = await _item(session_factory)

    assert await service.notify_item(owner_user.id, item_id, NotifyKind.IMMEDIATE) == 0
    assert await service.retry_failed(owner_user.id) == 1
    # 已补发成功，不会再发第二次
    assert await service.retry_failed(owner_user.id) == 0
    assert len(notifier.messages) == 1


async def test_retry_gives_up_after_max_attempts(session_factory, owner_user) -> None:
    notifier = RecordingNotifier(fail_times=MAX_NOTIFY_ATTEMPTS + 2)
    service = NotifyService(session_factory, [notifier], TZ)
    item_id = await _item(session_factory)

    await service.notify_item(owner_user.id, item_id, NotifyKind.IMMEDIATE)
    for _ in range(MAX_NOTIFY_ATTEMPTS + 2):
        await service.retry_failed(owner_user.id)
    async with session_factory() as session:
        logs = list(await session.scalars(select(NotificationLog)))
    # 同一个去重键只有一行，失败重试在原行上累加次数，到上限后不再尝试
    assert len(logs) == 1 and logs[0].result == NotifyResult.FAILED and logs[0].attempts == MAX_NOTIFY_ATTEMPTS
    assert len(notifier.messages) == 0 and notifier.fail_times == 2
