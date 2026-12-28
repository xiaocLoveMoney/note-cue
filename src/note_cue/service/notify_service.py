"""推送编排：即时推送、改期通知、截止前提醒、每日摘要；按去重键保证幂等。

每次发送前先在 notification_log 里占住去重键（``pending``），占到才发，发完写结果，
因此同一个键并发投递只会发一次；新事务与改期的推送随事务写入一起排队（outbox），
进程在发送前后退出也能由 ``retry_failed`` 补发。

按用户：公开方法第一个参数是 ``user_id``，只读写该用户的事务与推送记录，去重键在每个用户下各自唯一；
发出的 ``NotifyMessage`` 带 ``user_id``，各渠道按它取该用户的配置。
"""

import logging
from collections.abc import Awaitable, Callable, Collection, Sequence
from datetime import timedelta
from typing import Any, NamedTuple, Self
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from note_cue import PRODUCT_NAME
from note_cue.clock import day_key, format_local, from_local, is_displayable, now_millis, to_local
from note_cue.consts.app_consts import APP_ENV_LABEL, DEFAULT_APP_ENV, AppEnv
from note_cue.consts.compose_consts import ITEM_SOURCE_FIELD
from note_cue.consts.item_consts import (
    ACTIVE_STATUSES,
    LOW_CONFIDENCE_THRESHOLD,
    STUDY_ORIGINS,
    ItemStatus,
    UpsertChange,
    Urgency,
)
from note_cue.consts.notify_consts import (
    DIGEST_MAX_ITEMS,
    EVERY_ITEM_CHANNELS,
    MAIL_EMPTY_VALUE,
    MAIL_KIND_LABEL,
    MAIL_SUBJECT_TAG,
    MAX_ERROR_TEXT_LENGTH,
    MAX_NOTIFY_ATTEMPTS,
    NOTIFY_PENDING_STALE_MINUTES,
    NOTIFY_RETRY_WINDOW_HOURS,
    REMINDER_LEAD_HOURS,
    REMINDER_QUIET_AFTER_IMMEDIATE_HOURS,
    NotifyChannel,
    NotifyKind,
    NotifyResult,
    ReminderTarget,
)
from note_cue.consts.qq_consts import QQ_DEFAULT_NAME
from note_cue.consts.study_consts import BLOCKED_ACCOUNT_STATES, DIGEST_STUDY_DAYS, StudyAccountState, StudyPlatform
from note_cue.consts.time_consts import MILLIS_PER_DAY, MILLIS_PER_HOUR, MILLIS_PER_MINUTE
from note_cue.consts.web_consts import DATETIME_DISPLAY_FORMAT
from note_cue.dao import group_dao, item_dao, notification_dao, study_dao, user_qq_dao
from note_cue.dao.database import SessionFactory
from note_cue.dao.notification_dao import ClaimedLog
from note_cue.labels import label
from note_cue.manager.notifier import Notifier, NotifyError, NotifyMessage
from note_cue.model.orm import NoticeItem, NotificationLog, RawMessage, StudyTask
from note_cue.model.schemas import to_single_line
from note_cue.service.mail_template_service import (
    MAIL_ENV_FIELD,
    STUDY_FOOTER,
    MailTemplateService,
    display_time,
    env_banner_text,
    item_source,
    item_view,
    mail_context,
    mail_field,
    masked_field,
    sample_context,
    sort_sources,
    source_speakers,
    study_footer,
)
from note_cue.service.sanitizer import mask_id, mask_text
from note_cue.service.study_notice import StudyNotice, account_notice, recent_notice, summary_notice

logger = logging.getLogger(__name__)

TITLE_PREFIX = {
    NotifyKind.IMMEDIATE: "【新通知】",
    NotifyKind.RESCHEDULED: "【改期】",
    NotifyKind.REMINDER: "【即将开始】",
    NotifyKind.RETURNED: "【退回重做】",
}
DIGEST_TITLE = "【今日通知摘要】{counts}"
DIGEST_COUNT = "{count} 条"
DIGEST_COUNT_SEPARATOR = "，"
"""标题里新事务的条数与近期作业的份数之间；只有其中一种时不出现。"""
DIGEST_TRUNCATED_SUFFIX = "（列出最新 {shown} 条）"
"""摘要超过 ``DIGEST_MAX_ITEMS`` 条时接在标题后面，标题里的条数仍是真实总数。"""
URGENT_KINDS = (NotifyKind.IMMEDIATE, NotifyKind.RESCHEDULED, NotifyKind.REMINDER, NotifyKind.RETURNED)
STUDY_EVENT_KINDS = (NotifyKind.STUDY_SUMMARY, NotifyKind.STUDY_ACCOUNT)
"""属于一个平台而不是一条事务的推送，去重键见 ``StudyEvent``。"""
RETRIED_KINDS = (
    NotifyKind.IMMEDIATE,
    NotifyKind.RESCHEDULED,
    NotifyKind.RETURNED,
    NotifyKind.DIGEST,
    *STUDY_EVENT_KINDS,
)
"""由 ``retry_failed`` 补发的推送类型；提醒由提醒扫描自己在次数上限内重试。"""
MAIL_SOURCES_HEADING = "--- 来源消息（已脱敏）---"
MAIL_SOURCE_LINE_PREFIX = "> "
"""来源原文每行的固定前缀：原文是群成员写的，加前缀后伪造不出「标签: 值」字段行或事务分隔符。"""
MAIL_ANNOUNCEMENT_MARK = "群公告"
MAIL_MESSAGE_MARK = "群消息"
MAIL_ITEM_SEPARATOR = "\n\n==========\n\n"
TEST_TITLE = "测试邮件"
MAIL_SUBJECT_ENV_FORMAT = "【{label}】"
MAIL_TEXT_ENV_FORMAT = "【{banner}】"
TEST_BODY = f"这是 {PRODUCT_NAME} 看板发出的测试邮件。收到它说明 SMTP 与收件地址配置正确。"
PUSH_EMPTY_TIME = "—"
"""手机推送里时间异常（超出可显示范围）时的占位。"""
CHANNEL_SKIPPED_ERROR = "渠道已关闭或未配置收件人"
INTERRUPTED_ERROR = "多次发送中途被打断"
LEGACY_FAILED_KEY_INFIX = ":failed:"
"""旧版本的失败记录把去重键写成 ``<键>:failed:<时间>``，补发时据此认出它们。"""
LEGACY_REMINDER_KEY_FORMAT = "reminder:{item_id}:{reschedule_count}:{channel}"
"""旧版本的提醒去重键（不区分开始 / 截止）：已用这个键发过的事务不再提醒，避免升级后重复。"""

QQ_SOURCE_LABEL = "来源 QQ"
QQ_SOURCE_SEPARATOR = "、"
QQ_SOURCE_MASKED_FORMAT = "{name}（{masked}）"
MIN_LABELED_ACCOUNTS = 2
"""账号登录过至少这么多个 QQ 时，推送才标明来源；只有一个时内容不变。"""

STUDY_EVENT_KEY_PREFIX_FORMAT = "{kind}:{platform}:"
KEY_SEPARATOR = ":"

MessageBuilder = Callable[[], Awaitable[NotifyMessage]]


class StudyEvent(NamedTuple):
    """一次作业汇总或账号提醒；去重键为 ``<类型>:<平台>:<时间戳>``，后面再接渠道。"""

    kind: NotifyKind
    platform: StudyPlatform
    stamp: int

    @classmethod
    def from_log(cls, log: NotificationLog) -> Self:
        """从推送记录的去重键还原。"""
        kind, platform, stamp, _ = log.dedup_key.split(KEY_SEPARATOR)
        return cls(NotifyKind(kind), StudyPlatform(platform), int(stamp))

    @property
    def key(self) -> str:
        """不含渠道的去重键。"""
        return f"{_study_key_prefix(self.kind, self.platform)}{self.stamp}"


def format_item(item: NoticeItem, tz: ZoneInfo, qq_sources: str = "") -> str:
    """把事务渲染为手机推送用的短正文（ICS 日程的说明也用它）；超出可显示范围的时间显示占位符。

    不是群消息来的事务最后一行写明来源，如「来源：手动新建」「来源：学习通」。

    Args:
        qq_sources: 来自哪些 QQ 的说明，放在最后一行；空串不输出。
    """
    lines: list[str] = []
    if item.start_at is not None:
        lines.append(f"时间：{format_local(item.start_at, tz, DATETIME_DISPLAY_FORMAT, PUSH_EMPTY_TIME)}")
    if item.deadline_at is not None:
        lines.append(f"截止：{format_local(item.deadline_at, tz, DATETIME_DISPLAY_FORMAT, PUSH_EMPTY_TIME)}")
    if item.location:
        lines.append(f"地点：{item.location}")
    if item.action_required:
        lines.append(f"需要：{item.action_required}")
    if item.summary:
        lines.append(item.summary)
    if qq_sources:
        lines.append(f"{QQ_SOURCE_LABEL}：{qq_sources}")
    source = item_source(item)
    if source:
        lines.append(f"{ITEM_SOURCE_FIELD}：{source}")
    return "\n".join(lines)


def mail_subject(kind: NotifyKind, title: str, env: AppEnv = DEFAULT_APP_ENV) -> str:
    """邮件主题：``【环境】[notice·cue][类型] 标题``，固定前缀便于收件端按规则过滤。

    环境标记放在最前面，醒目；主题超长被截断时只会截掉标题尾部。

    Args:
        kind: 推送类型。
        title: 标题。
        env: 运行环境，显示为 DEV / PROD。
    """
    env_mark = MAIL_SUBJECT_ENV_FORMAT.format(label=APP_ENV_LABEL[env])
    return f"{env_mark}{MAIL_SUBJECT_TAG}[{MAIL_KIND_LABEL[kind]}] {title}"


def with_env_heading(body: str, env: AppEnv) -> str:
    """纯文本邮件正文：首行单独写环境标记（如 ``【DEV · 开发环境】``），空一行后接原有内容。"""
    return "\n".join((MAIL_TEXT_ENV_FORMAT.format(banner=env_banner_text(env)), "", body))


def _mail_time(millis: int | None, tz: ZoneInfo) -> str:
    if millis is None or not is_displayable(millis):
        return MAIL_EMPTY_VALUE
    return f"{display_time(millis, tz)} ({tz.key})"


def _quote_source(text: str) -> list[str]:
    """来源原文逐行加固定前缀（见 ``MAIL_SOURCE_LINE_PREFIX``）。"""
    return [f"{MAIL_SOURCE_LINE_PREFIX}{line}" for line in mask_text(text).splitlines() or [""]]


def format_item_mail(
    item: NoticeItem,
    kind: NotifyKind,
    sources: Sequence[RawMessage],
    tz: ZoneInfo,
    env: AppEnv = DEFAULT_APP_ENV,
    qq_sources: str = "",
) -> str:
    """把事务渲染为邮件正文：每行一个固定标签的字段，后附脱敏的来源消息原文。

    标签与顺序是给下游程序解析用的约定，修改时要同步 README 的「邮件对接」一节。
    字段值一律单行，模型输出的字段经过脱敏；来源原文每行以 ``MAIL_SOURCE_LINE_PREFIX`` 开头。
    不是群消息来的事务没有来源段，最后多一个字段「来源」，值为「手动新建」「学习通」或「U校园」。

    Args:
        item: 事务。
        kind: 推送类型。
        sources: 来源消息，须已按 ``sort_sources`` 排序；为空则不输出来源段。
        tz: 本地时区。
        env: 运行环境，作为第一个字段「环境」输出。
        qq_sources: 来自哪些 QQ，作为最后一个字段「来源 QQ」输出；空串（只有一个 QQ）时没有这个字段。
    """
    fields = [
        (MAIL_ENV_FIELD, APP_ENV_LABEL[env]),
        ("类型", MAIL_KIND_LABEL[kind]),
        ("标题", masked_field(item.title)),
        ("类别", label(item.category)),
        ("开始", _mail_time(item.start_at, tz)),
        ("截止", _mail_time(item.deadline_at, tz)),
        ("地点", masked_field(item.location)),
        ("需要做", masked_field(item.action_required)),
        ("紧急度", label(item.urgency)),
        ("状态", label(item.status)),
        ("置信度", f"{item.confidence:.2f}"),
        ("事务编号", str(item.id)),
        ("改期次数", str(item.reschedule_count)),
        ("摘要", masked_field(item.summary)),
    ]
    if qq_sources:
        fields.append((QQ_SOURCE_LABEL, qq_sources))
    source_name = item_source(item)
    if source_name:
        fields.append((ITEM_SOURCE_FIELD, source_name))
    lines = [mail_field(name, value) for name, value in fields]
    if sources:
        lines += ["", MAIL_SOURCES_HEADING]
    speakers = source_speakers(sources)
    for source in sources:
        speaker = speakers[source.id].label
        mark = MAIL_ANNOUNCEMENT_MARK if source.is_announcement else f"{MAIL_MESSAGE_MARK} · {speaker}"
        lines += [to_single_line(f"[{display_time(source.sent_at, tz)}] {mark}"), *_quote_source(source.plain_text), ""]
    return "\n".join(lines).rstrip()


def _with_qq_sources(view: dict[str, Any], qq_sources: str) -> dict[str, Any]:
    """给邮件模板的事务视图加上来源 QQ：默认模板逐行输出 ``fields``，自定义模板也可用 ``qq_sources``。"""
    fields = [*view["fields"], (QQ_SOURCE_LABEL, qq_sources)] if qq_sources else view["fields"]
    return {**view, "fields": fields, "qq_sources": qq_sources}


async def _load_qq_sources(session: AsyncSession, user_id: int, item_ids: Collection[int]) -> dict[int, str]:
    """事务 id → 来源 QQ 的说明，如「社团号、QQ 2（*0002）」；账号只登录过一个 QQ 时为空。

    号码只出脱敏后的，写了备注名的只出备注名。
    """
    accounts = await user_qq_dao.list_accounts(session, user_id)
    if len(accounts) < MIN_LABELED_ACCOUNTS:
        return {}
    names: dict[int, str] = {}
    for account in accounts:
        name = account.label or QQ_DEFAULT_NAME.format(seq=account.seq)
        if account.label is None and account.self_id is not None:
            name = QQ_SOURCE_MASKED_FORMAT.format(name=name, masked=mask_id(account.self_id))
        names[account.seq] = name
    seqs_by_item = await item_dao.map_item_qq_seqs(session, user_id, item_ids)
    return {
        item_id: QQ_SOURCE_SEPARATOR.join(names[seq] for seq in seqs if seq in names)
        for item_id, seqs in seqs_by_item.items()
    }


async def _without_ignored(session: AsyncSession, user_id: int, tasks: Sequence[StudyTask]) -> list[StudyTask]:
    """去掉用户已经忽略了对应事务的作业：忽略过的不再出现在汇总与摘要里。"""
    item_ids = [task.item_id for task in tasks if task.item_id is not None]
    ignored = await study_dao.list_item_ids_in_status(session, user_id, item_ids, ItemStatus.IGNORED)
    return [task for task in tasks if task.item_id not in ignored]


async def _current_key(session: AsyncSession, user_id: int, kind: NotifyKind, item: NoticeItem) -> str | None:
    """事务这类推送现在的去重键（不含渠道）；作业已不在（如平台已解绑）的退回推送返回 None。"""
    if kind != NotifyKind.RETURNED:
        return _item_key(kind, item)
    task = await study_dao.get_task_by_item(session, user_id, item.id)
    return _returned_key(item, task.return_count) if task is not None else None


class NotifyService:
    """推送服务（单例）。没有配置任何渠道时所有方法都是空操作。"""

    def __init__(
        self,
        session_factory: SessionFactory,
        notifiers: Sequence[Notifier],
        tz: ZoneInfo,
        mail_templates: MailTemplateService | None = None,
        env: AppEnv = DEFAULT_APP_ENV,
    ) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            notifiers: 已启用的推送渠道。
            tz: 本地时区。
            mail_templates: HTML 邮件渲染；None 时用默认模板。
            env: 运行环境，只体现在邮件的主题与正文里，其他渠道不受影响。
        """
        self._session_factory = session_factory
        self._notifiers = list(notifiers)
        self._tz = tz
        self._mail_templates = mail_templates or MailTemplateService()
        self._env = env

    @property
    def mail_templates(self) -> MailTemplateService:
        """HTML 邮件渲染；设置页的预览与保存校验也用它，与真实发信共用渲染名额。"""
        return self._mail_templates

    def has_channel(self, channel: NotifyChannel) -> bool:
        """该渠道是否已启用。"""
        return any(notifier.channel == channel for notifier in self._notifiers)

    @staticmethod
    def plan_item_change(
        item: NoticeItem | None, change: UpsertChange
    ) -> tuple[NotifyKind, Collection[NotifyChannel] | None] | None:
        """事务写入后要发的推送：类型与渠道（None 表示全部渠道）；不需要推送时返回 None。

        改期发给全部渠道；新事务紧急的发给全部渠道，非紧急但模型有把握的只发给邮件这类「全量」渠道；
        模型没判出来的降级事务留给每日摘要，不即时打扰。
        """
        if item is None or item.status not in ACTIVE_STATUSES:
            return None
        if change == UpsertChange.RESCHEDULED:
            return NotifyKind.RESCHEDULED, None
        if change != UpsertChange.CREATED:
            return None
        if item.urgency == Urgency.IMMEDIATE:
            return NotifyKind.IMMEDIATE, None
        is_trusted = item.urgency == Urgency.DIGEST and item.confidence >= LOW_CONFIDENCE_THRESHOLD
        return (NotifyKind.IMMEDIATE, EVERY_ITEM_CHANNELS) if is_trusted else None

    async def enqueue_item_change(
        self, user_id: int, session: AsyncSession, item: NoticeItem | None, change: UpsertChange
    ) -> None:
        """把事务写入引起的推送排进队列（outbox），与事务写入在同一个数据库事务里提交；调用方负责提交。

        提交后调用 ``deliver_queued`` 立即发送；进程在那之前退出的，由 ``retry_failed`` 补发。

        Raises:
            DAOError: 写入失败。
        """
        plan = self.plan_item_change(item, change)
        if item is None or plan is None:
            return
        kind, channels = plan
        await self._enqueue(session, user_id, kind, _item_key(kind, item), item.id, channels)

    async def enqueue_returned(self, user_id: int, session: AsyncSession, item: NoticeItem, return_count: int) -> None:
        """把「退回重做」推送排进队列（outbox），发给全部渠道；调用方负责提交，提交后调用 ``deliver_queued``。

        Args:
            item: 已恢复为活跃状态的事务，须已有 id。
            return_count: 这份作业第几次被退回，进去重键。

        Raises:
            DAOError: 写入失败。
        """
        if item.status not in ACTIVE_STATUSES:
            return
        await self._enqueue(session, user_id, NotifyKind.RETURNED, _returned_key(item, return_count), item.id, None)

    async def enqueue_study_event(
        self, user_id: int, session: AsyncSession, kind: NotifyKind, platform: StudyPlatform, stamp: int
    ) -> None:
        """把「作业汇总」或「平台账号」推送排进队列（outbox）；调用方负责提交，提交后调用 ``deliver_study_events``。

        Args:
            kind: 只能是 ``STUDY_SUMMARY`` 或 ``STUDY_ACCOUNT``。
            stamp: 进去重键的毫秒时间戳：汇总用本次同步时刻，账号提醒用 ``StudyAccount.state_changed_at``。

        Raises:
            ValueError: ``kind`` 不是上面两种。
            DAOError: 写入失败。
        """
        if kind not in STUDY_EVENT_KINDS:
            raise ValueError(f"not a study event: {kind}")
        await self._enqueue(session, user_id, kind, StudyEvent(kind, platform, stamp).key, None, None)

    async def deliver_study_events(self, user_id: int, platform: StudyPlatform) -> int:
        """发送该用户这个平台排队中的作业汇总与账号提醒；已经不需要的直接撤销。

        Returns:
            成功发送的渠道数。

        Raises:
            DAOError: 数据库读写失败。
        """
        async with self._session_factory() as session:
            queued = await notification_dao.list_queued_by_kind(session, user_id, STUDY_EVENT_KINDS)
        logs_by_event: dict[StudyEvent, list[NotificationLog]] = {}
        for log in queued:
            event = StudyEvent.from_log(log)
            if event.platform == platform:
                logs_by_event.setdefault(event, []).append(log)
        sent = 0
        for event, logs in logs_by_event.items():
            sent += await self._push_study_event(user_id, event, logs)
        return sent

    async def deliver_queued(self, user_id: int, item_id: int) -> int:
        """发送该用户某事务排队中的推送。

        Returns:
            成功发送的渠道数。

        Raises:
            DAOError: 数据库读写失败。
        """
        async with self._session_factory() as session:
            queued = await notification_dao.list_queued_for_item(session, user_id, item_id)
        channels_by_kind: dict[NotifyKind, set[NotifyChannel]] = {}
        for log in queued:
            channels_by_kind.setdefault(NotifyKind(log.kind), set()).add(NotifyChannel(log.channel))
        sent = 0
        for kind, channels in channels_by_kind.items():
            sent += await self.notify_item(user_id, item_id, kind, channels)
        return sent

    async def notify_item(
        self, user_id: int, item_id: int, kind: NotifyKind, channels: Collection[NotifyChannel] | None = None
    ) -> int:
        """推送该用户的单个事务；已忽略/已过期/已完成的事务、别人的事务不推送。

        Args:
            user_id: 事务所属用户。
            item_id: 事务 id。
            kind: 推送类型。
            channels: 只发给这些渠道；None 表示全部已启用的渠道。

        Returns:
            本次成功发送的渠道数。

        Raises:
            DAOError: 数据库读写失败。
        """
        async with self._session_factory() as session:
            item = await item_dao.get_item_with_sources(session, user_id, item_id)
            group_names = await group_dao.get_group_names(session, user_id)
            if item is None or item.status not in ACTIVE_STATUSES:
                return 0
            qq_sources = await _load_qq_sources(session, user_id, (item_id,))
            key = await _current_key(session, user_id, kind, item)
        if key is None:
            return 0
        return await self._notify_loaded(user_id, item, kind, key, channels, group_names, qq_sources.get(item_id, ""))

    async def send_reminders(self, user_id: int) -> int:
        """给该用户 ``REMINDER_LEAD_HOURS`` 小时内开始或截止的相关事务发提醒。

        开始与截止分别提醒一次（去重键带上时间点），改期后按新时间再提醒；
        某渠道 ``REMINDER_QUIET_AFTER_IMMEDIATE_HOURS`` 内刚发过它的即时推送，或刚发过列有它的作业汇总时，先不提醒。
        失败的提醒在之后的扫描里重试，与其他推送共用 ``MAX_NOTIFY_ATTEMPTS`` 上限。

        Returns:
            成功发送的推送数。

        Raises:
            DAOError: 数据库读写失败。
        """
        now = now_millis()
        until = now + REMINDER_LEAD_HOURS * MILLIS_PER_HOUR
        async with self._session_factory() as session:
            items = await item_dao.list_due_soon(session, user_id, now, until)
        sent = 0
        for item in items:
            for target, moment in ((ReminderTarget.START, item.start_at), (ReminderTarget.DEADLINE, item.deadline_at)):
                if moment is not None and now <= moment < until:
                    sent += await self._remind(user_id, item.id, target, moment, now)
        return sent

    async def retry_failed(self, user_id: int) -> int:
        """补发该用户的：近期失败的即时 / 改期 / 退回推送、作业汇总、账号提醒与当天的每日摘要，以及被打断的推送。

        同一个去重键最多尝试 ``MAX_NOTIFY_ATTEMPTS`` 次；已成功的由去重键挡住，不会重复发送。
        排队后事务又改期了的、已忽略 / 过期 / 完成的，不再补发；汇总与账号提醒按现在的内容重写，
        平台已解绑、账号已恢复或没有未交作业时撤销。

        Returns:
            本次补发成功的推送数。

        Raises:
            DAOError: 数据库读写失败。
        """
        now = now_millis()
        async with self._session_factory() as session:
            logs = await notification_dao.list_retryable(
                session,
                user_id,
                RETRIED_KINDS,
                failed_since=now - NOTIFY_RETRY_WINDOW_HOURS * MILLIS_PER_HOUR,
                stale_before=_stale_before(now),
                max_attempts=MAX_NOTIFY_ATTEMPTS,
            )
        sent = 0
        digest_channels: set[NotifyChannel] = set()
        for log in logs:
            if log.result == NotifyResult.PENDING and log.attempts >= MAX_NOTIFY_ATTEMPTS:
                await self._finish(user_id, log.id, NotifyResult.FAILED, INTERRUPTED_ERROR)
                continue
            if log.kind in STUDY_EVENT_KINDS:
                sent += await self._push_study_event(user_id, StudyEvent.from_log(log), (log,))
                continue
            if log.kind != NotifyKind.DIGEST:
                sent += await self._retry_item_push(user_id, log)
                continue
            if log.dedup_key == _channel_key(self._digest_key(now), log.channel):
                digest_channels.add(NotifyChannel(log.channel))
            elif log.result == NotifyResult.PENDING:
                await self._remove(user_id, log.id)
        if digest_channels:
            sent += await self.send_digest(user_id, digest_channels)
        return sent

    async def send_digest(self, user_id: int, channels: Collection[NotifyChannel] | None = None) -> int:
        """给该用户发送过去 24 小时新增的摘要级事务，后接一段近期截止、还没交的作业。每天每个渠道最多成功一次。

        两部分都没有时不发；同一份作业已经列在新增事务里的，后一段不再列。
        每部分超过 ``DIGEST_MAX_ITEMS`` 条时只列一部分，标题里写真实总数。

        Args:
            channels: 只发给这些渠道（补发时用）；None 表示全部已启用的渠道。

        Returns:
            成功发送的推送数。

        Raises:
            DAOError: 数据库读写失败。
        """
        now = now_millis()
        start = from_local(to_local(now, self._tz) - timedelta(days=1), self._tz)
        urgencies = (Urgency.DIGEST, Urgency.IMMEDIATE)
        async with self._session_factory() as session:
            total = await item_dao.count_created_between(session, user_id, start, now + 1, urgencies)
            items = await item_dao.list_latest_created_between(
                session, user_id, start, now + 1, urgencies, DIGEST_MAX_ITEMS
            )
            qq_sources = await _load_qq_sources(session, user_id, [item.id for item in items])
            due = await study_dao.list_due_open(session, user_id, now, now + DIGEST_STUDY_DAYS * MILLIS_PER_DAY)
            listed_ids = {item.id for item in items}
            tasks = await _without_ignored(session, user_id, [task for task in due if task.item_id not in listed_ids])
        if not items and not tasks:
            return 0

        async def build() -> NotifyMessage:
            return await self._digest_message(user_id, items, total, tasks, qq_sources)

        return await self._deliver(user_id, self._digest_key(now), NotifyKind.DIGEST, None, build, channels)

    async def _digest_message(
        self,
        user_id: int,
        items: Sequence[NoticeItem],
        total: int,
        tasks: Sequence[StudyTask],
        qq_sources: dict[int, str],
    ) -> NotifyMessage:
        """每日摘要的内容：先是新增的事务，再是近期作业；没有的那部分不出现，也不进标题。"""
        kind = NotifyKind.DIGEST
        counts: list[str] = []
        if items:
            suffix = DIGEST_TRUNCATED_SUFFIX.format(shown=len(items)) if total > len(items) else ""
            counts.append(DIGEST_COUNT.format(count=total) + suffix)
        bodies = [f"· {item.title}\n{format_item(item, self._tz, qq_sources.get(item.id, ''))}" for item in items]
        mail_bodies = [
            format_item_mail(item, kind, (), self._tz, self._env, qq_sources.get(item.id, "")) for item in items
        ]
        views = [
            _with_qq_sources(item_view(item, kind, label(item.urgency), (), {}, self._tz), qq_sources.get(item.id, ""))
            for item in items
        ]
        if tasks:
            recent = recent_notice(tasks, self._tz)
            counts.append(recent.title)
            bodies.append(recent.body)
            mail_bodies.append(recent.mail_body)
            views.append(recent.mail_view)
        counts_text = DIGEST_COUNT_SEPARATOR.join(counts)
        title = DIGEST_TITLE.format(counts=counts_text)
        return NotifyMessage(
            title=title,
            body="\n\n".join(bodies),
            kind=kind,
            user_id=user_id,
            mail_subject=mail_subject(kind, counts_text, self._env),
            mail_body=with_env_heading(MAIL_ITEM_SEPARATOR.join(mail_bodies), self._env),
            mail_html=await self._mail_templates.render(
                user_id, mail_context(title, views, self._env, study_footer(items))
            ),
        )

    async def preview_context(self, user_id: int) -> dict[str, Any]:
        """该用户模板预览用的数据：最新一条事务（含来源与讨论），没有事务时用示例数据。"""
        async with self._session_factory() as session:
            item_id = await item_dao.get_latest_item_id(session, user_id)
            item = await item_dao.get_item_with_sources(session, user_id, item_id) if item_id is not None else None
            group_names = await group_dao.get_group_names(session, user_id)
            qq_sources = await _load_qq_sources(session, user_id, () if item is None else (item.id,))
        if item is None:
            return sample_context(self._tz, self._env)
        sources = sort_sources([source.raw_message for source in item.sources])
        return self._item_context(item, NotifyKind.IMMEDIATE, sources, group_names, qq_sources.get(item.id, ""))

    def _item_context(
        self,
        item: NoticeItem,
        kind: NotifyKind,
        sources: Sequence[RawMessage],
        group_names: dict[int, str],
        qq_sources: str,
    ) -> dict[str, Any]:
        heading = MAIL_KIND_LABEL[kind]
        view = _with_qq_sources(item_view(item, kind, heading, sources, group_names, self._tz), qq_sources)
        return mail_context(heading, [view], self._env, study_footer((item,)))

    async def send_test(self, user_id: int, channel: NotifyChannel) -> bool:
        """以该用户的配置向指定渠道发一条测试消息，并写入该用户的推送记录。

        Returns:
            True 表示已发出；False 表示渠道未启用，或当前被关闭 / 未配置收件人。
        """

        async def build() -> NotifyMessage:
            return NotifyMessage(
                title=TEST_TITLE,
                body=TEST_BODY,
                kind=NotifyKind.TEST,
                user_id=user_id,
                mail_subject=mail_subject(NotifyKind.TEST, TEST_TITLE, self._env),
                mail_body=with_env_heading(
                    "\n".join((mail_field(MAIL_ENV_FIELD, APP_ENV_LABEL[self._env]), "", TEST_BODY)), self._env
                ),
                # 测试邮件用示例事务渲染 HTML，顺便检查模板在邮箱里的显示效果
                mail_html=await self._mail_templates.render(user_id, sample_context(self._tz, self._env)),
            )

        key = f"{NotifyKind.TEST}:{now_millis()}"
        return await self._deliver(user_id, key, NotifyKind.TEST, None, build, (channel,)) > 0

    def _digest_key(self, now: int) -> str:
        return f"{NotifyKind.DIGEST}:{day_key(now, self._tz)}"

    def _targets(self, channels: Collection[NotifyChannel] | None) -> list[Notifier]:
        return [notifier for notifier in self._notifiers if channels is None or notifier.channel in channels]

    async def _enqueue(
        self,
        session: AsyncSession,
        user_id: int,
        kind: NotifyKind,
        key: str,
        item_id: int | None,
        channels: Collection[NotifyChannel] | None,
    ) -> None:
        """每个目标渠道排队一条；去重键已存在的跳过。调用方负责提交。"""
        now = now_millis()
        for notifier in self._targets(channels):
            log = NotificationLog(
                user_id=user_id,
                dedup_key=_channel_key(key, notifier.channel),
                item_id=item_id,
                channel=notifier.channel,
                kind=kind,
                gmt_create=now,
            )
            await notification_dao.enqueue(session, log)

    async def _push_study_event(self, user_id: int, event: StudyEvent, logs: Sequence[NotificationLog]) -> int:
        """发送一次作业汇总或账号提醒，正文按现在的内容写；已经不需要时，排队中的记录直接删掉。"""
        notice = await self._load_study_notice(user_id, event)
        if notice is None:
            for log in logs:
                if log.result == NotifyResult.PENDING:
                    await self._remove(user_id, log.id)
            return 0

        async def build() -> NotifyMessage:
            return NotifyMessage(
                title=notice.title,
                body=notice.body,
                kind=event.kind,
                user_id=user_id,
                mail_subject=mail_subject(event.kind, notice.mail_title, self._env),
                mail_body=with_env_heading(notice.mail_body, self._env),
                mail_html=await self._mail_templates.render(
                    user_id, mail_context(MAIL_KIND_LABEL[event.kind], [notice.mail_view], self._env, STUDY_FOOTER)
                ),
            )

        channels = {NotifyChannel(log.channel) for log in logs}
        return await self._deliver(user_id, event.key, event.kind, None, build, channels)

    async def _load_study_notice(self, user_id: int, event: StudyEvent) -> StudyNotice | None:
        """按数据库现在的内容写正文；平台已解绑或重新绑定过、账号状态已变、没有未交作业时返回 None。"""
        async with self._session_factory() as session:
            account = await study_dao.get_account(session, user_id, event.platform)
            if account is None or event.stamp < account.gmt_create:
                return None
            if event.kind == NotifyKind.STUDY_ACCOUNT:
                state = StudyAccountState(account.state)
                is_current = state in BLOCKED_ACCOUNT_STATES and account.state_changed_at == event.stamp
                return account_notice(event.platform, state, self._env) if is_current else None
            upcoming = await study_dao.list_open_upcoming(session, user_id, event.platform, now_millis())
            tasks = await _without_ignored(session, user_id, upcoming)
        return summary_notice(event.platform, tasks, self._tz, self._env) if tasks else None

    async def _remind(self, user_id: int, item_id: int, target: ReminderTarget, moment: int, now: int) -> int:
        """发一次提醒；跳过刚发过即时推送或作业汇总的渠道，和旧版本已提醒过的渠道。"""
        quiet_since = now - REMINDER_QUIET_AFTER_IMMEDIATE_HOURS * MILLIS_PER_HOUR
        async with self._session_factory() as session:
            item = await item_dao.get_item_with_sources(session, user_id, item_id)
            group_names = await group_dao.get_group_names(session, user_id)
            if item is None or item.status not in ACTIVE_STATUSES:
                return 0
            qq_sources = await _load_qq_sources(session, user_id, (item_id,))
            channels = [
                notifier.channel
                for notifier in self._notifiers
                if not await self._is_reminder_quiet(session, user_id, item, notifier.channel, quiet_since)
            ]
        if not channels:
            return 0
        key = f"{NotifyKind.REMINDER}:{item.id}:{target}:{moment}"
        sources_text = qq_sources.get(item_id, "")
        return await self._notify_loaded(user_id, item, NotifyKind.REMINDER, key, channels, group_names, sources_text)

    @staticmethod
    async def _is_reminder_quiet(
        session: AsyncSession, user_id: int, item: NoticeItem, channel: NotifyChannel, quiet_since: int
    ) -> bool:
        legacy_key = LEGACY_REMINDER_KEY_FORMAT.format(
            item_id=item.id, reschedule_count=item.reschedule_count, channel=channel
        )
        if await notification_dao.exists_sent(session, user_id, legacy_key):
            return True
        if await notification_dao.has_sent_since(session, user_id, item.id, NotifyKind.IMMEDIATE, channel, quiet_since):
            return True
        if item.origin not in STUDY_ORIGINS:
            return False
        # 汇总发出之后才出现的作业不在那条汇总里，照常提醒
        prefix = _study_key_prefix(NotifyKind.STUDY_SUMMARY, StudyPlatform(item.origin))
        summary_sent_at = await notification_dao.get_latest_sent_at(session, user_id, prefix, channel, quiet_since)
        return summary_sent_at is not None and item.gmt_create <= summary_sent_at

    async def _retry_item_push(self, user_id: int, log: NotificationLog) -> int:
        """补发一条即时 / 改期 / 退回推送；事务已不需要这条推送时，排队中的记录直接删掉。"""
        kind, channel = NotifyKind(log.kind), NotifyChannel(log.channel)
        async with self._session_factory() as session:
            item = await item_dao.get_item(session, user_id, log.item_id) if log.item_id is not None else None
            key = await _current_key(session, user_id, kind, item) if item is not None else None
        expected = _channel_key(key, channel) if key is not None else ""
        is_current = (
            item is not None
            and key is not None
            and item.status in ACTIVE_STATUSES
            and (log.dedup_key == expected or log.dedup_key.startswith(expected + LEGACY_FAILED_KEY_INFIX))
        )
        if not is_current:
            if log.result == NotifyResult.PENDING:
                await self._remove(user_id, log.id)
            return 0
        return await self.notify_item(user_id, item.id, kind, (channel,))

    async def _notify_loaded(
        self,
        user_id: int,
        item: NoticeItem,
        kind: NotifyKind,
        key: str,
        channels: Collection[NotifyChannel] | None,
        group_names: dict[int, str],
        qq_sources: str,
    ) -> int:
        async def build() -> NotifyMessage:
            sources = sort_sources([source.raw_message for source in item.sources])
            return NotifyMessage(
                title=f"{TITLE_PREFIX[kind]}{item.title}",
                body=format_item(item, self._tz, qq_sources),
                kind=kind,
                user_id=user_id,
                is_urgent=kind in URGENT_KINDS,
                item_id=item.id,
                mail_subject=mail_subject(kind, item.title, self._env),
                mail_body=with_env_heading(
                    format_item_mail(item, kind, sources, self._tz, self._env, qq_sources), self._env
                ),
                mail_html=await self._mail_templates.render(
                    user_id, self._item_context(item, kind, sources, group_names, qq_sources)
                ),
            )

        return await self._deliver(user_id, key, kind, item.id, build, channels)

    async def _deliver(
        self,
        user_id: int,
        key: str,
        kind: NotifyKind,
        item_id: int | None,
        build: MessageBuilder,
        channels: Collection[NotifyChannel] | None,
    ) -> int:
        """先逐个渠道占住去重键，占到了再生成消息并发送；单个渠道或生成消息出错都记成失败，不向外抛。

        Raises:
            DAOError: 数据库读写失败。
        """
        claims: list[tuple[Notifier, ClaimedLog]] = []
        for notifier in self._targets(channels):
            claimed = await self._claim(user_id, _channel_key(key, notifier.channel), kind, item_id, notifier.channel)
            if claimed is not None:
                claims.append((notifier, claimed))
        if not claims:
            return 0
        try:
            message = await build()
        except Exception as e:  # 模板、时间换算等任何意外都要留下失败记录交给补发，不能让推送凭空消失
            logger.error(
                "notify message build failed, kind=%s, item_id=%s, error_type=%s", kind, item_id, type(e).__name__
            )
            for _, claimed in claims:
                await self._finish(user_id, claimed.log_id, NotifyResult.FAILED, type(e).__name__)
            return 0
        sent = 0
        for notifier, claimed in claims:
            sent += await self._send_one(notifier, claimed, message)
        return sent

    async def _send_one(self, notifier: Notifier, claimed: ClaimedLog, message: NotifyMessage) -> int:
        context = (notifier.channel, message.kind, message.item_id, claimed.attempts, MAX_NOTIFY_ATTEMPTS)
        try:
            is_sent = await notifier.send(message)
        except NotifyError as e:
            logger.warning("notify failed, channel=%s, kind=%s, item_id=%s, attempt=%d/%d: %s", *context, e)
            await self._finish(message.user_id, claimed.log_id, NotifyResult.FAILED, str(e)[:MAX_ERROR_TEXT_LENGTH])
            return 0
        except Exception as e:  # 渠道实现的意外异常同样记成失败，不拖垮同一轮的其他推送
            logger.error(
                "notify crashed, channel=%s, kind=%s, item_id=%s, attempt=%d/%d, error_type=%s",
                *context,
                type(e).__name__,
            )
            await self._finish(message.user_id, claimed.log_id, NotifyResult.FAILED, type(e).__name__)
            return 0
        if not is_sent:
            await self._release(message.user_id, claimed)
            return 0
        await self._finish(message.user_id, claimed.log_id, NotifyResult.SENT, "")
        return 1

    async def _claim(
        self, user_id: int, dedup_key: str, kind: NotifyKind, item_id: int | None, channel: NotifyChannel
    ) -> ClaimedLog | None:
        now = now_millis()
        log = NotificationLog(
            user_id=user_id, dedup_key=dedup_key, item_id=item_id, channel=channel, kind=kind, gmt_create=now
        )
        async with self._session_factory() as session:
            claimed = await notification_dao.claim(
                session, user_id, log, now=now, stale_before=_stale_before(now), max_attempts=MAX_NOTIFY_ATTEMPTS
            )
            await session.commit()
        return claimed

    async def _finish(self, user_id: int, log_id: int, result: NotifyResult, error: str) -> None:
        async with self._session_factory() as session:
            await notification_dao.finish(session, user_id, log_id, result, error, now_millis())
            await session.commit()

    async def _remove(self, user_id: int, log_id: int) -> None:
        async with self._session_factory() as session:
            await notification_dao.remove(session, user_id, log_id)
            await session.commit()

    async def _release(self, user_id: int, claimed: ClaimedLog) -> None:
        """渠道这次没有发送（被关闭 / 未配置收件人）：第一次发送就不留记录，重试中的记成失败。"""
        if claimed.attempts <= 1:
            await self._remove(user_id, claimed.log_id)
            return
        await self._finish(user_id, claimed.log_id, NotifyResult.FAILED, CHANNEL_SKIPPED_ERROR)


def _item_key(kind: NotifyKind, item: NoticeItem) -> str:
    return f"{kind}:{item.id}:{item.reschedule_count}"


def _returned_key(item: NoticeItem, return_count: int) -> str:
    return f"{NotifyKind.RETURNED}:{item.id}:{return_count}"


def _study_key_prefix(kind: NotifyKind, platform: StudyPlatform) -> str:
    return STUDY_EVENT_KEY_PREFIX_FORMAT.format(kind=kind, platform=platform)


def _channel_key(key: str, channel: NotifyChannel) -> str:
    return f"{key}:{channel}"


def _stale_before(now: int) -> int:
    return now - NOTIFY_PENDING_STALE_MINUTES * MILLIS_PER_MINUTE
