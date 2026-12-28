"""租户隔离（Web 层端到端）：两个普通用户 alice、bob 各有一整套数据，alice 的会话拿 bob 的 id 或 token
去取、去改，一律 404 且库里不变；列表、搜索、统计、日历、作业监督、导出里看不到 bob 的数据；alice 自己写设置、
注销账号都不影响 bob。

路由清单从应用的路由表里枚举，再与本文件的分类逐条核对：新增路由没有归类时 ``test_route_table_is_fully_classified``
失败，需要先想清楚它属于哪一类、要不要加断言。
"""

import asyncio
import json
import secrets
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import datetime

import httpx
import pytest
from sqlalchemy import select

from note_cue.api import qq_routes
from note_cue.api.app import create_app
from note_cue.api.security import CooldownLimiter
from note_cue.app_context import AppContext, build_context
from note_cue.clock import now_millis
from note_cue.consts.auth_consts import AccountTab
from note_cue.consts.bulk_consts import BULK_VERDICTS, BulkAction
from note_cue.consts.group_consts import GroupTier
from note_cue.consts.item_consts import FeedbackVerdict, ItemCategory, ItemStatus, Urgency
from note_cue.consts.message_consts import PrefilterResult
from note_cue.consts.notify_consts import NotifyChannel, NotifyKind, NotifyResult
from note_cue.consts.qq_slot_consts import (
    SLOT_CANCEL_ROUTE,
    SLOT_REQUEST_ROUTE,
    SLOT_RESUME_ROUTE,
    SLOT_STATUS_ROUTE,
)
from note_cue.consts.setting_consts import UserSettingKey
from note_cue.consts.slot_consts import LEGACY_SLOT_ID, SLOT_REQUEST_COOLDOWN_SECONDS
from note_cue.consts.snooze_consts import SnoozePreset
from note_cue.consts.study_consts import (
    PLATFORM_VIEWS,
    StudyAccountState,
    StudyPlatform,
    StudyTaskFilter,
    StudyTaskState,
)
from note_cue.consts.time_consts import MILLIS_PER_SECOND
from note_cue.consts.web_consts import CHECKBOX_ON, CalendarView, ListScope, ReadingPane, ReturnTo, SettingsTab
from note_cue.dao import (
    bulk_dao,
    feedback_dao,
    group_dao,
    item_dao,
    llm_usage_dao,
    profile_dao,
    raw_message_dao,
    user_dao,
    user_qq_dao,
    user_setting_dao,
)
from note_cue.dao.database import SessionFactory
from note_cue.manager.password_hasher import token_digest
from note_cue.model.orm import (
    AppUser,
    AuthToken,
    BulkBatch,
    BulkBatchItem,
    Feedback,
    GroupInfo,
    ItemSource,
    LlmUsage,
    NoticeItem,
    NotificationLog,
    QqSlot,
    RawMessage,
    StudyAccount,
    StudyTask,
    UserProfile,
    UserQq,
    UserQqGroup,
    UserSetting,
)
from note_cue.model.schemas import ProfileConfig
from tests.conftest import TEST_BASE_URL, MakeUser, UnreachableLlbot
from tests.fakes import TEST_SECRET_BYTES, ScriptedCompleter, TestUser, login_as, make_settings
from tests.fakes_llbot import bind_legacy_slot, runtime_of
from tests.study_support import FAKE_PNG, FakeStudyPlatform, make_credential
from tests.web_support import RouteKey, isolate_rate_limiters, list_route_keys

MARKER_BYTES = 6
ALICE_EMAIL = "alice@example.com"
BOB_EMAIL = "bob@example.com"
ALICE_GROUP_ID = 900000101
BOB_GROUP_ID = 900000202
MISSING_ITEM_ID = 999999
START_OFFSET_MILLIS = 3_600_000
MESSAGE_ID = "42"
SENDER_ID = 700000001
MESSAGE_SEQ = 7
USAGE_COST_MICRO_USD = 4321
USAGE_DAY_FORMAT = "%Y-%m-%d"
HTTP_OK = 200
HTTP_BAD_REQUEST = 400
HTTP_SEE_OTHER = 303
HTTP_FORBIDDEN = 403
HTTP_NOT_FOUND = 404
HTTP_UNPROCESSABLE = 422
HTTP_CONFLICT = 409
HTTP_SERVER_ERROR = 500
CORRECTED_TITLE = "改过的标题"
ALICE_NEW_ITEM_TITLE = "alice 手动新建的事务"
PUBLIC_IP_URL = "https://1.1.1.1"
"""保存设置用的外部地址：写成公网 IP 字面量，出站校验不用解析域名（测试不发 DNS 请求），也不会真的连接。"""
LOGIN_PATH = "/login"
STUDY_WAIT_SECONDS = 10
STUDY_WAIT_STEP_SECONDS = 0.01

# ---------------------------------------------------------------- 路由分类

ID_ROUTES: frozenset[RouteKey] = frozenset(
    {
        ("GET", "/items/{item_id}"),
        ("POST", "/items/{item_id}/feedback"),
        ("POST", "/items/{item_id}/star"),
        ("POST", "/items/{item_id}/read"),
        ("POST", "/items/{item_id}/snooze"),
        ("POST", "/groups/{group_id}/tier"),
        ("GET", "/calendar/{token}.ics"),
    }
)
"""地址里带用户数据 id 或 token 的路由：拿别人的 id 必须 404。"""

BULK_ROUTES: frozenset[RouteKey] = frozenset(
    {
        ("POST", "/items/bulk"),
        ("POST", "/items/bulk/undo"),
        ("POST", "/groups/bulk"),
        ("POST", "/groups/bulk/preview"),
        ("POST", "/groups/bulk/filtered"),
    }
)
"""批量处理：id 在表单里，或由服务端按筛选算出。点名别人的 id 整批 404，按筛选算只算自己的。"""

ITEM_STATE_FORMS: dict[str, dict[str, str]] = {
    "star": {"is_starred": "true"},
    "read": {"is_read": "true"},
    "snooze": {"preset": SnoozePreset.TOMORROW.value},
}
"""改单条事务标记的路由（``/items/{item_id}/`` 之后的一段）与各自的表单。"""

READ_ROUTES: frozenset[RouteKey] = frozenset(
    {
        ("GET", "/"),
        ("GET", "/today"),
        ("GET", "/inbox"),
        ("GET", "/starred"),
        ("GET", "/snoozed"),
        ("GET", "/items"),
        ("GET", "/items/new"),
        ("GET", "/panel"),
        ("GET", "/archive"),
        ("GET", "/search"),
        ("GET", "/calendar"),
        ("GET", "/groups"),
        ("GET", "/settings"),
        ("GET", "/account"),
        ("GET", "/account/password"),
        ("GET", "/account/totp"),
        ("POST", "/account/export"),
    }
)
"""列表、搜索、统计、设置页与导出：只能出现自己的数据。"""

STUDY_READ_ROUTES: frozenset[RouteKey] = frozenset(
    {
        ("GET", "/study/{platform}"),
        ("GET", "/study/{platform}/account"),
        ("GET", "/study/{platform}/status"),
        ("GET", "/study/chaoxing/qr/image"),
        ("GET", "/study/chaoxing/qr/status"),
    }
)
STUDY_WRITE_ROUTES: tuple[RouteKey, ...] = (
    ("POST", "/study/{platform}/view"),
    ("POST", "/study/{platform}/sync"),
    ("POST", "/study/chaoxing/qr"),
    ("POST", "/study/{platform}/bind"),
    ("POST", "/study/{platform}/unbind"),
)
"""作业监督：路径里只有平台，没有别人的 id，一律按当前用户取。解绑会删数据，按顺序走时放最后。"""

DELETE_ROUTE: RouteKey = ("POST", "/account/delete")

WRITE_FORMS: dict[RouteKey, Callable[[str], dict[str, str]]] = {
    ("POST", "/settings/appearance"): lambda csrf: {
        "csrf_token": csrf,
        "reading_pane": ReadingPane.RIGHT.value,
        "default_home": "inbox",
    },
    ("POST", "/settings/reading-pane"): lambda csrf: {
        "csrf_token": csrf,
        "reading_pane": ReadingPane.RIGHT.value,
        "return_to": ReturnTo.INBOX.value,
    },
    ("POST", "/items/new"): lambda csrf: {"csrf_token": csrf, "title": ALICE_NEW_ITEM_TITLE},
    ("POST", "/settings/llm/test"): lambda csrf: {"csrf_token": csrf},
    ("POST", "/settings/mail/test"): lambda csrf: {"csrf_token": csrf},
    ("POST", "/settings/bark/test"): lambda csrf: {"csrf_token": csrf},
    ("POST", "/settings/proxy/test"): lambda csrf: {"csrf_token": csrf},
    ("POST", "/settings/llm"): lambda csrf: {
        "csrf_token": csrf,
        "base_url": PUBLIC_IP_URL,
        "model": "m",
        "daily_budget_usd": "1",
        "api_key": secrets.token_urlsafe(TEST_SECRET_BYTES),
    },
    ("POST", "/settings/mail"): lambda csrf: {"csrf_token": csrf, "mail_to": "alice-new@example.com", "enabled": "on"},
    ("POST", "/settings/smtp"): lambda csrf: {
        "csrf_token": csrf,
        "smtp_host": "1.1.1.1",
        "smtp_port": "465",
        "smtp_security": "ssl",
        "smtp_user": "alice@example.com",
        "smtp_password": secrets.token_urlsafe(TEST_SECRET_BYTES),
    },
    ("POST", "/settings/mail/template/preview"): lambda csrf: {"csrf_token": csrf, "template": "<p>{{ items }}</p>"},
    ("POST", "/settings/mail/template"): lambda csrf: {"csrf_token": csrf, "template": "<p>alice</p>"},
    ("POST", "/settings/mail/template/reset"): lambda csrf: {"csrf_token": csrf},
    ("POST", "/settings/bark"): lambda csrf: {
        "csrf_token": csrf,
        "bark_server": PUBLIC_IP_URL,
        "bark_key": secrets.token_urlsafe(TEST_SECRET_BYTES),
    },
    ("POST", "/settings/profile"): lambda csrf: {"csrf_token": csrf, "interests": "alice 的兴趣"},
    ("POST", "/settings/calendar/reset"): lambda csrf: {"csrf_token": csrf},
    ("POST", "/settings/proxy"): lambda csrf: {"csrf_token": csrf, "proxy_url": "socks5://1.1.1.1:1080"},
    ("POST", "/settings/proxy/clear"): lambda csrf: {"csrf_token": csrf},
    ("POST", "/account/profile"): lambda csrf: {"csrf_token": csrf, "email": ALICE_EMAIL, "nickname": "alice-new"},
    ("POST", "/account/verify-email/resend"): lambda csrf: {"csrf_token": csrf},
    ("POST", "/account/totp/enable"): lambda csrf: {"csrf_token": csrf, "code": "000000"},
}
"""不带 id、只写当前用户自己数据的表单（按顺序提交）。改口令与关 TOTP 要当前口令，单独构造，放在最后。"""
CREDENTIAL_WRITE_ROUTES: tuple[RouteKey, ...] = (
    ("POST", "/account/totp/disable"),
    ("POST", "/account/password"),
)
"""要当前口令的写操作；改口令会让当前会话失效，所以排在最后。"""

QQ_PAGE: RouteKey = ("GET", "/qq")
QQ_PREFIX = "/qq"
"""``/qq*``：不带 id，只操作当前用户自己的槽位；没有槽位时碰不到任何槽位（本文件逐条断言）。"""
QQ_NO_RUNTIME_LOCATION = "/qq?slot_notice=no_runtime"
QQ_SLOT_ACTIONS: frozenset[RouteKey] = frozenset(
    {
        ("POST", SLOT_REQUEST_ROUTE),
        ("POST", SLOT_CANCEL_ROUTE),
        ("POST", SLOT_RESUME_ROUTE),
        ("POST", "/qq/token/clear"),
    }
)
"""开通、取消排队、恢复、删除保存的 Auth Token：没有槽位也能提交，跳转时带各自的提示。"""
QQ_STATUS_EXCEPTIONS: dict[RouteKey, int] = {
    QQ_PAGE: HTTP_OK,
    ("GET", SLOT_STATUS_ROUTE): HTTP_OK,
    ("POST", "/qq/password"): HTTP_NOT_FOUND,
    ("POST", "/qq/password/clear"): HTTP_NOT_FOUND,
    # 缺必填参数：改备注名、标记归属要 ``qq``，释放要 ``slot``；带别人的编号见 ``test_slot_isolation``
    ("POST", "/qq/label"): HTTP_UNPROCESSABLE,
    ("POST", "/qq/ownership"): HTTP_UNPROCESSABLE,
    ("POST", "/qq/slot/release"): HTTP_UNPROCESSABLE,
}
"""没有槽位时不按「要运行时」回应的 ``/qq*`` 路由；其余 POST 跳回 ``/qq``、GET 返回 409。"""
ADMIN_PREFIX = "/admin"
"""``/admin/*``：普通用户一律 403，按角色的允许 / 拒绝由 ``test_permission_matrix`` 覆盖。"""

NOT_APPLICABLE: dict[RouteKey, str] = {
    ("GET", "/healthz"): "健康检查，不读写任何用户数据",
    ("GET", "/login"): "未登录页面，不涉及已登录用户的数据",
    ("POST", "/login"): "登录凭口令认证，不带别人的 id；防枚举由 test_auth_flow 覆盖",
    ("GET", "/login/totp"): "只认会话里待验证的那个账号，不接受外部 id",
    ("POST", "/login/totp"): "只认会话里待验证的那个账号，不接受外部 id",
    ("GET", "/register"): "未登录页面",
    ("POST", "/register"): "新建账号，不读取已有用户的数据",
    ("GET", "/verify-email"): "令牌本身就是凭据（只存摘要、一次性），不随会话变化；由 test_auth_flow 覆盖",
    ("GET", "/forgot-password"): "未登录页面",
    ("POST", "/forgot-password"): "无论账号是否存在都显示同一句话，由 test_auth_flow 覆盖",
    ("GET", "/reset-password"): "令牌本身就是凭据（只存摘要、一次性），由 test_auth_flow 覆盖",
    ("POST", "/reset-password"): "令牌本身就是凭据（只存摘要、一次性），由 test_auth_flow 覆盖",
    ("POST", "/logout"): "只作用于当前用户自己的会话版本",
}


def marker(prefix: str) -> str:
    """一段不会碰巧出现在页面上的随机文本。"""
    return f"{prefix}{secrets.token_hex(MARKER_BYTES)}"


# ---------------------------------------------------------------- 数据准备


@dataclass(slots=True)
class Tenant:
    """一个用户和他的数据。``markers`` 是只属于他的文本，出现在别人的响应里就是泄露。"""

    user: TestUser
    group_id: int
    pending_item_id: int = 0
    archived_item_id: int = 0
    batch_id: int = 0
    """一次还能撤销的批量操作（作用在 ``archived_item_id`` 上）。"""
    start_at: int = 0
    calendar_token: str = field(default="", repr=False)
    pending_title: str = ""
    archived_title: str = ""
    summary: str = ""
    group_name: str = ""
    mail_to: str = ""
    interest: str = ""
    task_title: str = ""
    course_key: str = ""
    markers: list[str] = field(default_factory=list)


async def seed_tenant(session_factory: SessionFactory, user: TestUser, group_id: int, prefix: str) -> Tenant:
    """给一个用户写入事务、来源消息、反馈、群、同步进度、设置、画像、日历 token、推送记录、模型用量与两个平台的作业。"""
    tenant = Tenant(user=user, group_id=group_id)
    now = now_millis()
    tenant.start_at = now + START_OFFSET_MILLIS
    tenant.pending_title = marker(f"{prefix}pending")
    tenant.archived_title = marker(f"{prefix}archived")
    tenant.calendar_token = secrets.token_urlsafe(TEST_SECRET_BYTES)
    tenant.group_name, group_note = marker(f"{prefix}group"), marker(f"{prefix}note")
    message_text, tenant.summary = marker(f"{prefix}message"), marker(f"{prefix}summary")
    feedback_text, log_error = marker(f"{prefix}feedback"), marker(f"{prefix}log")
    tenant.mail_to, tenant.interest = f"{marker(prefix)}@example.com", marker(f"{prefix}interest")
    tenant.task_title, tenant.course_key = marker(f"{prefix}task"), marker(f"{prefix}course")
    course_name = marker(f"{prefix}coursename")
    group_name, summary, mail_to, interest = tenant.group_name, tenant.summary, tenant.mail_to, tenant.interest
    tenant.markers = [
        tenant.pending_title,
        tenant.archived_title,
        group_name,
        group_note,
        message_text,
        summary,
        feedback_text,
        log_error,
        mail_to,
        interest,
        tenant.task_title,
        tenant.course_key,
        course_name,
    ]
    async with session_factory() as session:
        await group_dao.insert_if_absent(
            session, user.id, group_id, name=group_name, note=group_note, tier=GroupTier.FULL, now=now
        )
        account = await user_qq_dao.ensure_account(session, user.id, None, now)
        await user_qq_dao.advance_cursor(session, account.id, group_id, message_seq=MESSAGE_SEQ, notice_at=now, now=now)
        message_id = await raw_message_dao.insert_ignore_duplicate(
            session,
            user.id,
            {
                "group_id": group_id,
                "message_id": MESSAGE_ID,
                "message_seq": MESSAGE_SEQ,
                "sender_id": SENDER_ID,
                "sender_name": "",
                "sent_at": now,
                "segments": [],
                "plain_text": message_text,
                "prefilter_result": PrefilterResult.DIRECT,
                "is_processed": True,
                "gmt_create": now,
                "gmt_modified": now,
            },
        )
        assert message_id is not None
        pending = await item_dao.insert_item(
            session, _item(user.id, group_id, tenant.pending_title, summary, ItemStatus.PENDING, tenant.start_at, now)
        )
        archived = await item_dao.insert_item(
            session, _item(user.id, group_id, tenant.archived_title, summary, ItemStatus.IGNORED, tenant.start_at, now)
        )
        await item_dao.add_sources(session, user.id, pending.id, [message_id], now)
        feedback = Feedback(
            user_id=user.id,
            item_id=pending.id,
            verdict=FeedbackVerdict.RELEVANT,
            source_text=feedback_text,
            expected={},
        )
        feedback.gmt_create = now
        await feedback_dao.insert_feedback(session, feedback)
        session.add(
            NotificationLog(
                user_id=user.id,
                dedup_key=f"immediate:{pending.id}:0:email",
                item_id=pending.id,
                channel=NotifyChannel.EMAIL,
                kind=NotifyKind.IMMEDIATE,
                result=NotifyResult.FAILED,
                error=log_error,
                attempts=1,
                gmt_create=now,
                gmt_modified=now,
            )
        )
        usage = LlmUsage(
            user_id=user.id,
            day=datetime.now().strftime(USAGE_DAY_FORMAT),
            model="m",
            cost_micro_usd=USAGE_COST_MICRO_USD,
            gmt_create=now,
        )
        await llm_usage_dao.insert_usage(session, usage)
        await user_setting_dao.upsert_value(session, user.id, UserSettingKey.MAIL_TO, mail_to, now)
        await profile_dao.upsert_profile(session, user.id, ProfileConfig(interests=[interest]), now)
        await user_dao.set_calendar_token_hash(session, user.id, token_digest(tenant.calendar_token), now)
        entry = BulkBatchItem(
            item_id=archived.id,
            previous_status=ItemStatus.PENDING,
            previous_is_relevant=True,
            applied_status=ItemStatus.IGNORED,
            applied_is_relevant=True,
            applied_modified=now,
        )
        batch = BulkBatch(
            user_id=user.id, verdict=FeedbackVerdict.IRRELEVANT, changed_count=1, gmt_create=now, gmt_modified=now
        )
        await bulk_dao.insert_batch(session, batch, [entry])
        for platform in StudyPlatform:
            common = {"user_id": user.id, "platform": platform, "gmt_create": now, "gmt_modified": now}
            session.add(StudyAccount(state=StudyAccountState.OK, state_changed_at=now, bound_at=now, **common))
            session.add(
                StudyTask(
                    external_key=tenant.course_key,
                    course_key=tenant.course_key,
                    course_name=course_name,
                    title=tenant.task_title,
                    state=StudyTaskState.TODO,
                    deadline_at=tenant.start_at,
                    **common,
                )
            )
        await session.commit()
        tenant.pending_item_id, tenant.archived_item_id, tenant.batch_id = pending.id, archived.id, batch.id
    return tenant


def _item(
    user_id: int, group_id: int, title: str, summary: str, status: ItemStatus, start_at: int, now: int
) -> NoticeItem:
    return NoticeItem(
        user_id=user_id,
        title=title,
        summary=summary,
        category=ItemCategory.MEETING,
        urgency=Urgency.DIGEST,
        status=status,
        start_at=start_at,
        fingerprint=secrets.token_hex(MARKER_BYTES),
        group_id=group_id,
        confidence=1.0,
        is_relevant=True,
        gmt_create=now,
        gmt_modified=now,
    )


TENANT_TABLES = (
    GroupInfo,
    UserQq,
    RawMessage,
    NoticeItem,
    Feedback,
    LlmUsage,
    NotificationLog,
    UserSetting,
    UserProfile,
    AuthToken,
    BulkBatch,
    StudyAccount,
    StudyTask,
)
"""带 ``user_id`` 列的业务表与个人表。"""


async def snapshot(session_factory: SessionFactory, user_id: int) -> dict[str, list[str]]:
    """一个用户在库里的全部数据（账号行、各业务表、事务来源），用来比较前后是否有变化。"""
    tables: dict[str, list[str]] = {}
    async with session_factory() as session:
        for model in TENANT_TABLES:
            table = model.__table__
            rows = (await session.execute(select(table).where(table.c.user_id == user_id))).mappings().all()
            tables[table.name] = sorted(repr(sorted(dict(row).items())) for row in rows)
        groups = await session.execute(select(UserQqGroup.__table__).join(UserQq).where(UserQq.user_id == user_id))
        tables["user_qq_group"] = sorted(repr(sorted(dict(row).items())) for row in groups.mappings().all())
        sources = await session.execute(
            select(ItemSource.__table__).join(NoticeItem).where(NoticeItem.user_id == user_id)
        )
        tables["item_source"] = sorted(repr(sorted(dict(row).items())) for row in sources.mappings().all())
        entries = await session.execute(
            select(BulkBatchItem.__table__).join(NoticeItem).where(NoticeItem.user_id == user_id)
        )
        tables["bulk_batch_item"] = sorted(repr(sorted(dict(row).items())) for row in entries.mappings().all())
        account = await session.execute(select(AppUser.__table__).where(AppUser.id == user_id))
        tables["app_user"] = [repr(sorted(dict(row).items())) for row in account.mappings().all()]
    return tables


# ---------------------------------------------------------------- 夹具


@dataclass(slots=True)
class IsolationEnv:
    context: AppContext
    alice: Tenant
    bob: Tenant
    alice_client: httpx.AsyncClient
    alice_csrf: str
    bob_client: httpx.AsyncClient
    study: FakeStudyPlatform
    """假的学习平台：绑定、扫码、同步都不发真实请求。"""


@pytest.fixture(autouse=True)
def fresh_limiters(monkeypatch: pytest.MonkeyPatch) -> None:
    isolate_rate_limiters(monkeypatch)


@pytest.fixture
async def env(
    tmp_path, database_url: str, session_factory: SessionFactory, owner_user: TestUser, make_user: MakeUser
) -> AsyncIterator[IsolationEnv]:
    """owner 之外再建两个普通用户，各写一整套数据，各一个已登录的客户端（同一个应用）。"""
    settings = make_settings(tmp_path, database_url=database_url)
    study = FakeStudyPlatform()
    context = build_context(
        settings,
        completer=ScriptedCompleter(["{}"]),
        notifiers=[],
        operator_id=owner_user.id,
        study_client_factory=study,
    )
    alice_user = await make_user(username="alice", email=ALICE_EMAIL)
    bob_user = await make_user(username="bob", email=BOB_EMAIL)
    alice = await seed_tenant(session_factory, alice_user, ALICE_GROUP_ID, "alice")
    bob = await seed_tenant(session_factory, bob_user, BOB_GROUP_ID, "bob")
    app = create_app(context)
    try:
        async with (
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=TEST_BASE_URL) as alice_client,
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=TEST_BASE_URL) as bob_client,
        ):
            alice_csrf = await login_as(alice_client, alice.user)
            await login_as(bob_client, bob.user)
            yield IsolationEnv(context, alice, bob, alice_client, alice_csrf, bob_client, study)
    finally:
        await context.close()


def assert_no_leak(body: str, other: Tenant, where: str) -> None:
    leaked = [text for text in other.markers if text in body]
    assert not leaked, f"{where} 出现了 {other.user.username} 的数据：{leaked}"


def assert_not_login_redirect(response: httpx.Response, where: str) -> None:
    location = response.headers.get("location", "")
    assert not (response.status_code == HTTP_SEE_OTHER and location.startswith(LOGIN_PATH)), f"{where} 掉线了"


# ---------------------------------------------------------------- 路由表核对


async def test_route_table_is_fully_classified(env: IsolationEnv) -> None:
    routes = list_route_keys(env.alice_client._transport.app)  # noqa: SLF001 - 取被测应用
    classified = (
        ID_ROUTES
        | BULK_ROUTES
        | READ_ROUTES
        | STUDY_READ_ROUTES
        | set(STUDY_WRITE_ROUTES)
        | {DELETE_ROUTE}
        | set(WRITE_FORMS)
        | set(CREDENTIAL_WRITE_ROUTES)
        | set(NOT_APPLICABLE)
        | {key for key in routes if key[1].startswith((QQ_PREFIX, ADMIN_PREFIX))}
    )
    assert routes - classified == set(), "新路由没有归类，先决定它属于哪一类并补上隔离断言"
    assert classified - routes == set(), "分类里有已经不存在的路由"


# ---------------------------------------------------------------- 带 id / token 的路由


async def test_other_tenant_items_are_404_and_unchanged(env: IsolationEnv) -> None:
    before = await snapshot(env.context.session_factory, env.bob.user.id)
    client, csrf = env.alice_client, env.alice_csrf
    missing = await client.get(f"/items/{MISSING_ITEM_ID}")
    assert missing.status_code == HTTP_NOT_FOUND
    for item_id in (env.bob.pending_item_id, env.bob.archived_item_id):
        response = await client.get(f"/items/{item_id}")
        assert response.status_code == HTTP_NOT_FOUND
        # 「不是你的」与「不存在」完全一样，不泄露别人的事务是否存在
        assert response.text == missing.text
        for verdict in FeedbackVerdict:
            form = {"csrf_token": csrf, "verdict": verdict.value, "title": CORRECTED_TITLE}
            posted = await client.post(f"/items/{item_id}/feedback", data=form)
            assert posted.status_code == HTTP_NOT_FOUND, verdict
            assert_no_leak(posted.text, env.bob, f"给 bob 的事务提交 {verdict} 反馈")
        for action, form in ITEM_STATE_FORMS.items():
            posted = await client.post(f"/items/{item_id}/{action}", data={"csrf_token": csrf, **form})
            absent = await client.post(f"/items/{MISSING_ITEM_ID}/{action}", data={"csrf_token": csrf, **form})
            assert posted.status_code == absent.status_code == HTTP_NOT_FOUND, action
            assert posted.text == absent.text, action
    assert await snapshot(env.context.session_factory, env.bob.user.id) == before
    # 对照：alice 自己的事务可以看、可以反馈
    own = await client.get(f"/items/{env.alice.pending_item_id}")
    assert own.status_code == HTTP_OK and env.alice.pending_title in own.text
    assert_no_leak(own.text, env.bob, "alice 的事务详情")
    form = {"csrf_token": csrf, "verdict": FeedbackVerdict.RELEVANT.value}
    assert (await client.post(f"/items/{env.alice.pending_item_id}/feedback", data=form)).status_code == HTTP_SEE_OTHER


async def test_other_tenant_group_tier_is_404_and_unchanged(env: IsolationEnv) -> None:
    before = await snapshot(env.context.session_factory, env.bob.user.id)
    for tier in GroupTier:
        form = {"csrf_token": env.alice_csrf, "tier": tier.value}
        response = await env.alice_client.post(f"/groups/{env.bob.group_id}/tier", data=form)
        assert response.status_code == HTTP_NOT_FOUND, tier
    assert await snapshot(env.context.session_factory, env.bob.user.id) == before
    form = {"csrf_token": env.alice_csrf, "tier": GroupTier.IGNORE.value}
    assert (await env.alice_client.post(f"/groups/{env.alice.group_id}/tier", data=form)).status_code == HTTP_SEE_OTHER


async def test_bulk_routes_reject_or_skip_other_tenant(env: IsolationEnv) -> None:
    before = await snapshot(env.context.session_factory, env.bob.user.id)
    alice_before = await snapshot(env.context.session_factory, env.alice.user.id)
    client, alice, bob = env.alice_client, env.alice, env.bob
    base = {"csrf_token": env.alice_csrf}
    items = {**base, "action": BulkAction.IRRELEVANT.value, "scope": ListScope.ITEMS.value}
    snooze = {"preset": SnoozePreset.TOMORROW.value}
    states = [{**items, **snooze, "action": action.value} for action in BulkAction if action not in BULK_VERDICTS]
    mixed_ids = [str(alice.pending_item_id), str(bob.pending_item_id)]
    named = [
        ("/items/bulk", {**items, "item_ids": mixed_ids}),
        *(("/items/bulk", {**form, "item_ids": mixed_ids}) for form in states),
        ("/items/bulk/undo", {**items, "batch_id": str(bob.batch_id)}),
        ("/groups/bulk", {**base, "group_ids": [str(alice.group_id), str(bob.group_id)], "target_tier": "ignore"}),
    ]
    for path, form in named:
        response = await client.post(path, data=form)
        assert response.status_code == HTTP_NOT_FOUND, path
        assert_no_leak(response.text, bob, path)
    # 点名的里混有别人的 id：整批不执行，自己的那条也不变
    assert await snapshot(env.context.session_factory, alice.user.id) == alice_before
    preview = await client.post("/groups/bulk/preview", data={**base, "target_tier": "ignore"})
    assert preview.status_code == HTTP_OK and any(text in preview.text for text in alice.markers)
    assert_no_leak(preview.text, bob, "按筛选批量的确认页")
    for path, form in (
        ("/groups/bulk/filtered", {**base, "target_tier": "ignore"}),
        *(("/items/bulk", {**form, "select_all": "true"}) for form in states),
        ("/items/bulk", {**items, "select_all": "true"}),
        ("/items/bulk/undo", {**items, "batch_id": str(alice.batch_id)}),
    ):
        assert (await client.post(path, data=form)).status_code == HTTP_SEE_OTHER, path
    assert await snapshot(env.context.session_factory, alice.user.id) != alice_before
    assert await snapshot(env.context.session_factory, bob.user.id) == before


async def test_calendar_feed_only_exports_token_owner(env: IsolationEnv) -> None:
    own = await env.alice_client.get(f"/calendar/{env.alice.calendar_token}.ics")
    assert own.status_code == HTTP_OK and env.alice.pending_title in own.text
    assert_no_leak(own.text, env.bob, "alice 的 ICS")
    guessed = await env.alice_client.get(f"/calendar/{secrets.token_urlsafe(TEST_SECRET_BYTES)}.ics")
    assert guessed.status_code == HTTP_NOT_FOUND
    bob_feed = await env.bob_client.get(f"/calendar/{env.bob.calendar_token}.ics")
    assert bob_feed.status_code == HTTP_OK and env.bob.pending_title in bob_feed.text
    assert_no_leak(bob_feed.text, env.alice, "bob 的 ICS")


# ---------------------------------------------------------------- 列表、搜索、统计、导出


async def _set_reading_pane(context: AppContext, user_id: int, pane: ReadingPane) -> None:
    async with context.session_factory() as session:
        await user_setting_dao.upsert_value(session, user_id, UserSettingKey.READING_PANE, pane.value, now_millis())
        await session.commit()


def _local_day(context: AppContext, millis: int) -> str:
    return datetime.fromtimestamp(millis / MILLIS_PER_SECOND, context.settings.tz).date().isoformat()


@pytest.mark.parametrize("pane", list(ReadingPane))
async def test_lists_search_and_stats_show_only_own_data(env: IsolationEnv, pane: ReadingPane) -> None:
    await _set_reading_pane(env.context, env.alice.user.id, pane)
    client, alice, bob = env.alice_client, env.alice, env.bob
    day = _local_day(env.context, alice.start_at)
    # 能确定出现 alice 自己事务的页面：同时断言自己的数据在，证明页面确实在展示这类数据
    must_show_own = {
        "/inbox": alice.pending_title,
        "/items": alice.pending_title,
        f"/items?status={ItemStatus.IGNORED.value}": alice.archived_title,
        "/archive": alice.archived_title,
        f"/search?q={alice.pending_title}": alice.pending_title,
        f"/calendar?view={CalendarView.WEEK.value}&date={day}": alice.pending_title,
        f"/calendar?view={CalendarView.AGENDA.value}&date={day}": alice.pending_title,
        "/groups": alice.group_name,
    }
    other_pages = [
        "/today",
        f"/inbox?item={bob.pending_item_id}",
        f"/items?item={bob.pending_item_id}",
        f"/archive?item={bob.archived_item_id}",
        f"/today?item={bob.pending_item_id}",
        f"/starred?item={bob.pending_item_id}",
        f"/snoozed?item={bob.pending_item_id}",
        "/panel",
        "/items/new",
        "/account",
        "/account/password",
        "/account/totp",
        *(f"/account?tab={tab.value}" for tab in AccountTab),
        *(f"/settings?tab={tab.value}" for tab in SettingsTab),
    ]
    for path, own_text in must_show_own.items():
        response = await client.get(path)
        assert response.status_code == HTTP_OK, path
        assert own_text in response.text, path
        assert_no_leak(response.text, bob, path)
    for path in other_pages:
        response = await client.get(path)
        assert response.status_code == HTTP_OK, path
        assert_no_leak(response.text, bob, path)
    for keyword in (bob.pending_title, bob.summary):
        # 搜索页会回显关键词本身，去掉回显后再查有没有 bob 的数据
        response = await client.get("/search", params={"q": keyword})
        assert response.status_code == HTTP_OK
        assert_no_leak(response.text.replace(keyword, ""), bob, f"搜索 {keyword}")
    home = await client.get("/")
    assert home.status_code == HTTP_SEE_OTHER and not home.headers["location"].startswith(LOGIN_PATH)


async def test_profile_and_settings_pages_show_own_values(env: IsolationEnv) -> None:
    profile = await env.alice_client.get(f"/settings?tab={SettingsTab.PROFILE.value}")
    assert env.alice.interest in profile.text
    mail = await env.alice_client.get(f"/settings?tab={SettingsTab.MAIL.value}")
    assert env.alice.mail_to in mail.text
    assert_no_leak(profile.text + mail.text, env.bob, "设置页")


async def test_export_contains_only_own_data(env: IsolationEnv) -> None:
    response = await env.alice_client.post("/account/export", data={"csrf_token": env.alice_csrf})
    assert response.status_code == HTTP_OK
    payload = json.loads(response.text)
    assert env.alice.pending_title in response.text and env.alice.group_name in response.text
    assert_no_leak(json.dumps(payload, ensure_ascii=False), env.bob, "alice 的导出")
    tasks = [(section["platform"], task["title"]) for section in payload["study"] for task in section["tasks"]]
    assert tasks == [(platform.value, env.alice.task_title) for platform in StudyPlatform]


# ---------------------------------------------------------------- 作业监督


@pytest.mark.parametrize("platform", list(StudyPlatform))
async def test_study_pages_show_only_own_tasks(env: IsolationEnv, platform: StudyPlatform) -> None:
    client, alice, bob = env.alice_client, env.alice, env.bob
    path = f"/study/{platform.value}"
    for view in PLATFORM_VIEWS[platform]:
        await env.context.user_settings.set_study_view(alice.user.id, platform, view)
        page = await client.get(path)
        assert page.status_code == HTTP_OK and alice.task_title in page.text, view
        assert_no_leak(page.text, bob, f"{path}（{view}）")
        for status in StudyTaskFilter:
            # 课程键是别人的：按空结果处理，不显示也不报错
            other = await client.get(path, params={"status": status.value, "course": bob.course_key})
            assert other.status_code == HTTP_OK, status
            assert_no_leak(other.text.replace(bob.course_key, ""), bob, f"{path} 看 bob 的课程")
    for suffix in ("/account", "/status"):
        response = await client.get(f"{path}{suffix}")
        assert response.status_code == HTTP_OK, suffix
        assert_no_leak(response.text, bob, f"{path}{suffix}")


async def _wait_study_idle(env: IsolationEnv, user_id: int) -> None:
    async with asyncio.timeout(STUDY_WAIT_SECONDS):
        while any(env.context.study_sync.is_running(user_id, platform) for platform in StudyPlatform):
            await asyncio.sleep(STUDY_WAIT_STEP_SECONDS)


async def test_study_writes_never_touch_other_tenant(env: IsolationEnv) -> None:
    before = await snapshot(env.context.session_factory, env.bob.user.id)
    client, alice_id = env.alice_client, env.alice.user.id
    credential = make_credential()
    forms = {
        "/study/{platform}/view": {"view": "courses"},
        "/study/{platform}/bind": {
            "account": credential.account,
            "password": credential.password,
            "consent": CHECKBOX_ON,
        },
    }
    for method, template in STUDY_WRITE_ROUTES:
        for platform in StudyPlatform:
            path = template.format(platform=platform.value)
            data = {"csrf_token": env.alice_csrf, **forms.get(template, {})}
            response = await client.request(method, path, data=data)
            assert response.status_code == HTTP_SEE_OTHER, path
            assert_not_login_redirect(response, path)
            await _wait_study_idle(env, alice_id)
    assert env.study.logins and env.study.qr_starts
    alice_rows = await snapshot(env.context.session_factory, alice_id)
    assert alice_rows["study_account"] == [] and alice_rows["study_task"] == []
    assert await snapshot(env.context.session_factory, env.bob.user.id) == before


async def test_study_qr_belongs_to_the_user_who_asked(env: IsolationEnv) -> None:
    form = {"csrf_token": env.alice_csrf}
    assert (await env.alice_client.post("/study/chaoxing/qr", data=form)).status_code == HTTP_SEE_OTHER
    own = await env.alice_client.get("/study/chaoxing/qr/image")
    assert own.status_code == HTTP_OK and own.content == FAKE_PNG
    for path in ("/study/chaoxing/qr/image", "/study/chaoxing/qr/status"):
        assert (await env.bob_client.get(path)).status_code == HTTP_NOT_FOUND, path


# ---------------------------------------------------------------- 只写自己的表单


async def test_own_writes_never_touch_other_tenant(env: IsolationEnv) -> None:
    before = await snapshot(env.context.session_factory, env.bob.user.id)
    client, csrf = env.alice_client, env.alice_csrf
    for (method, path), build in WRITE_FORMS.items():
        response = await client.request(method, path, data=build(csrf))
        assert response.status_code < HTTP_SERVER_ERROR, path
        assert_not_login_redirect(response, path)
        assert_no_leak(response.text, env.bob, path)
    alice = env.alice.user
    new_plain = secrets.token_urlsafe(TEST_SECRET_BYTES)
    credential_forms: dict[RouteKey, dict[str, str]] = {
        ("POST", "/account/totp/disable"): {"csrf_token": csrf, "current_password": alice.password},
        ("POST", "/account/password"): {
            "csrf_token": csrf,
            "current_password": alice.password,
            "password": new_plain,
            "password_confirm": new_plain,
        },
    }
    assert tuple(credential_forms) == CREDENTIAL_WRITE_ROUTES
    # 想把邮箱改成 bob 的：被拒，bob 的账号不受影响
    taken = {"csrf_token": csrf, "email": BOB_EMAIL, "current_password": alice.password}
    assert (await client.post("/account/profile", data=taken)).status_code == HTTP_BAD_REQUEST
    for (method, path), form in credential_forms.items():
        response = await client.request(method, path, data=form)
        assert response.status_code < HTTP_SERVER_ERROR, path
    assert await snapshot(env.context.session_factory, env.bob.user.id) == before
    # alice 的写入确实落到了她自己名下
    async with env.context.session_factory() as session:
        assert await user_setting_dao.get_value(session, alice.id, UserSettingKey.MAIL_TO) == "alice-new@example.com"
        row = await user_dao.get_user(session, alice.id)
        assert row is not None and row.nickname == "alice-new"


async def _legacy_slot_row(session_factory: SessionFactory) -> dict[str, object]:
    async with session_factory() as session:
        slot = await session.get(QqSlot, LEGACY_SLOT_ID)
        assert slot is not None
        return {column.name: getattr(slot, column.name) for column in QqSlot.__table__.columns}


async def test_qq_routes_without_slot_never_reach_others_slot(
    env: IsolationEnv, owner_user: TestUser, unreachable_llbot: UnreachableLlbot, monkeypatch: pytest.MonkeyPatch
) -> None:
    """alice 没有槽位，owner 占着 0 号：alice 走遍 ``/qq*`` 的每条路由，0 号槽位那一行与它的 LLBot 都没有被碰到。

    路由从路由表里枚举：新增的 ``/qq*`` 路由默认按「要运行时」断言，不符合时要在 ``QQ_STATUS_EXCEPTIONS`` 里写明。
    """
    monkeypatch.setattr(qq_routes, "slot_request_limiter", CooldownLimiter(SLOT_REQUEST_COOLDOWN_SECONDS))
    # 产品默认不开放申请；这里要让 alice 真的排上队
    await env.context.system_settings.set_hosted_slots_enabled(True)
    runtime = await bind_legacy_slot(env.context, owner_user.id)
    before = await _legacy_slot_row(env.context.session_factory)
    routes = list_route_keys(env.alice_client._transport.app)  # noqa: SLF001 - 取被测应用
    qq_route_keys = sorted(key for key in routes if key[1].startswith(QQ_PREFIX))
    assert set(QQ_STATUS_EXCEPTIONS) | QQ_SLOT_ACTIONS <= set(qq_route_keys)
    for key in qq_route_keys:
        method, path = key
        response = await env.alice_client.request(method, path, data={"csrf_token": env.alice_csrf})
        default_status = HTTP_CONFLICT if method == "GET" else HTTP_SEE_OTHER
        assert response.status_code == QQ_STATUS_EXCEPTIONS.get(key, default_status), path
        if response.status_code == HTTP_SEE_OTHER and key not in QQ_SLOT_ACTIONS:
            assert response.headers["location"] == QQ_NO_RUNTIME_LOCATION, path
    assert unreachable_llbot.requests == []
    assert await _legacy_slot_row(env.context.session_factory) == before
    assert runtime_of(env.context, owner_user.id) is runtime
    # alice 申请过开通，但 0 号不参与分配：她只是在排队，没有得到任何槽位
    assert runtime_of(env.context, env.alice.user.id) is None
    view = await env.context.slots.view_for_user(env.alice.user.id)
    assert not view.has_slot and view.queue_position == 1


# ---------------------------------------------------------------- 注销


async def _count_rows(session_factory: SessionFactory, user_id: int) -> dict[str, int]:
    tables = await snapshot(session_factory, user_id)
    return {name: len(rows) for name, rows in tables.items()}


async def test_deleting_account_keeps_other_tenant(env: IsolationEnv) -> None:
    before = await snapshot(env.context.session_factory, env.bob.user.id)
    form = {"csrf_token": env.alice_csrf, "current_password": env.alice.user.password}
    response = await env.alice_client.post("/account/delete", data=form)
    assert response.status_code == HTTP_SEE_OTHER
    assert all(count == 0 for count in (await _count_rows(env.context.session_factory, env.alice.user.id)).values())
    assert await snapshot(env.context.session_factory, env.bob.user.id) == before
    detail = await env.bob_client.get(f"/items/{env.bob.pending_item_id}")
    assert detail.status_code == HTTP_OK and env.bob.pending_title in detail.text
    feed = await env.bob_client.get(f"/calendar/{env.bob.calendar_token}.ics")
    assert feed.status_code == HTTP_OK and env.bob.pending_title in feed.text
    # alice 的订阅地址随账号一起失效
    gone = await env.bob_client.get(f"/calendar/{env.alice.calendar_token}.ics")
    assert gone.status_code == HTTP_NOT_FOUND
