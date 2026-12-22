"""「QQ 接入」页按槽位分支：每种状态的页面、开通 / 取消 / 恢复、轮询，以及只操作自己槽位的隔离。

槽位状态与边车状态用替身给出，不依赖槽位生命周期的实现；LLBot 用 ``slot_env`` 的假网关。
文末「真实槽位服务」一组走 ``SlotService`` 的实现。
"""

import json
import re
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

import httpx
import pytest

from note_cue.api import qq_routes
from note_cue.api.app import create_app
from note_cue.api.security import CooldownLimiter
from note_cue.app_context import AppContext
from note_cue.clock import now_millis
from note_cue.consts.auth_consts import Role
from note_cue.consts.qq_consts import QqAccountNotice
from note_cue.consts.qq_device_consts import (
    DEVICE_CHANGE_PATH,
    PASSWORD_CANCEL_ROUTE,
    PASSWORD_CAPTCHA_ROUTE,
    PASSWORD_LOGIN_ROUTE,
    PASSWORD_NEW_DEVICE_ROUTE,
    PASSWORD_STATUS_ROUTE,
)
from note_cue.consts.qq_slot_consts import (
    SLOT_CANCEL_ROUTE,
    SLOT_REQUEST_ROUTE,
    SLOT_RESUME_ROUTE,
    SLOT_STATUS_ROUTE,
    QqSlotNotice,
    QqSlotPanel,
)
from note_cue.consts.setting_consts import UserSettingKey
from note_cue.consts.slot_consts import (
    SIDECAR_STALE_SECONDS,
    SLOT_REQUEST_COOLDOWN_SECONDS,
    SidecarState,
    SlotRequestOutcome,
    SlotState,
    SlotStep,
)
from note_cue.consts.time_consts import MILLIS_PER_SECOND
from note_cue.dao import user_setting_dao
from note_cue.manager.egress_sidecar import SidecarConfigError, SidecarStatus
from note_cue.manager.llbot_client import LlbotUnreachableError
from note_cue.service.errors import InvalidInputError
from note_cue.service.slot_egress_service import SIDECAR_STATE_HINTS
from note_cue.service.slot_service import (
    HostedSlotsClosedError,
    SlotBusyError,
    SlotOperationError,
    UserSlotsView,
    UserSlotView,
)
from tests.conftest import TEST_BASE_URL
from tests.fakes import TestUser, login_as
from tests.fakes_llbot import FAKE_QRCODE, bind_legacy_slot
from tests.test_web import INLINE_SCRIPT_PATTERN, INLINE_STYLE_PATTERN

UIN = "1234567890"
PANEL_PATTERN = re.compile(r'data-slot-panel="([a-z_]+)"')
SNAPSHOT_PATTERN = re.compile(r"data-slot-snapshot='([^']+)'")
FORM_ACTION_PATTERN = re.compile(r'action="(/qq[^"]*)"')
WIZARD_MARKER = "data-current-step"
EGRESS_MARKER = "data-qq-egress"
LEGACY_EGRESS_TEXT = "QQ 连接不走代理"
MAINTENANCE_TEXT = "槽位维护中，请联系管理员"
HOSTED_CLOSED_TEXT = "这个站点暂不提供 QQ 托管"
EGRESS_FAULT_TEXT = "出口边车异常，等待运维处理"
ASSIGNED = UserSlotView(slot_id=1, ordinal=1, state=SlotState.ASSIGNED, has_egress=True)
SUSPENDED = UserSlotView(slot_id=1, ordinal=1, state=SlotState.SUSPENDED, has_egress=True)
LEGACY = UserSlotView(slot_id=0, ordinal=1, state=SlotState.ASSIGNED)
PASSWORD_ROUTES = ("/qq/password", "/qq/password/clear")
RUNTIME_POST_ROUTES = (
    "/qq/token",
    "/qq/qrcode/refresh",
    "/qq/quick-login",
    "/qq/logout",
    DEVICE_CHANGE_PATH,
    PASSWORD_LOGIN_ROUTE,
    PASSWORD_CAPTCHA_ROUTE,
    PASSWORD_NEW_DEVICE_ROUTE,
    PASSWORD_CANCEL_ROUTE,
)
RUNTIME_POLL_ROUTES = ("/qq/status", PASSWORD_STATUS_ROUTE)


def _sidecar(state: SidecarState | None = SidecarState.DIRECT, age_seconds: int = 0) -> SidecarStatus:
    checked_at = now_millis() - age_seconds * MILLIS_PER_SECOND
    return SidecarStatus(state, "direct", "", "", "", checked_at, checked_at)


@dataclass
class SlotStub:
    """槽位服务与边车状态的替身：按用户给出状态，记录动作。"""

    views: dict[int, UserSlotView] = field(default_factory=dict)
    sidecar: SidecarStatus | None = field(default_factory=_sidecar)
    outcome: SlotRequestOutcome = SlotRequestOutcome.ASSIGNED
    is_cancelled: bool = True
    is_request_open: bool = True
    request_error: Exception | None = None
    resume_error: Exception | None = None
    calls: list[tuple[str, int]] = field(default_factory=list)

    async def views_for_user(self, user_id: int) -> UserSlotsView:
        view = self.views.get(user_id, UserSlotView())
        return UserSlotsView(
            slots=(view,) if view.has_slot else (),
            limit=1,
            is_request_open=self.is_request_open,
            queue_position=view.queue_position,
            queue_length=view.queue_length,
        )

    async def request_slot(self, user_id: int) -> SlotRequestOutcome:
        self.calls.append(("request", user_id))
        if self.request_error is not None:
            raise self.request_error
        return self.outcome

    async def cancel_request(self, user_id: int) -> bool:
        self.calls.append(("cancel", user_id))
        return self.is_cancelled

    async def resume(self, user_id: int, ordinal: int | None = None) -> None:
        self.calls.append(("resume", user_id))
        if self.resume_error is not None:
            raise self.resume_error

    async def sidecar_status(self, user_id: int, ordinal: int | None = None) -> SidecarStatus | None:
        return self.sidecar

    def install(self, context: AppContext, monkeypatch: pytest.MonkeyPatch) -> None:
        for name in ("views_for_user", "request_slot", "cancel_request", "resume"):
            monkeypatch.setattr(context.slots, name, getattr(self, name))
        monkeypatch.setattr(context.slot_egress, "sidecar_status", self.sidecar_status)


@asynccontextmanager
async def _browser(context: AppContext, user: TestUser) -> AsyncIterator[tuple[httpx.AsyncClient, str]]:
    transport = httpx.ASGITransport(app=create_app(context))
    async with httpx.AsyncClient(transport=transport, base_url=TEST_BASE_URL) as client:
        yield client, await login_as(client, user)


@pytest.fixture(autouse=True)
def fresh_cooldown(monkeypatch: pytest.MonkeyPatch) -> None:
    """冷却是模块级单例，用户 id 在测试之间会重复，每个测试换新的。"""
    monkeypatch.setattr(qq_routes, "slot_request_limiter", CooldownLimiter(SLOT_REQUEST_COOLDOWN_SECONDS))


@pytest.fixture
def stub() -> SlotStub:
    return SlotStub()


@dataclass
class PageEnv:
    """一个占着 1 号槽位的普通用户；``stub.views`` 决定页面看到的状态。"""

    client: httpx.AsyncClient
    csrf: str
    user: TestUser
    context: AppContext
    llbot: object
    stub: SlotStub

    async def page(self, view: UserSlotView, query: str = "") -> str:
        self.stub.views[self.user.id] = view
        response = await self.client.get(f"/qq{query}")
        assert response.status_code == 200
        text = response.text
        assert INLINE_SCRIPT_PATTERN.search(text) is None and INLINE_STYLE_PATTERN.search(text) is None
        assert EGRESS_MARKER in text
        return text

    async def post(self, path: str, **fields: str) -> httpx.Response:
        return await self.client.post(path, data={"csrf_token": self.csrf, **fields})


@pytest.fixture
async def env(slot_env, make_slot_user, stub: SlotStub, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[PageEnv]:
    slots = slot_env(1)
    context = await slots.open_context()
    user = await make_slot_user(context, 1, username="alice", role=Role.USER, start=True)
    stub.install(context, monkeypatch)
    async with _browser(context, user) as (client, csrf):
        yield PageEnv(client, csrf, user, context, slots.llbot[1], stub)


def _panel(page: str) -> str | None:
    match = PANEL_PATTERN.search(page)
    return match[1] if match else None


# ---------------- 页面分支表 ----------------


async def test_apply_page_states_the_risks(env: PageEnv) -> None:
    page = await env.page(UserSlotView())
    assert _panel(page) == QqSlotPanel.APPLY and FORM_ACTION_PATTERN.findall(page) == [SLOT_REQUEST_ROUTE]
    assert "QQ 登录会话保存在服务器上" in page and "部署这台服务器的人技术上能接触到" in page
    assert "风控" in page and "同一台服务器上会登录多个 QQ 号" in page and "自备 Auth Token" in page
    assert "只有你自己能看到" not in page and "data-slot-poll-seconds" not in page
    assert env.llbot.requests == []


async def test_queued_page(env: PageEnv) -> None:
    page = await env.page(UserSlotView(queue_position=2, queue_length=5))
    assert _panel(page) == QqSlotPanel.QUEUED and "排在第 2 位，共 5 人" in page
    assert FORM_ACTION_PATTERN.findall(page) == [SLOT_CANCEL_ROUTE] and "data-slot-poll-seconds" in page


async def test_provisioning_page_polls_and_snapshot_matches_status(env: PageEnv) -> None:
    page = await env.page(UserSlotView(slot_id=1, ordinal=1, state=SlotState.PROVISIONING, has_egress=True))
    assert _panel(page) == QqSlotPanel.PREPARING and "正在准备你的 QQ 槽位" in page
    assert FORM_ACTION_PATTERN.findall(page) == [] and "data-slot-poll-seconds" in page
    response = await env.client.get(SLOT_STATUS_ROUTE)
    assert response.headers["cache-control"] == "no-store"
    # 页面里的快照与轮询接口一致，否则会一直刷新
    assert json.loads(SNAPSHOT_PATTERN.search(page)[1]) == response.json()
    assert response.json() == {
        "state": "provisioning",
        "queue_position": None,
        "queue_length": 0,
        "has_fault": False,
        "is_running": True,
    }


async def test_suspended_page_and_reclaim_date(env: PageEnv) -> None:
    page = await env.page(UserSlotView(slot_id=1, ordinal=1, state=SlotState.SUSPENDED, has_egress=True))
    assert _panel(page) == QqSlotPanel.SUSPENDED and "因长期未使用已暂停，数据保留" in page
    assert FORM_ACTION_PATTERN.findall(page) == [SLOT_RESUME_ROUTE] and "之后回收" not in page
    view = UserSlotView(slot_id=1, ordinal=1, state=SlotState.SUSPENDED, has_egress=True, reclaim_at=1_800_000_000_000)
    assert re.search(r"将在 2027-01-15 \d\d:\d\d 之后回收", await env.page(view))


@pytest.mark.parametrize(
    "view",
    [
        UserSlotView(slot_id=1, ordinal=1, state=SlotState.RECLAIMING, has_egress=True),
        UserSlotView(slot_id=1, ordinal=1, state=SlotState.ASSIGNED, has_egress=True, has_fault=True),
        UserSlotView(slot_id=1, ordinal=1, state=SlotState.PROVISIONING, has_egress=True, has_fault=True),
        UserSlotView(slot_id=1, ordinal=1, state=SlotState.SUSPENDED, has_egress=True, has_fault=True),
        UserSlotView(slot_id=0, ordinal=1, state=SlotState.DISABLED),
    ],
)
async def test_maintenance_page(env: PageEnv, view: UserSlotView) -> None:
    page = await env.page(view)
    assert _panel(page) == QqSlotPanel.MAINTENANCE and MAINTENANCE_TEXT in page
    assert FORM_ACTION_PATTERN.findall(page) == [] and env.llbot.requests == []


async def test_assigned_page_shows_wizard_without_password_card(env: PageEnv) -> None:
    for query in ("", "?step=connect"):
        page = await env.page(ASSIGNED, query)
        assert WIZARD_MARKER in page and 'data-current-step="token"' in page and _panel(page) is None
        assert 'action="/qq/token"' in page and "管理口令" not in page and 'href="/qq?step=connect' not in page
        assert "docker compose" not in page and LEGACY_EGRESS_TEXT not in page and ">直连<" in page


async def test_assigned_but_not_running(env: PageEnv) -> None:
    await env.context.tenants.stop_user(env.user.id)
    page = await env.page(ASSIGNED)
    assert _panel(page) == QqSlotPanel.STARTING and "data-slot-poll-seconds" in page
    assert (await env.client.get(SLOT_STATUS_ROUTE)).json()["is_running"] is False


@pytest.mark.parametrize("break_password", ["wrong", "locked"])
async def test_password_trouble_is_not_the_users_job(env: PageEnv, break_password: str) -> None:
    env.llbot.plain = secrets.token_hex(8)
    if break_password == "locked":  # noqa: S105 -- 场景名
        env.llbot.lock_now()
    page = await env.page(ASSIGNED)
    assert _panel(page) == QqSlotPanel.MAINTENANCE and MAINTENANCE_TEXT in page
    assert 'type="password"' not in page and "口令" not in page
    # 解除锁定时槽位状态不变，靠整页刷新发现
    assert "data-slot-reload-seconds" in page and "data-slot-poll-seconds" not in page


async def test_stale_sidecar_shows_fault_without_touching_llbot(env: PageEnv) -> None:
    env.stub.sidecar = _sidecar(age_seconds=SIDECAR_STALE_SECONDS + 1)
    page = await env.page(ASSIGNED)
    assert _panel(page) == QqSlotPanel.EGRESS_FAULT and EGRESS_FAULT_TEXT in page
    assert "data-slot-reload-seconds" in page and env.llbot.requests == []


async def test_healthy_sidecar_but_unreachable_llbot_shows_fault(env: PageEnv) -> None:
    env.llbot.is_down = True
    page = await env.page(ASSIGNED)
    assert _panel(page) == QqSlotPanel.EGRESS_FAULT and EGRESS_FAULT_TEXT in page and "docker compose" not in page
    # 不带边车的槽位谈不上边车异常
    page = await env.page(UserSlotView(slot_id=1, ordinal=1, state=SlotState.ASSIGNED))
    assert _panel(page) == QqSlotPanel.LLBOT_NOT_READY and LEGACY_EGRESS_TEXT in page


async def test_llbot_answering_but_not_ready_is_not_an_egress_fault(env: PageEnv) -> None:
    env.llbot.default.not_ready_calls = 100
    page = await env.page(ASSIGNED)
    assert _panel(page) == QqSlotPanel.LLBOT_NOT_READY and EGRESS_FAULT_TEXT not in page
    assert "LLBot 的提示" in page and "data-slot-reload-seconds" in page


async def test_every_sidecar_state_has_a_chinese_text(env: PageEnv) -> None:
    for state in SidecarState:
        env.stub.sidecar = _sidecar(state)
        page = await env.page(ASSIGNED)
        assert SIDECAR_STATE_HINTS[state] in page, state
        assert "暂时读不到出口的状态" not in page, state
    for unknown in (_sidecar(None), None):
        env.stub.sidecar = unknown
        assert "暂时读不到出口的状态" in await env.page(ASSIGNED)


async def test_legacy_slot_keeps_password_card(env: PageEnv, make_user) -> None:
    owner = await make_user(role=Role.OWNER, username="owner_x")
    await bind_legacy_slot(env.context, owner.id)
    env.stub.views[owner.id] = LEGACY
    async with _browser(env.context, owner) as (client, csrf):
        page = (await client.get("/qq")).text
        assert WIZARD_MARKER in page and LEGACY_EGRESS_TEXT in page and "管理口令：" in page
        assert 'action="/qq/password"' in (await client.get("/qq?step=connect")).text
        response = await client.post("/qq/password", data={"csrf_token": csrf, "password": secrets.token_hex(8)})
        assert response.headers["location"] == "/qq?notice=password_saved"
        response = await client.post("/qq/password/clear", data={"csrf_token": csrf})
        assert response.headers["location"] == "/qq?notice=password_cleared"
    assert env.llbot.requests == []


# ---------------- 动作 ----------------


@pytest.mark.parametrize("outcome", list(SlotRequestOutcome))
async def test_request_slot_outcomes_and_cooldown(env: PageEnv, outcome: SlotRequestOutcome) -> None:
    env.stub.outcome = outcome
    location = (await env.post(SLOT_REQUEST_ROUTE)).headers["location"]
    assert location == f"/qq?slot_notice={outcome.value}"
    assert 'class="pk-alert-title"' in await env.page(UserSlotView(), location.removeprefix("/qq"))
    response = await env.post(SLOT_REQUEST_ROUTE)
    assert response.headers["location"] == f"/qq?slot_notice={QqSlotNotice.TOO_FREQUENT.value}"
    assert env.stub.calls == [("request", env.user.id)]


async def test_cooldown_is_per_user(env: PageEnv, make_user) -> None:
    await env.post(SLOT_REQUEST_ROUTE)
    other = await make_user(role=Role.USER, username="bob")
    async with _browser(env.context, other) as (client, csrf):
        response = await client.post(SLOT_REQUEST_ROUTE, data={"csrf_token": csrf})
    assert response.headers["location"].endswith(QqSlotNotice.ASSIGNED.value)
    assert env.stub.calls == [("request", env.user.id), ("request", other.id)]


@pytest.mark.parametrize(("is_cancelled", "notice"), [(True, "cancelled"), (False, "not_queued")])
async def test_cancel_request(env: PageEnv, is_cancelled: bool, notice: str) -> None:
    env.stub.is_cancelled = is_cancelled
    assert (await env.post(SLOT_CANCEL_ROUTE)).headers["location"] == f"/qq?slot_notice={notice}"
    assert env.stub.calls == [("cancel", env.user.id)]


@pytest.mark.parametrize(
    ("error", "notice"),
    [
        (None, "resumed"),
        (InvalidInputError("not suspended"), "not_suspended"),
        (LlbotUnreachableError("down"), "resume_failed"),
        (TimeoutError(), "resume_failed"),
        (SlotBusyError("busy"), "slot_busy"),
        (SlotOperationError(1, SlotStep.EGRESS_APPLY), "resume_egress_failed"),
        (SlotOperationError(1, SlotStep.START_INSTANCE), "resume_failed"),
    ],
)
async def test_resume(env: PageEnv, error: Exception | None, notice: str) -> None:
    env.stub.resume_error = error
    assert (await env.post(SLOT_RESUME_ROUTE)).headers["location"] == f"/qq?slot_notice={notice}"
    assert env.stub.calls == [("resume", env.user.id)]


async def test_resume_has_its_own_cooldown(env: PageEnv) -> None:
    """失败的恢复不能连着重试：每次都会启停实例，还要占住槽位锁。冷却按位置计，不挡住开通。"""
    env.stub.views[env.user.id] = SUSPENDED
    env.stub.resume_error = TimeoutError()
    await env.post(SLOT_RESUME_ROUTE)
    location = (await env.post(SLOT_RESUME_ROUTE)).headers["location"]
    assert location == f"/qq?slot_notice={QqSlotNotice.TOO_FREQUENT.value}"
    assert (await env.post(SLOT_REQUEST_ROUTE)).headers["location"].endswith(QqSlotNotice.ASSIGNED.value)
    assert env.stub.calls == [("resume", env.user.id), ("request", env.user.id)]


async def test_hosted_slots_closed(env: PageEnv) -> None:
    """托管开关关着：不给申请按钮；直接提交也只得到说明。已排队的保留，已接入的照常。"""
    env.stub.is_request_open = False
    page = await env.page(UserSlotView())
    assert HOSTED_CLOSED_TEXT in page and FORM_ACTION_PATTERN.findall(page) == []
    page = await env.page(UserSlotView(queue_position=1, queue_length=3))
    assert HOSTED_CLOSED_TEXT in page and "排队位置保留着" in page
    assert FORM_ACTION_PATTERN.findall(page) == [SLOT_CANCEL_ROUTE]
    page = await env.page(ASSIGNED)
    assert WIZARD_MARKER in page and HOSTED_CLOSED_TEXT not in page
    env.stub.request_error = HostedSlotsClosedError("closed")
    location = (await env.post(SLOT_REQUEST_ROUTE)).headers["location"]
    assert location == "/qq?account_notice=hosted_closed"
    assert HOSTED_CLOSED_TEXT in await env.page(ASSIGNED, location.removeprefix("/qq"))


async def test_every_account_notice_renders(env: PageEnv) -> None:
    for notice in QqAccountNotice:
        for view in (UserSlotView(), ASSIGNED):
            page = await env.page(view, f"?account_notice={notice.value}")
            assert 'class="pk-alert-title"' in page, notice
    assert (await env.client.get("/qq?account_notice=nope")).status_code == 422


async def test_incompatible_proxy_reason_is_shown(env: PageEnv, caplog) -> None:
    """保存的代理不能用于槽位：开通被拒、恢复失败时，页面写明原因并给出设置入口，地址与账号不出现。"""
    account = f"only{secrets.token_hex(4)}"
    # 第一期存下、边车用不了的地址：直接写库，绕过保存时的检查
    cipher = env.context.secret_box.for_user(env.user.id).encrypt(f"socks5://{account}@9.9.9.9:1080")
    async with env.context.session_factory() as session:
        await user_setting_dao.upsert_value(session, env.user.id, UserSettingKey.PROXY_URL, cipher, now_millis())
        await session.commit()
    with pytest.raises(SidecarConfigError) as caught:
        await env.context.slot_egress.check_user_proxy(env.user.id)
    env.stub.request_error = InvalidInputError(str(caught.value))
    location = (await env.post(SLOT_REQUEST_ROUTE)).headers["location"]
    assert location == "/qq?slot_notice=proxy_unsupported"
    for view, notice in ((UserSlotView(), "proxy_unsupported"), (SUSPENDED, "resume_egress_failed")):
        page = await env.page(view, f"?slot_notice={notice}")
        assert str(caught.value) in page and "/settings?tab=network" in page
        assert account not in page
    assert str(caught.value) not in await env.page(UserSlotView(), "?slot_notice=assigned")
    assert account not in caplog.text


async def test_every_slot_notice_renders(env: PageEnv) -> None:
    for notice in QqSlotNotice:
        assert 'role="status"' in await env.page(UserSlotView(), f"?slot_notice={notice.value}"), notice
        assert 'class="pk-alert-title"' in await env.page(ASSIGNED, f"?slot_notice={notice.value}"), notice
    assert (await env.client.get("/qq?slot_notice=nope")).status_code == 422


async def test_slot_routes_need_login_and_csrf(env: PageEnv) -> None:
    for path in (SLOT_REQUEST_ROUTE, SLOT_CANCEL_ROUTE, SLOT_RESUME_ROUTE):
        assert (await env.client.post(path, data={"csrf_token": "x"})).status_code == 403, path
    env.client.cookies.clear()
    for path in (SLOT_REQUEST_ROUTE, SLOT_CANCEL_ROUTE, SLOT_RESUME_ROUTE):
        assert (await env.post(path)).headers["location"] == "/login", path
    assert (await env.client.get(SLOT_STATUS_ROUTE)).headers["location"] == "/login"
    assert env.stub.calls == []


# ---------------- 隔离 ----------------


async def test_plain_user_walks_through_own_slot_only(
    slot_env, make_slot_user, stub: SlotStub, monkeypatch: pytest.MonkeyPatch
) -> None:
    slots = slot_env(2)
    context = await slots.open_context()
    alice = await make_slot_user(context, 1, username="alice", role=Role.USER, start=True)
    bob = await make_slot_user(context, 2, username="bob", role=Role.USER, start=True)
    stub.install(context, monkeypatch)
    stub.views = {
        alice.id: ASSIGNED,
        bob.id: UserSlotView(slot_id=2, ordinal=1, state=SlotState.ASSIGNED, has_egress=True),
    }
    fake, auth_token = slots.llbot[1], secrets.token_hex(16)
    async with _browser(context, alice) as (client, csrf):

        async def post(path: str, **fields: str) -> str:
            response = await client.post(path, data={"csrf_token": csrf, **fields})
            assert response.status_code == 303
            return response.headers["location"]

        async def step() -> str:
            return re.search(r'data-current-step="([a-z]+)"', (await client.get("/qq")).text)[1]

        assert await step() == "token"
        assert await post("/qq/token", auth_token=auth_token) == "/qq?notice=token_submitted"
        assert fake.auth_token == auth_token and await step() == "login"
        page = (await client.get("/qq")).text
        assert f'src="{FAKE_QRCODE}"' in page and auth_token not in page
        assert await post("/qq/qrcode/refresh") == "/qq?notice=qrcode_refreshed"
        fake.sign_in(UIN)
        assert (await client.get("/qq/status")).json() == {"stage": "online"}
        page = (await client.get("/qq")).text
        assert await step() == "done" and UIN not in page and "LLBot 管理口令" not in page
        assert await post("/qq/logout") == "/qq?notice=logged_out" and fake.online_uin == ""
        assert await post("/qq/quick-login", index="0") == "/qq?notice=quick_login_started"
        assert fake.online_uin == UIN
    assert fake.requests and slots.llbot[2].requests == [] and slots.llbot[0].requests == []


async def test_user_without_slot_touches_no_llbot(
    slot_env, make_slot_user, make_user, stub: SlotStub, monkeypatch: pytest.MonkeyPatch
) -> None:
    slots = slot_env(1)
    context = await slots.open_context()
    await make_slot_user(context, 1, username="alice", role=Role.USER, start=True)
    stub.install(context, monkeypatch)
    visitor = await make_user(username="bob", role=Role.USER)
    async with _browser(context, visitor) as (client, csrf):
        assert _panel((await client.get("/qq")).text) == QqSlotPanel.APPLY
        for path in RUNTIME_POST_ROUTES:
            response = await client.post(path, data={"csrf_token": csrf, "index": "0"})
            assert response.status_code == 303, path
            assert response.headers["location"] == f"/qq?slot_notice={QqSlotNotice.NO_RUNTIME.value}", path
        for path in RUNTIME_POLL_ROUTES:
            response = await client.get(path)
            assert response.status_code == 409 and response.json()["detail"], path
        for path in PASSWORD_ROUTES:
            assert (await client.post(path, data={"csrf_token": csrf, "password": "x"})).status_code == 404, path
    assert all(fake.requests == [] for fake in slots.llbot.slots.values())


async def test_password_routes_are_404_outside_slot_zero(env: PageEnv) -> None:
    env.stub.views[env.user.id] = ASSIGNED
    before = [await env.context.gateways.password_store(slot_id).load_llbot_password() for slot_id in (0, 1)]
    for path in PASSWORD_ROUTES:
        assert (await env.post(path, password=secrets.token_hex(8))).status_code == 404, path
    after = [await env.context.gateways.password_store(slot_id).load_llbot_password() for slot_id in (0, 1)]
    assert before == after


# ---------------- 真实槽位服务 ----------------


async def test_views_and_queue_with_real_slot_service(slot_env, make_slot_user, make_user) -> None:
    slots = slot_env(1)
    context = await slots.open_context()
    alice = await make_slot_user(context, 1, username="alice", role=Role.USER, start=True)
    bob = await make_user(username="bob", role=Role.USER)
    slots.sidecars[1].step()
    async with _browser(context, alice) as (client, _):
        assert WIZARD_MARKER in (await client.get("/qq")).text
    async with _browser(context, bob) as (client, csrf):
        assert _panel((await client.get("/qq")).text) == QqSlotPanel.APPLY
        response = await client.post(SLOT_REQUEST_ROUTE, data={"csrf_token": csrf})
        assert response.headers["location"] == "/qq?slot_notice=queued"
        assert "排在第 1 位，共 1 人" in (await client.get("/qq")).text
        response = await client.post(SLOT_CANCEL_ROUTE, data={"csrf_token": csrf})
        assert response.headers["location"] == "/qq?slot_notice=cancelled"
        assert _panel((await client.get("/qq")).text) == QqSlotPanel.APPLY


async def test_open_then_suspend_and_resume_with_real_slot_service(slot_env, make_user) -> None:
    slots = slot_env(1)
    context = await slots.open_context()
    user = await make_user(username="alice", role=Role.USER)
    async with slots.sidecars[1].run(), _browser(context, user) as (client, csrf):
        response = await client.post(SLOT_REQUEST_ROUTE, data={"csrf_token": csrf})
        assert response.headers["location"] == "/qq?slot_notice=assigned"
        await context.slots.wait_idle()
        assert 'data-current-step="token"' in (await client.get("/qq")).text
        await context.slots.suspend(1)
        assert _panel((await client.get("/qq")).text) == QqSlotPanel.SUSPENDED
        response = await client.post(SLOT_RESUME_ROUTE, data={"csrf_token": csrf})
        assert response.headers["location"] == "/qq?slot_notice=resumed"
        await context.slots.wait_idle()
        assert WIZARD_MARKER in (await client.get("/qq")).text
