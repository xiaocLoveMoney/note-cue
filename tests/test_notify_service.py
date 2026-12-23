from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import select

from note_cue.clock import now_millis
from note_cue.consts.item_consts import ItemStatus, Urgency
from note_cue.consts.notify_consts import NotifyChannel, NotifyKind, NotifyResult
from note_cue.consts.time_consts import MILLIS_PER_HOUR
from note_cue.manager.egress import EgressPolicy
from note_cue.manager.notifier import BarkConfig, BarkNotifier, NotifyError, NotifyMessage
from note_cue.model.orm import NoticeItem, NotificationLog
from note_cue.service.notify_service import NotifyService
from tests.test_item_service import _owner_id

TZ = ZoneInfo("Asia/Shanghai")
OWNER_ID = 1
"""不落库的渠道测试里消息所属的用户 id。"""


class RecordingNotifier:
    """记录收到的消息；可指定渠道、前几次失败、或模拟渠道被关闭。"""

    def __init__(
        self, fail_times: int = 0, channel: NotifyChannel = NotifyChannel.BARK, is_enabled: bool = True
    ) -> None:
        self.channel = channel
        self.messages: list[NotifyMessage] = []
        self.fail_times = fail_times
        self.is_enabled = is_enabled

    @property
    def sent(self) -> list[tuple[str, str, bool]]:
        return [(message.title, message.body, message.is_urgent) for message in self.messages]

    async def send(self, message: NotifyMessage) -> bool:
        if not self.is_enabled:
            return False
        if self.fail_times:
            self.fail_times -= 1
            raise NotifyError("boom")
        self.messages.append(message)
        return True


async def _item(session_factory, **overrides) -> int:
    """写入一条事务；``user_id`` 缺省挂在 owner 名下。"""
    now = now_millis()
    values = dict(
        user_id=overrides.pop("user_id", None) or await _owner_id(session_factory),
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


async def test_notify_is_idempotent_and_retries_failures(session_factory, owner_user) -> None:
    item_id = await _item(session_factory)
    notifier = RecordingNotifier(fail_times=1)
    service = NotifyService(session_factory, [notifier], TZ)
    assert await service.notify_item(owner_user.id, item_id, NotifyKind.IMMEDIATE) == 0
    assert await service.notify_item(owner_user.id, item_id, NotifyKind.IMMEDIATE) == 1
    assert await service.notify_item(owner_user.id, item_id, NotifyKind.IMMEDIATE) == 0
    title, body, is_urgent = notifier.sent[0]
    assert title == "【新通知】班会" and "地点：A301" in body and is_urgent
    async with session_factory() as session:
        logs = list(await session.scalars(select(NotificationLog)))
    # 失败后重试在同一行上累加次数，成功后改为已发送
    assert [(log.result, log.attempts) for log in logs] == [(NotifyResult.SENT, 2)]


async def test_reminder_digest_and_ignored(session_factory, owner_user) -> None:
    await _item(session_factory)
    ignored = await _item(session_factory, status=ItemStatus.IGNORED, fingerprint="g")
    notifier = RecordingNotifier()
    service = NotifyService(session_factory, [notifier], TZ)
    assert await service.send_reminders(owner_user.id) == 1
    assert await service.send_reminders(owner_user.id) == 0
    assert await service.notify_item(owner_user.id, ignored, NotifyKind.IMMEDIATE) == 0
    assert await service.send_digest(owner_user.id) == 1
    assert await service.send_digest(owner_user.id) == 0
    assert notifier.sent[-1][0] == "【今日通知摘要】1 条"


async def test_bark_payload() -> None:
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["json"] = request.read().decode()
        return httpx.Response(200, json={"code": 200})

    config: list[BarkConfig | None] = [BarkConfig("https://bark.example/", "device-key")]

    async def provider(_user_id: int) -> BarkConfig | None:
        return config[0]

    notifier = _bark(provider, handler)
    assert await notifier.send(NotifyMessage("标题", "正文", NotifyKind.IMMEDIATE, OWNER_ID, is_urgent=True)) is True
    assert captured["url"] == "https://bark.example/push"
    assert '"device_key":"device-key"' in captured["json"].replace(" ", "")
    assert "timeSensitive" in captured["json"]

    assert "device-key" not in repr(config[0])
    # 看板上清除设备 key 后跳过发送
    config[0] = None
    assert await notifier.send(NotifyMessage("t", "b", NotifyKind.DIGEST, OWNER_ID)) is False
    config[0] = BarkConfig("https://bark.example", "k")
    failing = _bark(provider, lambda _request: httpx.Response(500))
    try:
        await failing.send(NotifyMessage("t", "b", NotifyKind.DIGEST, OWNER_ID))
        raise AssertionError("expected NotifyError")
    except NotifyError:
        pass


def _bark(provider, handler) -> BarkNotifier:
    """Bark 渠道：HTTP 客户端走模拟传输层，用户都按 owner（不做内网校验）。"""
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    async def clients(_user_id: int) -> httpx.AsyncClient:
        return client

    async def is_trusted(_user_id: int) -> bool:
        return True

    return BarkNotifier(provider, clients, EgressPolicy(), is_trusted)


async def test_disabled_channel_is_skipped_without_log(session_factory, owner_user) -> None:
    item_id = await _item(session_factory)
    mail = RecordingNotifier(channel=NotifyChannel.EMAIL, is_enabled=False)
    service = NotifyService(session_factory, [mail], TZ)
    assert await service.notify_item(owner_user.id, item_id, NotifyKind.IMMEDIATE) == 0
    async with session_factory() as session:
        assert list(await session.scalars(select(NotificationLog))) == []
    # 重新打开后同一事务仍会补发
    mail.is_enabled = True
    assert await service.notify_item(owner_user.id, item_id, NotifyKind.IMMEDIATE) == 1


async def test_channel_filter_and_test_message(session_factory, owner_user) -> None:
    item_id = await _item(session_factory)
    bark, mail = RecordingNotifier(), RecordingNotifier(channel=NotifyChannel.EMAIL)
    service = NotifyService(session_factory, [bark, mail], TZ)
    assert await service.notify_item(owner_user.id, item_id, NotifyKind.IMMEDIATE, {NotifyChannel.EMAIL}) == 1
    assert bark.messages == [] and mail.messages[0].mail_subject == "【DEV】[notice·cue][新通知] 班会"
    assert mail.messages[0].item_id == item_id
    assert service.has_channel(NotifyChannel.EMAIL) and not service.has_channel(NotifyChannel.QQ)
    assert await service.send_test(owner_user.id, NotifyChannel.EMAIL) is True
    assert mail.messages[-1].kind == NotifyKind.TEST and len(bark.messages) == 0
    assert await service.send_test(owner_user.id, NotifyChannel.QQ) is False
