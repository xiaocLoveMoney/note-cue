"""组装应用：按配置创建数据库、各层服务与推送渠道。

多用户第一期：看板读写类服务是单例、方法按 ``user_id`` 取数；接入类服务（``ingest`` / ``sync``）只为 owner 建一套。
现有服务的构造参数在阶段二由各自的会话按契约调整，本文件里对应的那几行随之修改。
"""

import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field

import httpx
from sqlalchemy.ext.asyncio import AsyncEngine

from note_cue.config import Settings
from note_cue.consts.time_consts import MILLIS_PER_SECOND
from note_cue.dao.database import SessionFactory, create_engine, create_session_factory
from note_cue.manager.egress import EgressPolicy, UserHttpClients
from note_cue.manager.llbot_client import LlbotClient, WebuiPasswordFile
from note_cue.manager.llm_client import CompleterFactory, JsonCompleter, SharedCompleterFactory, UserLlmClients
from note_cue.manager.notifier import BarkNotifier, EmailNotifier, Notifier, QQPrivateNotifier
from note_cue.manager.password_hasher import PasswordHasher
from note_cue.manager.secret_box import SecretBox
from note_cue.service.account_data_service import AccountDataService
from note_cue.service.admin_stats_service import AdminStatsService
from note_cue.service.announcement_service import AnnouncementService
from note_cue.service.audit_service import AuditService
from note_cue.service.auth_service import AuthService
from note_cue.service.bulk_service import BulkService
from note_cue.service.calendar_service import CalendarService
from note_cue.service.calendar_view_service import CalendarViewService
from note_cue.service.classify_service import ClassifyService
from note_cue.service.dashboard_service import DashboardService
from note_cue.service.feedback_service import FeedbackService
from note_cue.service.ingest_service import IngestService
from note_cue.service.invite_service import InviteService
from note_cue.service.item_service import ItemService
from note_cue.service.mail_template_service import MailTemplateService
from note_cue.service.notify_service import NotifyService
from note_cue.service.pipeline import Pipeline
from note_cue.service.profile_service import ProfileService
from note_cue.service.qq_device_service import QqDeviceService
from note_cue.service.qq_login_service import QqLoginService
from note_cue.service.qq_password_login_service import QqPasswordLoginService
from note_cue.service.sync_service import SyncService
from note_cue.service.system_settings_service import SystemSettingsService
from note_cue.service.totp_service import TotpService
from note_cue.service.user_admin_service import UserAdminService
from note_cue.service.user_settings_service import UserSettingsService

logger = logging.getLogger(__name__)

Closer = Callable[[], Awaitable[None]]


class MissingConfigError(Exception):
    """缺少必需配置。"""


@dataclass(slots=True)
class AppContext:
    """应用内全部服务的容器。字段说明见 ``docs/design/multi-user/CONTRACT.md`` 的「接口登记」。"""

    settings: Settings
    engine: AsyncEngine
    session_factory: SessionFactory
    operator_id: int | None
    """初始 owner（部署者本人）的用户 id，与当前谁是 owner 无关：转让 owner 不改变它。环境变量里的个人项、
    ``CALENDAR_TOKEN``、第一期的 QQ 接入（``ingest`` / ``sync`` / ``qq_*``、QQ 私聊推送）都只归这个账号。
    该账号被删除后为 None，QQ 采集进入未绑定状态。``main`` 取自 ``BootstrapService.run``；测试由夹具传入。"""
    secret_box: SecretBox
    password_hasher: PasswordHasher
    egress: EgressPolicy
    http_clients: UserHttpClients
    user_settings: UserSettingsService
    system_settings: SystemSettingsService
    profiles: ProfileService
    audit: AuditService
    auth: AuthService
    totp: TotpService
    account_data: AccountDataService
    user_admin: UserAdminService
    invites: InviteService
    announcements: AnnouncementService
    admin_stats: AdminStatsService
    ingest: IngestService
    sync: SyncService
    classify: ClassifyService
    items: ItemService
    notify: NotifyService
    calendar: CalendarService
    calendar_view: CalendarViewService
    feedback: FeedbackService
    bulk: BulkService
    dashboard: DashboardService
    pipeline: Pipeline
    qq_login: QqLoginService
    qq_device: QqDeviceService
    qq_password_login: QqPasswordLoginService
    closers: list[Closer] = field(default_factory=list)

    async def close(self) -> None:
        """释放 HTTP 客户端与数据库连接。"""
        for closer in self.closers:
            await closer()
        await self.engine.dispose()


def build_notifiers(
    settings: Settings,
    sync: SyncService,
    user_settings: UserSettingsService,
    http_clients: UserHttpClients,
    egress: EgressPolicy,
    operator_id: int | None,
) -> list[Notifier]:
    """创建推送渠道。Bark 与邮件总是注册，配置按用户现取；未配置时跳过发送。

    Bark 的 HTTP 客户端按用户的出口代理取；QQ 私聊会增加风控暴露，仍只由环境变量开启，第一期只发给初始 owner。
    """
    notifiers: list[Notifier] = [
        BarkNotifier(user_settings.get_bark_config, http_clients.for_user, egress, user_settings.is_trusted),
        EmailNotifier(user_settings.get_mail_route),
    ]
    if settings.qq_push_enabled and settings.qq_push_user_id:
        notifiers.append(QQPrivateNotifier(sync.send_private_message, settings.qq_push_user_id, operator_id))
    logger.info("notify channels registered: %s", [notifier.channel.value for notifier in notifiers])
    return notifiers


def build_context(
    settings: Settings,
    completer: JsonCompleter | None = None,
    notifiers: Sequence[Notifier] | None = None,
    llbot_http_client: httpx.AsyncClient | None = None,
    *,
    operator_id: int | None = None,
) -> AppContext:
    """组装应用。

    Args:
        settings: 配置。
        completer: 所有用户共用的模型客户端（测试用假客户端）；缺省按用户现取配置、走各自出口代理。
        notifiers: 推送渠道；缺省按配置创建。
        llbot_http_client: 访问 LLBot WebUI 的 HTTP 客户端；缺省新建，测试时可注入模拟传输层。
        operator_id: 初始 owner 的用户 id（见 ``AppContext.operator_id``），QQ 接入类服务按它构造。
    """
    # api.security 依赖 api.deps，后者导入本模块；在函数内导入避免循环
    from note_cue.api.security import client_ip

    tz = settings.tz
    engine = create_engine(settings.database_url)
    session_factory = create_session_factory(engine)
    closers: list[Closer] = []

    box = SecretBox(settings.session_secret.get_secret_value())
    hasher = PasswordHasher()
    egress = EgressPolicy()
    system_settings = SystemSettingsService(session_factory, settings, box)
    user_settings = UserSettingsService(session_factory, settings, box, system_settings, egress)
    http_clients = UserHttpClients(user_settings.get_egress_profile, egress)
    closers.append(http_clients.aclose)
    profiles = ProfileService(session_factory)
    audit = AuditService(session_factory, client_ip)
    totp = TotpService(session_factory, box, audit)

    window_millis = settings.aggregate_window_seconds * MILLIS_PER_SECOND
    ingest = IngestService(session_factory, operator_id, profiles, window_millis)
    closers.append(ingest.close)
    sync = SyncService(ingest)
    completers: CompleterFactory
    if completer is None:
        llm_clients = UserLlmClients(
            user_settings.get_llm_config, http_clients.for_user, egress, user_settings.is_trusted
        )
        closers.append(llm_clients.close)
        completers = llm_clients
    else:
        completers = SharedCompleterFactory(completer)
    if notifiers is None:
        notifiers = build_notifiers(settings, sync, user_settings, http_clients, egress, operator_id)
    classify = ClassifyService(session_factory, completers, profiles, tz, user_settings.get_daily_budget)
    llbot = LlbotClient(
        settings.llbot_webui_url,
        settings.llbot_instance,
        system_settings,
        WebuiPasswordFile(settings.llbot_webui_password_file),
        llbot_http_client,
    )
    closers.append(llbot.close)
    items = ItemService(session_factory, tz)
    notify = NotifyService(
        session_factory, notifiers, tz, MailTemplateService(user_settings.get_mail_template), settings.app_env
    )
    pipeline = Pipeline(session_factory, classify, items, notify, window_millis)
    auth = AuthService(session_factory, hasher, audit, system_settings, totp, public_base_url=settings.public_base_url)
    return AppContext(
        settings=settings,
        engine=engine,
        session_factory=session_factory,
        operator_id=operator_id,
        secret_box=box,
        password_hasher=hasher,
        egress=egress,
        http_clients=http_clients,
        user_settings=user_settings,
        system_settings=system_settings,
        profiles=profiles,
        audit=audit,
        auth=auth,
        totp=totp,
        account_data=AccountDataService(session_factory, hasher, audit, profiles, totp),
        user_admin=UserAdminService(session_factory, hasher, audit, totp, system_settings, reset_mailer=auth),
        invites=InviteService(session_factory, audit),
        announcements=AnnouncementService(session_factory, audit),
        admin_stats=AdminStatsService(session_factory, tz),
        ingest=ingest,
        sync=sync,
        classify=classify,
        items=items,
        notify=notify,
        calendar=CalendarService(session_factory, tz),
        calendar_view=CalendarViewService(session_factory, tz),
        feedback=FeedbackService(session_factory, tz),
        bulk=BulkService(session_factory, tz),
        dashboard=DashboardService(session_factory, tz),
        pipeline=pipeline,
        qq_login=QqLoginService(llbot),
        qq_device=QqDeviceService(llbot),
        qq_password_login=QqPasswordLoginService(llbot),
        closers=closers,
    )
