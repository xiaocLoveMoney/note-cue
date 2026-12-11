from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import select

from note_cue.clock import now_millis
from note_cue.consts.item_consts import ItemStatus, Urgency
from note_cue.consts.notify_consts import NotifyChannel, NotifyKind, NotifyResult
from note_cue.consts.time_consts import MILLIS_PER_HOUR
from note_cue.manager.notifier import BarkNotifier, NotifyError
from note_cue.model.orm import NoticeItem, NotificationLog
from note_cue.service.notify_service import NotifyService

TZ = ZoneInfo("Asia/Shanghai")


class RecordingNotifier:
    channel = NotifyChannel.BARK

    def __init__(self, fail_times: int = 0) -> None:
        self.sent: list[tuple[str, str, bool]] = []
        self.fail_times = fail_times

    async def send(self, title: str, body: str, is_urgent: bool) -> None:
        if self.fail_times:
            self.fail_times -= 1
            raise NotifyError("boom")
        self.sent.append((title, body, is_urgent))


async def _item(session_factory, **overrides) -> int:
    now = now_millis()
    values = dict(
        title="班会",
        category="meeting",
        urgency=Urgency.IMMEDIATE,
        fingerprint="f",
        group_id=1,
        start_at=now + 2 * MILLIS_PER_HOUR,
        location="A301",
        gmt_create=now,
        gmt_modified=now,
    )
    async with session_factory() as session:
        item = NoticeItem(**{**values, **overrides})
        session.add(item)
        await session.commit()
        return item.id


async def test_notify_is_idempotent_and_retries_failures(session_factory) -> None:
    item_id = await _item(session_factory)
    notifier = RecordingNotifier(fail_times=1)
    service = NotifyService(session_factory, [notifier], TZ)
    assert await service.notify_item(item_id, NotifyKind.IMMEDIATE) == 0
    assert await service.notify_item(item_id, NotifyKind.IMMEDIATE) == 1
    assert await service.notify_item(item_id, NotifyKind.IMMEDIATE) == 0
    title, body, is_urgent = notifier.sent[0]
    assert title == "【新通知】班会" and "地点：A301" in body and is_urgent
    async with session_factory() as session:
        results = list(await session.scalars(select(NotificationLog.result).order_by(NotificationLog.id)))
    assert results == [NotifyResult.FAILED, NotifyResult.SENT]


async def test_reminder_digest_and_ignored(session_factory) -> None:
    await _item(session_factory)
    ignored = await _item(session_factory, status=ItemStatus.IGNORED, fingerprint="g")
    notifier = RecordingNotifier()
    service = NotifyService(session_factory, [notifier], TZ)
    assert await service.send_reminders() == 1
    assert await service.send_reminders() == 0
    assert await service.notify_item(ignored, NotifyKind.IMMEDIATE) == 0
    assert await service.send_digest() == 1
    assert await service.send_digest() == 0
    assert notifier.sent[-1][0] == "【今日通知摘要】1 条"


async def test_bark_payload() -> None:
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["json"] = request.read().decode()
        return httpx.Response(200, json={"code": 200})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    notifier = BarkNotifier("https://bark.example/", "device-key", client)
    await notifier.send("标题", "正文", True)
    assert captured["url"] == "https://bark.example/push"
    assert '"device_key":"device-key"' in captured["json"].replace(" ", "")
    assert "timeSensitive" in captured["json"]

    failing = BarkNotifier(
        "https://bark.example",
        "k",
        httpx.AsyncClient(transport=httpx.MockTransport(lambda _request: httpx.Response(500))),
    )
    try:
        await failing.send("t", "b", False)
        raise AssertionError("expected NotifyError")
    except NotifyError:
        pass
