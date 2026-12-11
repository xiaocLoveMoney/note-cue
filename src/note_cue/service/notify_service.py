"""推送编排：即时推送、改期通知、截止前提醒、每日摘要；按去重键保证幂等。"""

import logging
from collections.abc import Sequence
from datetime import timedelta
from zoneinfo import ZoneInfo

from note_cue.clock import day_key, from_local, now_millis, to_local
from note_cue.consts.item_consts import ItemStatus, Urgency
from note_cue.consts.notify_consts import (
    DIGEST_MAX_ITEMS,
    MAX_ERROR_TEXT_LENGTH,
    REMINDER_LEAD_HOURS,
    NotifyKind,
    NotifyResult,
)
from note_cue.consts.time_consts import MILLIS_PER_HOUR
from note_cue.consts.web_consts import DATETIME_DISPLAY_FORMAT
from note_cue.dao import item_dao, notification_dao
from note_cue.dao.database import SessionFactory
from note_cue.manager.notifier import Notifier, NotifyError
from note_cue.model.orm import NoticeItem, NotificationLog

logger = logging.getLogger(__name__)

TITLE_PREFIX = {
    NotifyKind.IMMEDIATE: "【新通知】",
    NotifyKind.RESCHEDULED: "【改期】",
    NotifyKind.REMINDER: "【即将开始】",
}
DIGEST_TITLE = "【今日通知摘要】{count} 条"
URGENT_KINDS = (NotifyKind.IMMEDIATE, NotifyKind.RESCHEDULED, NotifyKind.REMINDER)


def format_item(item: NoticeItem, tz: ZoneInfo) -> str:
    """把事务渲染为推送正文。"""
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


class NotifyService:
    """推送服务。没有配置任何渠道时所有方法都是空操作。"""

    def __init__(self, session_factory: SessionFactory, notifiers: Sequence[Notifier], tz: ZoneInfo) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            notifiers: 已启用的推送渠道。
            tz: 本地时区。
        """
        self._session_factory = session_factory
        self._notifiers = list(notifiers)
        self._tz = tz

    async def notify_item(self, item_id: int, kind: NotifyKind) -> int:
        """推送单个事务；已忽略/已过期的事务不推送。

        Returns:
            本次成功发送的渠道数。
        """
        async with self._session_factory() as session:
            item = await item_dao.get_item(session, item_id)
        if item is None or item.status not in (ItemStatus.PENDING, ItemStatus.CONFIRMED):
            return 0
        title = f"{TITLE_PREFIX[kind]}{item.title}"
        key = f"{kind}:{item.id}:{item.reschedule_count}"
        return await self._deliver(key, title, format_item(item, self._tz), kind, item.id)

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
        body = "\n\n".join(f"· {item.title}\n{format_item(item, self._tz)}" for item in items)
        key = f"{NotifyKind.DIGEST}:{day_key(now, self._tz)}"
        return await self._deliver(key, DIGEST_TITLE.format(count=len(items)), body, NotifyKind.DIGEST, None)

    async def _deliver(self, key: str, title: str, body: str, kind: NotifyKind, item_id: int | None) -> int:
        sent = 0
        for notifier in self._notifiers:
            dedup_key = f"{key}:{notifier.channel}"
            async with self._session_factory() as session:
                if await notification_dao.exists(session, dedup_key):
                    continue
            result, error = NotifyResult.SENT, ""
            try:
                await notifier.send(title, body, kind in URGENT_KINDS)
                sent += 1
            except NotifyError as e:
                logger.warning("notify failed, channel=%s, kind=%s, item_id=%s: %s", notifier.channel, kind, item_id, e)
                result, error = NotifyResult.FAILED, str(e)[:MAX_ERROR_TEXT_LENGTH]
            now = now_millis()
            # 失败记录使用带时间的键，不占用去重键，下次还会重试
            stored_key = dedup_key if result == NotifyResult.SENT else f"{dedup_key}:failed:{now}"
            log = NotificationLog(
                dedup_key=stored_key,
                item_id=item_id,
                channel=notifier.channel,
                kind=kind,
                result=result,
                error=error,
                gmt_create=now,
            )
            async with self._session_factory() as session:
                await notification_dao.insert_log(session, log)
                await session.commit()
        return sent
