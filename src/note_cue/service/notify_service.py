"""推送编排：即时推送、改期通知、截止前提醒、每日摘要；按去重键保证幂等。"""

import logging
from collections import Counter
from collections.abc import Collection, Sequence
from datetime import timedelta
from typing import Any
from zoneinfo import ZoneInfo

from note_cue.clock import day_key, from_local, now_millis, to_local
from note_cue.consts.item_consts import ItemStatus, Urgency
from note_cue.consts.notify_consts import (
    DIGEST_MAX_ITEMS,
    MAIL_EMPTY_VALUE,
    MAIL_KIND_LABEL,
    MAIL_SUBJECT_TAG,
    MAX_ERROR_TEXT_LENGTH,
    MAX_NOTIFY_ATTEMPTS,
    NOTIFY_RETRY_WINDOW_HOURS,
    REMINDER_LEAD_HOURS,
    NotifyChannel,
    NotifyKind,
    NotifyResult,
)
from note_cue.consts.time_consts import MILLIS_PER_HOUR
from note_cue.consts.web_consts import DATETIME_DISPLAY_FORMAT
from note_cue.dao import group_dao, item_dao, notification_dao
from note_cue.dao.database import SessionFactory
from note_cue.labels import label
from note_cue.manager.notifier import Notifier, NotifyError, NotifyMessage
from note_cue.model.orm import NoticeItem, NotificationLog, RawMessage
from note_cue.service.mail_template_service import (
    MailTemplateService,
    display_time,
    item_view,
    sample_context,
    sort_sources,
    source_speakers,
)
from note_cue.service.sanitizer import mask_text

logger = logging.getLogger(__name__)

TITLE_PREFIX = {
    NotifyKind.IMMEDIATE: "【新通知】",
    NotifyKind.RESCHEDULED: "【改期】",
    NotifyKind.REMINDER: "【即将开始】",
}
DIGEST_TITLE = "【今日通知摘要】{count} 条"
DIGEST_MAIL_TITLE = "{count} 条"
URGENT_KINDS = (NotifyKind.IMMEDIATE, NotifyKind.RESCHEDULED, NotifyKind.REMINDER)
RETRIED_KINDS = (NotifyKind.IMMEDIATE, NotifyKind.RESCHEDULED)
"""只发一次的推送类型；提醒和摘要由各自的定时任务反复尝试，不需要补发。"""
MAIL_SOURCES_HEADING = "--- 来源消息（已脱敏）---"
MAIL_ANNOUNCEMENT_MARK = "群公告"
MAIL_MESSAGE_MARK = "群消息"
MAIL_ITEM_SEPARATOR = "\n\n==========\n\n"
TEST_TITLE = "测试邮件"
TEST_BODY = "这是 note-cue 看板发出的测试邮件。收到它说明 SMTP 与收件地址配置正确。"


def format_item(item: NoticeItem, tz: ZoneInfo) -> str:
    """把事务渲染为手机推送用的短正文。"""
    lines: list[str] = []
    if item.start_at is not None:
        lines.append(f"时间：{to_local(item.start_at, tz).strftime(DATETIME_DISPLAY_FORMAT)}")
    if item.deadline_at is not None:
        lines.append(f"截止：{to_local(item.deadline_at, tz).strftime(DATETIME_DISPLAY_FORMAT)}")
    if item.location:
        lines.append(f"地点：{item.location}")
    if item.action_required:
        lines.append(f"需要：{item.action_required}")
    if item.summary:
        lines.append(item.summary)
    return "\n".join(lines)


def mail_subject(kind: NotifyKind, title: str) -> str:
    """邮件主题：``[note-cue][类型] 标题``，固定前缀便于收件端按规则过滤。"""
    return f"{MAIL_SUBJECT_TAG}[{MAIL_KIND_LABEL[kind]}] {title}"


def _mail_time(millis: int | None, tz: ZoneInfo) -> str:
    shown = display_time(millis, tz)
    return shown if millis is None else f"{shown} ({tz.key})"


def format_item_mail(item: NoticeItem, kind: NotifyKind, sources: Sequence[RawMessage], tz: ZoneInfo) -> str:
    """把事务渲染为邮件正文：每行一个固定标签的字段，后附脱敏的来源消息原文。

    标签与顺序是给下游程序解析用的约定，修改时要同步 README 的「邮件对接」一节。

    Args:
        item: 事务。
        kind: 推送类型。
        sources: 来源消息，须已按 ``sort_sources`` 排序；为空则不输出来源段。
        tz: 本地时区。
    """
    fields = [
        ("类型", MAIL_KIND_LABEL[kind]),
        ("标题", item.title),
        ("类别", label(item.category)),
        ("开始", _mail_time(item.start_at, tz)),
        ("截止", _mail_time(item.deadline_at, tz)),
        ("地点", item.location or MAIL_EMPTY_VALUE),
        ("需要做", item.action_required or MAIL_EMPTY_VALUE),
        ("紧急度", label(item.urgency)),
        ("状态", label(item.status)),
        ("置信度", f"{item.confidence:.2f}"),
        ("事务编号", str(item.id)),
        ("改期次数", str(item.reschedule_count)),
        ("摘要", item.summary or MAIL_EMPTY_VALUE),
    ]
    lines = [f"{name}: {value}" for name, value in fields]
    if sources:
        lines += ["", MAIL_SOURCES_HEADING]
    speakers = source_speakers(sources)
    for source in sources:
        speaker = speakers[source.id].label
        mark = MAIL_ANNOUNCEMENT_MARK if source.is_announcement else f"{MAIL_MESSAGE_MARK} · {speaker}"
        lines += [f"[{display_time(source.sent_at, tz)}] {mark}", mask_text(source.plain_text), ""]
    return "\n".join(lines).rstrip()


class NotifyService:
    """推送服务。没有配置任何渠道时所有方法都是空操作。"""

    def __init__(
        self,
        session_factory: SessionFactory,
        notifiers: Sequence[Notifier],
        tz: ZoneInfo,
        mail_templates: MailTemplateService | None = None,
    ) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            notifiers: 已启用的推送渠道。
            tz: 本地时区。
            mail_templates: HTML 邮件渲染；None 时用默认模板。
        """
        self._session_factory = session_factory
        self._notifiers = list(notifiers)
        self._tz = tz
        self._mail_templates = mail_templates or MailTemplateService()

    def has_channel(self, channel: NotifyChannel) -> bool:
        """该渠道是否已启用。"""
        return any(notifier.channel == channel for notifier in self._notifiers)

    async def notify_item(
        self, item_id: int, kind: NotifyKind, channels: Collection[NotifyChannel] | None = None
    ) -> int:
        """推送单个事务；已忽略/已过期的事务不推送。

        Args:
            item_id: 事务 id。
            kind: 推送类型。
            channels: 只发给这些渠道；None 表示全部已启用的渠道。

        Returns:
            本次成功发送的渠道数。
        """
        async with self._session_factory() as session:
            item = await item_dao.get_item_with_sources(session, item_id)
            group_names = await group_dao.get_group_names(session)
        if item is None or item.status not in (ItemStatus.PENDING, ItemStatus.CONFIRMED):
            return 0
        sources = sort_sources([source.raw_message for source in item.sources])
        message = NotifyMessage(
            title=f"{TITLE_PREFIX[kind]}{item.title}",
            body=format_item(item, self._tz),
            kind=kind,
            is_urgent=kind in URGENT_KINDS,
            item_id=item.id,
            mail_subject=mail_subject(kind, item.title),
            mail_body=format_item_mail(item, kind, sources, self._tz),
            mail_html=await self._mail_templates.render(self._item_context(item, kind, sources, group_names)),
        )
        return await self._deliver(f"{kind}:{item.id}:{item.reschedule_count}", message, channels)

    async def send_reminders(self) -> int:
        """给 ``REMINDER_LEAD_HOURS`` 小时内开始或截止的相关事务发提醒。

        Returns:
            成功发送的推送数。
        """
        now = now_millis()
        async with self._session_factory() as session:
            items = await item_dao.list_due_soon(session, now, now + REMINDER_LEAD_HOURS * MILLIS_PER_HOUR)
        sent = 0
        for item in items:
            sent += await self.notify_item(item.id, NotifyKind.REMINDER)
        return sent

    async def retry_failed(self) -> int:
        """重发近期失败的即时 / 改期推送；同一条在同一渠道最多尝试 ``MAX_NOTIFY_ATTEMPTS`` 次。

        已成功补发过的由去重键挡住，不会重复发送。

        Returns:
            本次补发成功的推送数。
        """
        since = now_millis() - NOTIFY_RETRY_WINDOW_HOURS * MILLIS_PER_HOUR
        async with self._session_factory() as session:
            failures = await notification_dao.list_failed_since(session, since, RETRIED_KINDS)
        attempts = Counter((log.item_id, log.kind, log.channel) for log in failures)
        sent = 0
        for (item_id, kind, channel), failed_count in attempts.items():
            if item_id is None or failed_count >= MAX_NOTIFY_ATTEMPTS:
                continue
            sent += await self.notify_item(item_id, NotifyKind(kind), (NotifyChannel(channel),))
        return sent

    async def send_digest(self) -> int:
        """发送过去 24 小时新增的摘要级事务。每天每个渠道最多一次。

        Returns:
            成功发送的推送数。
        """
        now = now_millis()
        start = from_local(to_local(now, self._tz) - timedelta(days=1), self._tz)
        urgencies = (Urgency.DIGEST, Urgency.IMMEDIATE)
        async with self._session_factory() as session:
            items = await item_dao.list_created_between(session, start, now + 1, urgencies, DIGEST_MAX_ITEMS)
        if not items:
            return 0
        message = NotifyMessage(
            title=DIGEST_TITLE.format(count=len(items)),
            body="\n\n".join(f"· {item.title}\n{format_item(item, self._tz)}" for item in items),
            kind=NotifyKind.DIGEST,
            mail_subject=mail_subject(NotifyKind.DIGEST, DIGEST_MAIL_TITLE.format(count=len(items))),
            mail_body=MAIL_ITEM_SEPARATOR.join(
                format_item_mail(item, NotifyKind.DIGEST, (), self._tz) for item in items
            ),
            mail_html=await self._mail_templates.render(
                {
                    "heading": DIGEST_TITLE.format(count=len(items)),
                    "items": [
                        item_view(item, NotifyKind.DIGEST, label(item.urgency), (), {}, self._tz) for item in items
                    ],
                }
            ),
        )
        return await self._deliver(f"{NotifyKind.DIGEST}:{day_key(now, self._tz)}", message, None)

    async def preview_context(self) -> dict[str, Any]:
        """模板预览用的数据：最新一条事务（含来源与讨论），没有事务时用示例数据。"""
        async with self._session_factory() as session:
            item_id = await item_dao.get_latest_item_id(session)
            item = await item_dao.get_item_with_sources(session, item_id) if item_id is not None else None
            group_names = await group_dao.get_group_names(session)
        if item is None:
            return sample_context(self._tz)
        sources = sort_sources([source.raw_message for source in item.sources])
        return self._item_context(item, NotifyKind.IMMEDIATE, sources, group_names)

    def _item_context(
        self, item: NoticeItem, kind: NotifyKind, sources: Sequence[RawMessage], group_names: dict[int, str]
    ) -> dict[str, Any]:
        heading = MAIL_KIND_LABEL[kind]
        return {"heading": heading, "items": [item_view(item, kind, heading, sources, group_names, self._tz)]}

    async def send_test(self, channel: NotifyChannel) -> bool:
        """向指定渠道发一条测试消息，并写入推送记录。

        Returns:
            True 表示已发出；False 表示渠道未启用，或当前被关闭 / 未配置收件人。
        """
        message = NotifyMessage(
            title=TEST_TITLE,
            body=TEST_BODY,
            kind=NotifyKind.TEST,
            mail_subject=mail_subject(NotifyKind.TEST, TEST_TITLE),
            # 测试邮件用示例事务渲染 HTML，顺便检查模板在邮箱里的显示效果
            mail_html=await self._mail_templates.render(sample_context(self._tz)),
        )
        return await self._deliver(f"{NotifyKind.TEST}:{now_millis()}", message, (channel,)) > 0

    async def _deliver(self, key: str, message: NotifyMessage, channels: Collection[NotifyChannel] | None) -> int:
        sent = 0
        for notifier in self._notifiers:
            if channels is not None and notifier.channel not in channels:
                continue
            dedup_key = f"{key}:{notifier.channel}"
            async with self._session_factory() as session:
                if await notification_dao.exists(session, dedup_key):
                    continue
            result, error = NotifyResult.SENT, ""
            try:
                if not await notifier.send(message):
                    continue
                sent += 1
            except NotifyError as e:
                logger.warning(
                    "notify failed, channel=%s, kind=%s, item_id=%s: %s",
                    notifier.channel,
                    message.kind,
                    message.item_id,
                    e,
                )
                result, error = NotifyResult.FAILED, str(e)[:MAX_ERROR_TEXT_LENGTH]
            now = now_millis()
            # 失败记录使用带时间的键，不占用去重键，retry_failed 才能补发
            stored_key = dedup_key if result == NotifyResult.SENT else f"{dedup_key}:failed:{now}"
            log = NotificationLog(
                dedup_key=stored_key,
                item_id=message.item_id,
                channel=notifier.channel,
                kind=message.kind,
                result=result,
                error=error,
                gmt_create=now,
            )
            async with self._session_factory() as session:
                await notification_dao.insert_log(session, log)
                await session.commit()
        return sent
