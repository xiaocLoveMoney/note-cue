"""组装应用：按配置创建数据库、各层服务与推送渠道。"""

import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field

from sqlalchemy.ext.asyncio import AsyncEngine

from note_cue.config import Settings
from note_cue.config_loader import load_groups, load_profile
from note_cue.consts.time_consts import MILLIS_PER_SECOND
from note_cue.dao.database import SessionFactory, create_engine, create_session_factory
from note_cue.manager.llm_client import JsonCompleter, LlmClient
from note_cue.manager.notifier import BarkNotifier, EmailNotifier, Notifier, QQPrivateNotifier
from note_cue.service.calendar_service import CalendarService
from note_cue.service.classify_service import ClassifyService
from note_cue.service.dashboard_service import DashboardService
from note_cue.service.feedback_service import FeedbackService
from note_cue.service.ingest_service import IngestService
from note_cue.service.item_service import ItemService
from note_cue.service.notify_service import NotifyService
from note_cue.service.pipeline import Pipeline
from note_cue.service.sync_service import SyncService

logger = logging.getLogger(__name__)

Closer = Callable[[], Awaitable[None]]


class MissingConfigError(Exception):
    """缺少必需配置。"""


@dataclass(slots=True)
class AppContext:
    """应用内全部服务的容器。"""

    settings: Settings
    engine: AsyncEngine
    session_factory: SessionFactory
    ingest: IngestService
    sync: SyncService
    classify: ClassifyService
    items: ItemService
    notify: NotifyService
    calendar: CalendarService
    feedback: FeedbackService
    dashboard: DashboardService
    pipeline: Pipeline
    closers: list[Closer] = field(default_factory=list)

    async def close(self) -> None:
        """释放 HTTP 客户端与数据库连接。"""
        for closer in self.closers:
            await closer()
        await self.engine.dispose()


def build_notifiers(settings: Settings, sync: SyncService) -> list[Notifier]:
    """按配置启用推送渠道；未配置的渠道跳过。"""
    notifiers: list[Notifier] = []
    if settings.bark_key.get_secret_value():
        notifiers.append(BarkNotifier(settings.bark_server, settings.bark_key.get_secret_value()))
    if settings.smtp_host and settings.mail_to:
        notifiers.append(
            EmailNotifier(
                settings.smtp_host,
                settings.smtp_port,
                settings.smtp_user,
                settings.smtp_password.get_secret_value(),
                settings.mail_to,
            )
        )
    if settings.qq_push_enabled and settings.qq_push_user_id:
        notifiers.append(QQPrivateNotifier(sync.send_private_message, settings.qq_push_user_id))
    logger.info("notify channels enabled: %s", [notifier.channel.value for notifier in notifiers] or "none")
    return notifiers


def build_context(
    settings: Settings,
    completer: JsonCompleter | None = None,
    notifiers: Sequence[Notifier] | None = None,
) -> AppContext:
    """组装应用。

    Args:
        settings: 配置。
        completer: 模型客户端；缺省按配置创建 DeepSeek 客户端。
        notifiers: 推送渠道；缺省按配置创建。

    Raises:
        MissingConfigError: 未提供模型客户端且未配置 DEEPSEEK_API_KEY。
        ConfigFileError: 画像或群分级文件格式错误。
    """
    tz = settings.tz
    profile = load_profile(settings.profile_path)
    groups_config = load_groups(settings.groups_path)
    engine = create_engine(settings.database_url)
    session_factory = create_session_factory(engine)
    closers: list[Closer] = []

    if completer is None:
        api_key = settings.deepseek_api_key.get_secret_value()
        if not api_key:
            raise MissingConfigError("DEEPSEEK_API_KEY is not configured")
        client = LlmClient(api_key, settings.deepseek_base_url, settings.deepseek_model)
        closers.append(client.close)
        completer = client

    ingest = IngestService(session_factory, profile, groups_config)
    sync = SyncService(ingest)
    if notifiers is None:
        notifiers = build_notifiers(settings, sync)
        closers.extend(notifier.close for notifier in notifiers if isinstance(notifier, BarkNotifier))
    classify = ClassifyService(session_factory, completer, profile, settings.llm_daily_budget_usd, tz)
    items = ItemService(session_factory, tz)
    notify = NotifyService(session_factory, notifiers, tz)
    pipeline = Pipeline(session_factory, classify, items, notify, settings.aggregate_window_seconds * MILLIS_PER_SECOND)
    return AppContext(
        settings=settings,
        engine=engine,
        session_factory=session_factory,
        ingest=ingest,
        sync=sync,
        classify=classify,
        items=items,
        notify=notify,
        calendar=CalendarService(session_factory, tz),
        feedback=FeedbackService(session_factory, tz),
        dashboard=DashboardService(session_factory, tz),
        pipeline=pipeline,
        closers=closers,
    )
