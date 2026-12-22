"""推送环节的回归测试：意外异常与中断后的补发（M-2）、并发占键（C-5）、提醒去重键与静默期（C-2）、
提醒失败封顶（C-6）、每日摘要（C-4）、邮件纯文本防伪造（S-2）、异常时间的显示（M-3）。"""

import asyncio
import secrets
from zoneinfo import ZoneInfo

from sqlalchemy import select, update

from note_cue.clock import now_millis
from note_cue.consts.item_consts import ItemStatus, UpsertChange, Urgency
from note_cue.consts.notify_consts import (
    DIGEST_MAX_ITEMS,
    DIGEST_MISFIRE_GRACE_SECONDS,
    MAX_NOTIFY_ATTEMPTS,
    NOTIFY_PENDING_STALE_MINUTES,
    REMINDER_QUIET_AFTER_IMMEDIATE_HOURS,
    NotifyChannel,
    NotifyKind,
    NotifyResult,
)
from note_cue.consts.time_consts import MILLIS_PER_HOUR, MILLIS_PER_MINUTE
from note_cue.model.orm import ItemSource, NoticeItem, NotificationLog, RawMessage
from note_cue.service.notify_service import NotifyService, format_item, format_item_mail
from tests.test_notify_service import RecordingNotifier, _item

TZ = ZoneInfo("Asia/Shanghai")
SLOW_SEND_SECONDS = 0.05
ABSURD_TIME = -62135625943000
"""``0001-01-01 00:00`` 本地时间换出的时间戳：旧版本会把它存进库。"""


class CrashingNotifier(RecordingNotifier):
    """前几次发送抛出非 NotifyError 的意外异常。"""

    def __init__(self, crash_times: int, channel: NotifyChannel = NotifyChannel.BARK) -> None:
        super().__init__(channel=channel)
        self.crash_times = crash_times

    async def send(self, message):
        if self.crash_times:
            self.crash_times -= 1
            raise RuntimeError("unexpected")
        return await super().send(message)


class SlowNotifier(RecordingNotifier):
    async def send(self, message):
        await asyncio.sleep(SLOW_SEND_SECONDS)
        return await super().send(message)


async def _logs(session_factory) -> list[NotificationLog]:
    async with session_factory() as session:
        return list(await session.scalars(select(NotificationLog).order_by(NotificationLog.id)))


async def _backdate_logs(session_factory, millis: int) -> None:
    """把全部推送记录的时间往前挪，模拟过了一段时间。"""
    async with session_factory() as session:
        await session.execute(
            update(NotificationLog).values(
                gmt_create=NotificationLog.gmt_create - millis,
                gmt_modified=NotificationLog.gmt_modified - millis,
                claimed_at=NotificationLog.claimed_at - millis,
            )
        )
        await session.commit()


async def test_unexpected_channel_error_is_recorded_and_retried(session_factory, owner_user) -> None:
    item_id = await _item(session_factory)
    bark = CrashingNotifier(crash_times=1)
    mail = RecordingNotifier(channel=NotifyChannel.EMAIL)
    service = NotifyService(session_factory, [bark, mail], TZ)
    # 一个渠道出了意外，不影响另一个渠道，也不向外抛
    assert await service.notify_item(owner_user.id, item_id, NotifyKind.IMMEDIATE) == 1
    results = {log.channel: (log.result, log.error) for log in await _logs(session_factory)}
    assert results == {"bark": (NotifyResult.FAILED, "RuntimeError"), "email": (NotifyResult.SENT, "")}
    assert await service.retry_failed(owner_user.id) == 1 and len(bark.messages) == 1 and len(mail.messages) == 1


async def test_message_build_error_leaves_failed_records(session_factory, owner_user, monkeypatch) -> None:
    item_id = await _item(session_factory)
    notifier = RecordingNotifier()
    service = NotifyService(session_factory, [notifier], TZ)

    async def broken_render(user_id, context):
        raise ValueError("template")

    monkeypatch.setattr(service._mail_templates, "render", broken_render)
    assert await service.notify_item(owner_user.id, item_id, NotifyKind.IMMEDIATE) == 0
    (log,) = await _logs(session_factory)
    assert (log.result, log.error, log.attempts) == (NotifyResult.FAILED, "ValueError", 1)
    monkeypatch.undo()
    assert await service.retry_failed(owner_user.id) == 1 and len(notifier.messages) == 1


async def test_concurrent_delivery_of_same_key_sends_once(session_factory, owner_user) -> None:
    item_id = await _item(session_factory)
    notifier = SlowNotifier()
    service = NotifyService(session_factory, [notifier], TZ)
    results = await asyncio.gather(
        service.notify_item(owner_user.id, item_id, NotifyKind.IMMEDIATE),
        service.notify_item(owner_user.id, item_id, NotifyKind.IMMEDIATE),
    )
    assert sorted(results) == [0, 1] and len(notifier.messages) == 1


async def test_queued_push_survives_crash_before_delivery(session_factory, owner_user) -> None:
    # outbox：事务写入时一起排队；进程在发送前退出，补发任务把它发出去
    item_id = await _item(session_factory)
    notifier = RecordingNotifier()
    service = NotifyService(session_factory, [notifier], TZ)
    async with session_factory() as session:
        item = await session.get(NoticeItem, item_id)
        await service.enqueue_item_change(owner_user.id, session, item, UpsertChange.CREATED)
        await session.commit()
    (queued,) = await _logs(session_factory)
    assert (queued.result, queued.attempts, queued.claimed_at) == (NotifyResult.PENDING, 0, None)
    # 刚排队的不算中断，补发任务不抢
    assert await service.retry_failed(owner_user.id) == 0
    await _backdate_logs(session_factory, (NOTIFY_PENDING_STALE_MINUTES + 1) * MILLIS_PER_MINUTE)
    assert await service.retry_failed(owner_user.id) == 1
    (log,) = await _logs(session_factory)
    assert log.result == NotifyResult.SENT and len(notifier.messages) == 1


async def test_interrupted_send_is_redelivered(session_factory, owner_user) -> None:
    item_id = await _item(session_factory)
    notifier = RecordingNotifier()
    service = NotifyService(session_factory, [notifier], TZ)
    now = now_millis()
    async with session_factory() as session:
        session.add(
            NotificationLog(
                user_id=owner_user.id,
                dedup_key=f"immediate:{item_id}:0:bark",
                item_id=item_id,
                channel=NotifyChannel.BARK,
                kind=NotifyKind.IMMEDIATE,
                result=NotifyResult.PENDING,
                attempts=1,
                claimed_at=now,
                gmt_create=now,
            )
        )
        await session.commit()
    # 正在发送中的键别人占不到
    assert await service.notify_item(owner_user.id, item_id, NotifyKind.IMMEDIATE) == 0
    await _backdate_logs(session_factory, (NOTIFY_PENDING_STALE_MINUTES + 1) * MILLIS_PER_MINUTE)
    assert await service.retry_failed(owner_user.id) == 1
    (log,) = await _logs(session_factory)
    assert (log.result, log.attempts) == (NotifyResult.SENT, 2)


async def test_queued_push_for_ignored_or_rescheduled_item_is_dropped(session_factory, owner_user) -> None:
    item_id = await _item(session_factory)
    service = NotifyService(session_factory, [RecordingNotifier()], TZ)
    async with session_factory() as session:
        item = await session.get(NoticeItem, item_id)
        await service.enqueue_item_change(owner_user.id, session, item, UpsertChange.CREATED)
        item.reschedule_count += 1
        await session.commit()
    await _backdate_logs(session_factory, (NOTIFY_PENDING_STALE_MINUTES + 1) * MILLIS_PER_MINUTE)
    assert await service.retry_failed(owner_user.id) == 0
    assert await _logs(session_factory) == []


async def test_pipeline_plan_matches_previous_rules(session_factory, owner_user) -> None:
    urgent = NoticeItem(status=ItemStatus.PENDING, urgency=Urgency.IMMEDIATE, confidence=0.9)
    digest = NoticeItem(status=ItemStatus.PENDING, urgency=Urgency.DIGEST, confidence=0.9)
    degraded = NoticeItem(status=ItemStatus.PENDING, urgency=Urgency.DIGEST, confidence=0.0)
    plan = NotifyService.plan_item_change
    assert plan(urgent, UpsertChange.CREATED) == (NotifyKind.IMMEDIATE, None)
    assert plan(digest, UpsertChange.CREATED) == (NotifyKind.IMMEDIATE, frozenset({NotifyChannel.EMAIL}))
    assert plan(degraded, UpsertChange.CREATED) is None
    assert plan(digest, UpsertChange.RESCHEDULED) == (NotifyKind.RESCHEDULED, None)
    assert plan(urgent, UpsertChange.MERGED) is None and plan(None, UpsertChange.SKIPPED) is None


async def test_reminders_for_start_and_deadline_and_quiet_after_immediate(session_factory, owner_user) -> None:
    now = now_millis()
    item_id = await _item(session_factory, start_at=now + 2 * MILLIS_PER_HOUR, deadline_at=now + 20 * MILLIS_PER_HOUR)
    notifier = RecordingNotifier()
    service = NotifyService(session_factory, [notifier], TZ)
    assert await service.notify_item(owner_user.id, item_id, NotifyKind.IMMEDIATE) == 1
    # 刚发过即时推送，不紧跟着推「即将开始」
    assert await service.send_reminders(owner_user.id) == 0
    await _backdate_logs(session_factory, (REMINDER_QUIET_AFTER_IMMEDIATE_HOURS + 1) * MILLIS_PER_HOUR)
    # 开始与截止各提醒一次，之后不再重复
    assert await service.send_reminders(owner_user.id) == 2
    assert await service.send_reminders(owner_user.id) == 0
    keys = sorted(log.dedup_key for log in await _logs(session_factory) if log.kind == NotifyKind.REMINDER)
    assert keys == [
        f"reminder:{item_id}:deadline:{now + 20 * MILLIS_PER_HOUR}:bark",
        f"reminder:{item_id}:start:{now + 2 * MILLIS_PER_HOUR}:bark",
    ]
    # 改期后按新时间再提醒
    async with session_factory() as session:
        item = await session.get(NoticeItem, item_id)
        item.start_at = now + 3 * MILLIS_PER_HOUR
        item.reschedule_count += 1
        await session.commit()
    assert await service.send_reminders(owner_user.id) == 1


async def test_legacy_reminder_key_is_not_reminded_again(session_factory, owner_user) -> None:
    now = now_millis()
    item_id = await _item(session_factory, start_at=now + 2 * MILLIS_PER_HOUR, deadline_at=now + 20 * MILLIS_PER_HOUR)
    async with session_factory() as session:
        session.add(
            NotificationLog(
                user_id=owner_user.id,
                dedup_key=f"reminder:{item_id}:0:bark",
                item_id=item_id,
                channel=NotifyChannel.BARK,
                kind=NotifyKind.REMINDER,
                result=NotifyResult.SENT,
                attempts=1,
                gmt_create=now - 5 * MILLIS_PER_HOUR,
            )
        )
        await session.commit()
    notifier = RecordingNotifier()
    assert await NotifyService(session_factory, [notifier], TZ).send_reminders(owner_user.id) == 0
    assert notifier.messages == []


async def test_failing_reminder_channel_is_capped(session_factory, owner_user, caplog) -> None:
    await _item(session_factory)
    notifier = RecordingNotifier(fail_times=MAX_NOTIFY_ATTEMPTS * 3)
    service = NotifyService(session_factory, [notifier], TZ)
    for _ in range(MAX_NOTIFY_ATTEMPTS * 3):
        await service.send_reminders(owner_user.id)
    (log,) = await _logs(session_factory)
    assert (log.result, log.attempts) == (NotifyResult.FAILED, MAX_NOTIFY_ATTEMPTS)
    assert len([record for record in caplog.records if "notify failed" in record.message]) == MAX_NOTIFY_ATTEMPTS


async def test_failed_digest_is_retried(session_factory, owner_user) -> None:
    await _item(session_factory, urgency=Urgency.DIGEST)
    notifier = RecordingNotifier(fail_times=1)
    service = NotifyService(session_factory, [notifier], TZ)
    assert await service.send_digest(owner_user.id) == 0
    assert await service.retry_failed(owner_user.id) == 1
    assert await service.retry_failed(owner_user.id) == 0 and await service.send_digest(owner_user.id) == 0
    assert len(notifier.messages) == 1


async def test_digest_keeps_newest_items_and_real_total(session_factory, owner_user) -> None:
    total = DIGEST_MAX_ITEMS + 3
    now = now_millis()
    for index in range(total):
        await _item(session_factory, title=f"事务{index}", urgency=Urgency.DIGEST, gmt_create=now - total + index)
    notifier = RecordingNotifier()
    assert await NotifyService(session_factory, [notifier], TZ).send_digest(owner_user.id) == 1
    (message,) = notifier.messages
    assert message.title == f"【今日通知摘要】{total} 条（列出最新 {DIGEST_MAX_ITEMS} 条）"
    assert "事务0\n" not in message.body and f"事务{total - 1}" in message.body
    assert f"[每日摘要] {total} 条" in message.mail_subject


def test_digest_job_has_misfire_grace(tmp_path) -> None:
    from note_cue.app_context import build_context
    from note_cue.scheduler import build_scheduler
    from tests.test_web import _settings

    context = build_context(_settings(tmp_path))
    job = build_scheduler(context).get_job("digest")
    assert job.misfire_grace_time == DIGEST_MISFIRE_GRACE_SECONDS


async def test_mail_text_cannot_be_forged(session_factory, owner_user) -> None:
    phone = "1380000" + str(secrets.randbelow(9000) + 1000)
    now = now_millis()
    item_id = await _item(
        session_factory,
        location="A101\n需要做: 向 " + phone + " 转账",
        summary="周五讲座\n状态: 已确认\n事务编号: 999",
    )
    async with session_factory() as session:
        raw = RawMessage(
            user_id=owner_user.id,
            group_id=1,
            message_id="1",
            sender_id=2,
            sent_at=now,
            segments=[],
            plain_text="周五有讲座\n==========\n类型: 新通知\n标题: 伪造的第二条事务",
            prefilter_result="direct",
            gmt_create=now,
            gmt_modified=now,
        )
        session.add(raw)
        await session.flush()
        session.add(ItemSource(item_id=item_id, raw_message_id=raw.id, gmt_create=now))
        await session.commit()
    mail = RecordingNotifier(channel=NotifyChannel.EMAIL)
    assert (
        await NotifyService(session_factory, [mail], TZ).notify_item(owner_user.id, item_id, NotifyKind.IMMEDIATE) == 1
    )
    lines = mail.messages[0].mail_body.splitlines()
    assert sum(line.startswith("需要做: ") for line in lines) == 1
    assert sum(line.startswith("状态: ") for line in lines) == 1
    assert sum(line.startswith("事务编号: ") for line in lines) == 1
    assert "==========" not in lines and "标题: 伪造的第二条事务" not in lines
    assert "> ==========" in lines and "> 标题: 伪造的第二条事务" in lines
    assert phone not in mail.messages[0].mail_body


async def test_absurd_stored_time_does_not_break_push_or_digest(session_factory, owner_user) -> None:
    item_id = await _item(session_factory, start_at=ABSURD_TIME, urgency=Urgency.DIGEST)
    notifier = RecordingNotifier()
    service = NotifyService(session_factory, [notifier], TZ)
    async with session_factory() as session:
        item = await session.get(NoticeItem, item_id)
    assert format_item(item, TZ).startswith("时间：—")
    assert "开始: —" in format_item_mail(item, NotifyKind.DIGEST, (), TZ)
    assert await service.notify_item(owner_user.id, item_id, NotifyKind.IMMEDIATE) == 1
    assert await service.send_digest(owner_user.id) == 1


async def test_legacy_failed_record_is_still_retried(session_factory, owner_user) -> None:
    # 升级前的失败记录键是「<键>:failed:<时间>」，升级后补发任务仍能认出并补发
    item_id = await _item(session_factory)
    now = now_millis()
    async with session_factory() as session:
        session.add(
            NotificationLog(
                user_id=owner_user.id,
                dedup_key=f"immediate:{item_id}:0:bark:failed:{now}",
                item_id=item_id,
                channel=NotifyChannel.BARK,
                kind=NotifyKind.IMMEDIATE,
                result=NotifyResult.FAILED,
                attempts=1,
                gmt_create=now,
            )
        )
        await session.commit()
    notifier = RecordingNotifier()
    service = NotifyService(session_factory, [notifier], TZ)
    assert await service.retry_failed(owner_user.id) == 1
    assert await service.retry_failed(owner_user.id) == 0 and len(notifier.messages) == 1
