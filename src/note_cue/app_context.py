"""组装应用：按配置创建数据库、各层服务与推送渠道。

看板读写类服务是单例、方法按 ``user_id`` 取数；QQ 接入类服务（接入、同步、QQ 登录）每个槽位一套，
由 ``tenants`` 建。
"""

import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from functools import partial

import httpx
from sqlalchemy.ext.asyncio import AsyncEngine

from note_cue.api.security import client_ip
from note_cue.config import Settings
from note_cue.config_base import MissingConfigError as MissingConfigError
from note_cue.consts.time_consts import MILLIS_PER_SECOND
from note_cue.dao.database import SessionFactory, create_engine, create_session_factory
from note_cue.manager.egress import EgressPolicy, UserHttpClients
from note_cue.manager.llm_client import CompleterFactory, JsonCompleter, SharedCompleterFactory, UserLlmClients
from note_cue.manager.notifier import BarkNotifier, EmailNotifier, Notifier, QQPrivateNotifier
from note_cue.manager.password_hasher import PasswordHasher
from note_cue.manager.secret_box import SecretBox
from note_cue.manager.study.factory import build_study_client
from note_cue.service.account_data_service import AccountDataService
from note_cue.service.account_release import AccountReleaseHooks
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
from note_cue.service.invite_service import InviteService
from note_cue.service.item_service import ItemService
from note_cue.service.mail_template_service import MailTemplateService
from note_cue.service.manual_item_service import ManualItemService
from note_cue.service.node_setup_service import NodeSetupService
from note_cue.service.node_update_service import NodeUpdateService
from note_cue.service.notify_service import NotifyService
from note_cue.service.pipeline import Pipeline
from note_cue.service.profile_service import ProfileService
from note_cue.service.qq_token_service import QqTokenService
from note_cue.service.quota_admin_service import QuotaAdminService
from note_cue.service.quota_service import QuotaService
from note_cue.service.slot_admin_service import SlotAdminService
from note_cue.service.slot_egress_service import SlotEgressService
from note_cue.service.slot_gateways import LlbotGatewayPool
from note_cue.service.slot_policy_admin_service import SlotPolicyAdminService
from note_cue.service.slot_service import SlotService
from note_cue.service.study_account_service import StudyAccountService
from note_cue.service.study_gateway import StudyClientFactory, StudyGateway
from note_cue.service.study_page_service import StudyPageService
from note_cue.service.study_sync_service import StudySyncService
from note_cue.service.system_settings_service import SystemSettingsService
from note_cue.service.tenant_runtime import DefaultRuntimeFactory, RuntimeFactory, TenantRegistry
from note_cue.service.totp_service import TotpService
from note_cue.service.user_qq_service import UserQqService
from note_cue.service.user_settings_service import UserSettingsService

logger = logging.getLogger(__name__)

Closer = Callable[[], Awaitable[None]]


@dataclass(slots=True)
class AppContext:
    """应用内全部服务的容器。字段说明见 ``docs/design/multi-user/CONTRACT.md`` 的「接口登记」。"""

    settings: Settings
    engine: AsyncEngine
    session_factory: SessionFactory
    operator_id: int | None
    """初始 owner（部署者本人）的用户 id，与当前谁是 owner 无关：转让 owner 不改变它。环境变量里的个人项、
    ``CALENDAR_TOKEN``、0 号 QQ 槽位、QQ 私聊推送都只归这个账号。该账号被删除后为 None。
    ``main`` 取自 ``BootstrapService.run``；测试由夹具传入。"""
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
    user_admin: SlotPolicyAdminService
    invites: InviteService
    announcements: AnnouncementService
    admin_stats: AdminStatsService
    quotas: QuotaService
    quota_admin: QuotaAdminService
    gateways: LlbotGatewayPool
    tenants: TenantRegistry
    slots: SlotService
    slot_admin: SlotAdminService
    slot_egress: SlotEgressService
    user_qqs: UserQqService
    qq_tokens: QqTokenService
    node_setup: NodeSetupService
    node_updates: NodeUpdateService
    classify: ClassifyService
    items: ItemService
    manual_items: ManualItemService
    notify: NotifyService
    calendar: CalendarService
    calendar_view: CalendarViewService
    feedback: FeedbackService
    bulk: BulkService
    dashboard: DashboardService
    pipeline: Pipeline
    study_accounts: StudyAccountService
    study_sync: StudySyncService
    study_pages: StudyPageService
    closers: list[Closer] = field(default_factory=list)

    async def close(self) -> None:
        """按登记顺序释放：先停扫码轮询与作业同步、用户运行时（含最后一次落库）与槽位后台任务，再关 HTTP 客户端，
        最后关数据库连接。"""
        for closer in self.closers:
            await closer()
        await self.engine.dispose()


def build_notifiers(
    settings: Settings,
    tenants: TenantRegistry,
    user_settings: UserSettingsService,
    http_clients: UserHttpClients,
    egress: EgressPolicy,
    operator_id: int | None,
) -> list[Notifier]:
    """创建推送渠道。Bark 与邮件总是注册，配置按用户现取；未配置时跳过发送。

    Bark 的 HTTP 客户端按用户的出口代理取；QQ 私聊会增加风控暴露，仍只由环境变量开启，只发给初始 owner
    （经他自己的运行时发；他没有运行中的槽位时按推送失败处理）。
    """
    notifiers: list[Notifier] = [
        BarkNotifier(user_settings.get_bark_config, http_clients.for_user, egress, user_settings.is_trusted),
        EmailNotifier(user_settings.get_mail_route),
    ]
    if settings.qq_push_enabled and settings.qq_push_user_id:
        # operator_id 为 None 时通知器一律跳过，不会真的用它去找运行时
        send = partial(tenants.send_private_message, operator_id)
        notifiers.append(QQPrivateNotifier(send, settings.qq_push_user_id, operator_id))
    logger.info("notify channels registered: %s", [notifier.channel.value for notifier in notifiers])
    return notifiers


def build_context(
    settings: Settings,
    completer: JsonCompleter | None = None,
    notifiers: Sequence[Notifier] | None = None,
    llbot_http_client: httpx.AsyncClient | None = None,
    *,
    operator_id: int | None = None,
    runtime_factory: RuntimeFactory | None = None,
    study_client_factory: StudyClientFactory = build_study_client,
) -> AppContext:
    """组装应用。

    Args:
        settings: 配置。
        completer: 所有用户共用的模型客户端（测试用假客户端）；缺省按用户现取配置、走各自出口代理。
        notifiers: 推送渠道；缺省按配置创建。
        llbot_http_client: 访问 LLBot WebUI 的 HTTP 客户端；缺省每个槽位各建一个，测试时可注入模拟传输层。
        operator_id: 初始 owner 的用户 id（见 ``AppContext.operator_id``）。
        runtime_factory: 建用户运行时的工厂；缺省用 ``DefaultRuntimeFactory``。
        study_client_factory: 建学习平台客户端的工厂；测试用假客户端。
    """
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
    gateways = LlbotGatewayPool(session_factory, box, settings, llbot_http_client)
    if runtime_factory is None:
        runtime_factory = DefaultRuntimeFactory(session_factory, settings, box, gateways, profiles, window_millis)
    tenants = TenantRegistry(session_factory, runtime_factory)
    slot_egress = SlotEgressService(session_factory, user_settings, gateways, http_clients)
    user_settings.add_proxy_listener(slot_egress)
    quotas = QuotaService(session_factory, is_node_mode=settings.node_mode)
    qq_tokens = QqTokenService(session_factory, box, gateways)
    slots = SlotService(
        session_factory,
        settings,
        box,
        gateways,
        slot_egress,
        tenants,
        audit,
        system_settings,
        quotas=quotas,
        tokens=qq_tokens,
    )
    # 运行时与槽位后台任务用着下面这些客户端，要排在最前面停
    closers[:0] = [tenants.aclose, slots.aclose, gateways.aclose]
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
        notifiers = build_notifiers(settings, tenants, user_settings, http_clients, egress, operator_id)
    classify = ClassifyService(session_factory, completers, profiles, tz, user_settings.get_daily_budget)
    items = ItemService(session_factory, tz)
    notify = NotifyService(
        session_factory, notifiers, tz, MailTemplateService(user_settings.get_mail_template), settings.app_env
    )
    study_gateway = StudyGateway(http_clients, box, study_client_factory, tz)
    study_sync = StudySyncService(session_factory, study_gateway, notify)
    study_accounts = StudyAccountService(session_factory, study_gateway, study_sync)
    # 扫码绑定成功会触发同步，所以先停扫码；两者都用着 HTTP 客户端与数据库
    closers[:0] = [study_accounts.aclose, study_sync.aclose]
    account_hooks = AccountReleaseHooks(slots, study_accounts)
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
        account_data=AccountDataService(session_factory, hasher, audit, profiles, totp, account_hooks=account_hooks),
        user_admin=SlotPolicyAdminService(
            session_factory, hasher, audit, totp, system_settings, reset_mailer=auth, account_hooks=account_hooks
        ),
        invites=InviteService(session_factory, audit),
        announcements=AnnouncementService(session_factory, audit),
        admin_stats=AdminStatsService(session_factory, tz, slots, tenants),
        quotas=quotas,
        quota_admin=QuotaAdminService(session_factory, audit, quotas),
        gateways=gateways,
        tenants=tenants,
        slots=slots,
        slot_admin=SlotAdminService(
            session_factory,
            slots,
            tenants,
            audit,
            hasher,
            totp,
            gateways,
            settings.llbot_instance,
            quotas,
            system_settings,
        ),
        slot_egress=slot_egress,
        user_qqs=UserQqService(session_factory, tenants),
        qq_tokens=qq_tokens,
        node_setup=NodeSetupService(session_factory, settings, hasher, audit),
        node_updates=NodeUpdateService(session_factory, settings, hasher, totp, audit),
        classify=classify,
        items=items,
        manual_items=ManualItemService(session_factory),
        notify=notify,
        calendar=CalendarService(session_factory, tz),
        calendar_view=CalendarViewService(session_factory, tz),
        feedback=FeedbackService(session_factory, tz),
        bulk=BulkService(session_factory, tz),
        dashboard=DashboardService(session_factory, tz),
        pipeline=pipeline,
        study_accounts=study_accounts,
        study_sync=study_sync,
        study_pages=StudyPageService(session_factory, tz, study_accounts),
        closers=closers,
    )
