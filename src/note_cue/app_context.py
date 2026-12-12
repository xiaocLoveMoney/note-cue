"""组装应用：按配置创建数据库、各层服务与推送渠道。"""

import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field

import httpx
from sqlalchemy.ext.asyncio import AsyncEngine

from note_cue.config import Settings
from note_cue.config_loader import load_groups, load_profile
from note_cue.consts.time_consts import MILLIS_PER_SECOND
from note_cue.dao.database import SessionFactory, create_engine, create_session_factory
from note_cue.manager.llbot_client import LlbotClient
from note_cue.manager.llm_client import JsonCompleter, ReloadingLlmClient
from note_cue.manager.notifier import BarkNotifier, EmailNotifier, Notifier, QQPrivateNotifier
from note_cue.manager.secret_box import SecretBox
from note_cue.service.calendar_service import CalendarService
from note_cue.service.classify_service import ClassifyService
from note_cue.service.dashboard_service import DashboardService
from note_cue.service.feedback_service import FeedbackService
from note_cue.service.ingest_service import IngestService
from note_cue.service.item_service import ItemService
from note_cue.service.mail_template_service import MailTemplateService
from note_cue.service.notify_service import NotifyService
from note_cue.service.pipeline import Pipeline
from note_cue.service.qq_login_service import QqLoginService
from note_cue.service.settings_service import SettingsService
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
    app_settings: SettingsService
    pipeline: Pipeline
    qq_login: QqLoginService
    closers: list[Closer] = field(default_factory=list)

    async def close(self) -> None:
        """释放 HTTP 客户端与数据库连接。"""
        for closer in self.closers:
            await closer()
        await self.engine.dispose()


def build_notifiers(settings: Settings, sync: SyncService, app_settings: SettingsService) -> list[Notifier]:
    """创建推送渠道。Bark 与邮件总是注册，配置在看板「设置」页修改、发送时现取；未配置时跳过发送。

    QQ 私聊会增加风控暴露，仍只由环境变量开启。
    """
    notifiers: list[Notifier] = [
        BarkNotifier(app_settings.get_bark_config),
        EmailNotifier(app_settings.get_smtp_config, app_settings.current_recipient),
    ]
    if settings.qq_push_enabled and settings.qq_push_user_id:
        notifiers.append(QQPrivateNotifier(sync.send_private_message, settings.qq_push_user_id))
    logger.info("notify channels registered: %s", [notifier.channel.value for notifier in notifiers])
    return notifiers


def build_context(
    settings: Settings,
    completer: JsonCompleter | None = None,
    notifiers: Sequence[Notifier] | None = None,
    llbot_http_client: httpx.AsyncClient | None = None,
) -> AppContext:
    """组装应用。

    Args:
        settings: 配置。
        completer: 模型客户端；缺省创建按看板设置（或环境变量）现取配置的 DeepSeek 客户端。
        notifiers: 推送渠道；缺省按配置创建。
        llbot_http_client: 访问 LLBot WebUI 的 HTTP 客户端；缺省新建，测试时可注入模拟传输层。

    Raises:
        ConfigFileError: 画像或群分级文件格式错误。
    """
    tz = settings.tz
    profile = load_profile(settings.profile_path)
    groups_config = load_groups(settings.groups_path)
    engine = create_engine(settings.database_url)
    session_factory = create_session_factory(engine)
    closers: list[Closer] = []

    window_millis = settings.aggregate_window_seconds * MILLIS_PER_SECOND
    ingest = IngestService(session_factory, profile, groups_config, window_millis)
    sync = SyncService(ingest)
    app_settings = SettingsService(session_factory, settings, SecretBox(settings.session_secret.get_secret_value()))
    if completer is None:
        client = ReloadingLlmClient(app_settings.get_llm_config)
        closers.append(client.close)
        completer = client
    if notifiers is None:
        notifiers = build_notifiers(settings, sync, app_settings)
        closers.extend(notifier.close for notifier in notifiers if isinstance(notifier, BarkNotifier))
    classify = ClassifyService(
        session_factory, completer, profile, settings.llm_daily_budget_usd, tz, app_settings.get_daily_budget
    )
    llbot = LlbotClient(
        settings.llbot_webui_url, settings.llbot_instance, app_settings.get_llbot_password, llbot_http_client
    )
    closers.append(llbot.close)
    items = ItemService(session_factory, tz)
    notify = NotifyService(session_factory, notifiers, tz, MailTemplateService(app_settings.get_mail_template))
    pipeline = Pipeline(session_factory, classify, items, notify, window_millis)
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
        app_settings=app_settings,
        pipeline=pipeline,
        qq_login=QqLoginService(llbot),
        closers=closers,
    )
