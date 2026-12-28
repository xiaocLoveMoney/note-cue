"""管理端 QQ 槽位（含一人多个与托管开关）：页面与动作的权限、等级规则、二次验证、审计、日志可见范围、清除异常的限制，
用户列表与详情里的槽位元数据，删除 / 注销 / 禁用时的槽位钩子，以及不活跃策略的保存。

槽位流程（L）换成只记调用的替身，这里只验证管理端调不调、什么时候调；文件末尾另有用真实流程的联动用例。
"""

import logging
import re
import secrets
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from urllib.parse import parse_qs, urlsplit

import httpx
import pyotp
import pytest
from sqlalchemy import select

from note_cue.api import admin_routes
from note_cue.api.app import create_app
from note_cue.api.security import LoginRateLimiter
from note_cue.app_context import AppContext
from note_cue.clock import now_millis
from note_cue.consts.auth_consts import AuditAction, Role, UserStatus
from note_cue.consts.setting_consts import UserSettingKey
from note_cue.consts.slot_consts import (
    LEGACY_SLOT_ID,
    MAX_SLOT_DAYS,
    MAX_SLOT_ID,
    MIN_SLOT_IDLE_DAYS,
    SLOT_INSTANCE_NAME,
    SLOT_POLICY_OFF,
    SlotFault,
    SlotReleaseReason,
    SlotState,
    SlotStep,
)
from note_cue.consts.web_consts import LOGIN_MAX_FAILURES
from note_cue.dao import qq_slot_dao, user_dao, user_qq_dao, user_setting_dao
from note_cue.model.orm import AuditLog, QqSlot
from note_cue.service.account_data_service import DeleteRequest, DeleteResult
from note_cue.service.errors import InvalidInputError
from note_cue.service.quota_service import QuotaOverride
from note_cue.service.slot_service import SlotOperationError
from note_cue.service.user_admin_service import AdminForbiddenError, Reauth
from tests.conftest import TEST_BASE_URL, SlotEnv
from tests.fakes import TestUser, login_as

HTTP_OK = 200
HTTP_SEE_OTHER = 303
HTTP_BAD_REQUEST = 400
HTTP_FORBIDDEN = 403
HTTP_NOT_FOUND = 404
HTTP_UNPROCESSABLE = 422
HTTP_BAD_GATEWAY = 502
SLOT_COUNT = 3
MARKER_BYTES = 8
QQ_NUMBER = "3141592653"
LOGS_LINK = "/admin/slots/{}/logs"


@dataclass(slots=True)
class SlotCalls:
    """槽位服务的替身：记下调用。``assign_error`` 非空时分配被拒。"""

    context: AppContext
    calls: list[tuple] = field(default_factory=list)
    assign_error: str = ""

    async def assign(self, slot_id: int, user_id: int) -> None:
        if self.assign_error:
            raise InvalidInputError(self.assign_error)
        self.calls.append(("assign", slot_id, user_id))

    async def reclaim(self, slot_id: int, *, reason: SlotReleaseReason, expected_user_id: int | None) -> None:
        self.calls.append(("reclaim", slot_id, reason, expected_user_id))

    async def set_disabled(self, slot_id: int, *, is_disabled: bool) -> bool:
        self.calls.append(("set_disabled", slot_id, is_disabled))
        return True

    async def clear_fault(self, slot_id: int) -> bool:
        self.calls.append(("clear_fault", slot_id))
        return True

    async def retry(self, slot_id: int) -> None:
        self.calls.append(("retry", slot_id))

    async def release_for_user(self, user_id: int, *, reason: SlotReleaseReason) -> None:
        # 释放槽位时账号必须还在：要先停运行时再删数据
        async with self.context.session_factory() as session:
            assert await user_dao.get_user(session, user_id) is not None
        self.calls.append(("release_for_user", user_id, reason))

    async def on_user_disabled(self, user_id: int) -> None:
        async with self.context.session_factory() as session:
            user = await user_dao.get_user(session, user_id)
        assert user is not None and user.status == UserStatus.DISABLED, "must run after the change is committed"
        self.calls.append(("on_user_disabled", user_id))


STUBBED_METHODS = (
    "assign",
    "reclaim",
    "set_disabled",
    "clear_fault",
    "retry",
    "release_for_user",
    "on_user_disabled",
)


@dataclass(slots=True)
class Env:
    context: AppContext
    slots: SlotEnv
    owner: TestUser
    calls: SlotCalls
    client_for: Callable[[TestUser], Awaitable[tuple[httpx.AsyncClient, str]]]

    async def post(self, actor: TestUser, path: str, **form: str) -> httpx.Response:
        client, csrf = await self.client_for(actor)
        return await client.post(path, data={"csrf_token": csrf, **form})

    async def get(self, actor: TestUser, path: str) -> httpx.Response:
        client, _ = await self.client_for(actor)
        return await client.get(path)

    async def edit_slot(self, slot_id: int, **values) -> None:
        async with self.context.session_factory() as session:
            slot = await session.get(QqSlot, slot_id)
            for key, value in values.items():
                setattr(slot, key, value)
            await session.commit()

    async def audit(self, action: AuditAction) -> list[AuditLog]:
        async with self.context.session_factory() as session:
            return list(await session.scalars(select(AuditLog).where(AuditLog.action == action)))


@pytest.fixture
async def env(slot_env, owner_user, monkeypatch) -> AsyncIterator[Env]:
    monkeypatch.setattr(admin_routes, "reauth_limiter", LoginRateLimiter())
    slots = slot_env(SLOT_COUNT)
    context = await slots.open_context(operator_id=owner_user.id)
    calls = SlotCalls(context)
    for name in STUBBED_METHODS:
        monkeypatch.setattr(context.slots, name, getattr(calls, name))
    app = create_app(context)
    clients: list[httpx.AsyncClient] = []

    async def client_for(user: TestUser) -> tuple[httpx.AsyncClient, str]:
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=TEST_BASE_URL)
        clients.append(client)
        return client, await login_as(client, user)

    yield Env(context, slots, owner_user, calls, client_for)
    for client in clients:
        await client.aclose()


def reauth(actor: TestUser) -> dict[str, str]:
    return {"password": actor.password, "code": pyotp.TOTP(actor.totp_seed).now()}


def reclaim_form(actor: TestUser, occupant_id: int) -> dict[str, str]:
    return {**reauth(actor), "expected_user_id": str(occupant_id)}


def notice_of(response: httpx.Response) -> str:
    assert response.status_code == HTTP_SEE_OTHER, response.status_code
    return parse_qs(urlsplit(response.headers["location"]).query)["notice"][0]


# ---------------------------------------------------------------- 权限与页面


SLOT_REQUESTS = [("GET", ""), ("GET", "/1/logs")] + [
    ("POST", f"/1/{action}") for action in ("assign", "reclaim", "disable", "enable", "clear-fault", "retry")
]


@pytest.mark.parametrize("role", [Role.USER, Role.STAFF])
async def test_slot_routes_need_slot_manage(env, make_user, role) -> None:
    client, csrf = await env.client_for(await make_user(role=role))
    for method, path in SLOT_REQUESTS:
        data = {"csrf_token": csrf} if method == "POST" else None
        response = await client.request(method, f"/admin/slots{path}", data=data)
        assert response.status_code == HTTP_FORBIDDEN, path
    assert env.calls.calls == []


async def test_slot_page_shows_metadata_only(env, make_user, make_slot_user) -> None:
    admin = await make_user(role=Role.ADMIN)
    occupant = await make_slot_user(env.context, 1, username="slot_holder", nickname="小陈")
    waiting = await make_user(username="slot_waiter")
    proxy_host = f"{secrets.token_hex(MARKER_BYTES)}.example.com"
    env.slots.llbot[1].instances[SLOT_INSTANCE_NAME].logs = [QQ_NUMBER]
    async with env.context.session_factory() as session:
        await qq_slot_dao.enqueue_request(session, waiting.id, now_millis())
        url = f"socks5://{proxy_host}:1080"
        await user_setting_dao.upsert_value(session, occupant.id, UserSettingKey.PROXY_URL, url, now_millis())
        await session.commit()
        token_cipher = (await qq_slot_dao.get_slot(session, 1)).onebot_token_cipher
    page = await env.get(admin, "/admin/slots")
    assert page.status_code == HTTP_OK
    for text in ("slot_holder", "小陈", "slot_waiter", "使用中", "空闲", "共 1 人", "slot2-llbot"):
        assert text in page.text, text
    for secret in (proxy_host, token_cipher, QQ_NUMBER):
        assert secret not in page.text


async def test_orphaned_legacy_slot_is_flagged(env) -> None:
    await env.edit_slot(LEGACY_SLOT_ID, user_id=None, state=SlotState.DISABLED)
    page = await env.get(env.owner, "/admin/slots")
    assert "原占用者已删除，需人工处理" in page.text
    # 0 号不能启用成空闲，也不能回收
    assert notice_of(await env.post(env.owner, "/admin/slots/0/enable")) == "slot_conflict"
    assert notice_of(await env.post(env.owner, "/admin/slots/0/reclaim", **reauth(env.owner))) == "slot_conflict"
    assert env.calls.calls == []


async def test_unknown_slot_is_404(env) -> None:
    assert (await env.post(env.owner, "/admin/slots/99/disable")).status_code == HTTP_NOT_FOUND
    assert (await env.get(env.owner, LOGS_LINK.format(99))).status_code == HTTP_NOT_FOUND
    assert (await env.get(env.owner, LOGS_LINK.format(MAX_SLOT_ID + 1))).status_code == HTTP_UNPROCESSABLE


async def test_post_without_csrf_is_rejected(env) -> None:
    client, _ = await env.client_for(env.owner)
    response = await client.post("/admin/slots/1/disable", data={"csrf_token": "x"})
    assert response.status_code == HTTP_FORBIDDEN and env.calls.calls == []


# ---------------------------------------------------------------- 每个动作：执行、审计


async def test_every_action_runs_and_is_audited(env, make_user, make_slot_user) -> None:
    admin = await make_user(role=Role.ADMIN)
    target = await make_user()
    response = await env.post(admin, "/admin/slots/1/assign", username=target.username)
    assert notice_of(response) == "slot_assigned"
    assert notice_of(await env.post(admin, "/admin/slots/1/disable")) == "slot_disabled"
    await env.edit_slot(1, state=SlotState.DISABLED)
    assert notice_of(await env.post(admin, "/admin/slots/1/enable")) == "slot_enabled"

    occupant = await make_slot_user(env.context, 2)
    failed = {"state": SlotState.PROVISIONING, "fault": SlotFault.PROVISION_FAILED, "fault_step": SlotStep.WAIT_READY}
    await env.edit_slot(2, **failed)
    page = await env.get(admin, "/admin/slots")
    assert "准备失败" in page.text and "步骤：等待就绪" in page.text
    assert notice_of(await env.post(admin, "/admin/slots/2/retry")) == "slot_retried"
    assert notice_of(await env.post(admin, "/admin/slots/2/clear-fault")) == "slot_fault_cleared"
    assert (
        notice_of(await env.post(admin, "/admin/slots/2/reclaim", **reclaim_form(admin, occupant.id)))
        == "slot_reclaimed"
    )
    assert env.calls.calls == [
        ("assign", 1, target.id),
        ("set_disabled", 1, True),
        ("set_disabled", 1, False),
        ("retry", 2),
        ("clear_fault", 2),
        ("reclaim", 2, SlotReleaseReason.ADMIN, occupant.id),
    ]
    expected = {
        AuditAction.SLOT_ASSIGN: [(target.id, {"slot_id": 1}), (occupant.id, {"slot_id": 2, "is_retry": True})],
        AuditAction.SLOT_DISABLE: [(None, {"slot_id": 1})],
        AuditAction.SLOT_ENABLE: [(None, {"slot_id": 1})],
        AuditAction.SLOT_FAULT_CLEAR: [(occupant.id, {"slot_id": 2, "fault": "provision_failed"})],
        AuditAction.SLOT_RECLAIM: [(occupant.id, {"slot_id": 2})],
    }
    for action, records in expected.items():
        logs = await env.audit(action)
        assert [(log.target_user_id, log.detail) for log in logs] == records, action
        assert {log.actor_id for log in logs} == {admin.id}
    audit_page = await env.get(admin, "/admin/audit")
    assert "分配 QQ 槽位" in audit_page.text and "回收 QQ 槽位" in audit_page.text


async def test_retry_of_reclaim_is_audited_as_reclaim(env) -> None:
    await env.edit_slot(1, state=SlotState.RECLAIMING, fault=SlotFault.RECLAIM_FAILED)
    assert "重试回收" in (await env.get(env.owner, "/admin/slots")).text
    assert notice_of(await env.post(env.owner, "/admin/slots/1/retry")) == "slot_retried"
    assert [log.detail for log in await env.audit(AuditAction.SLOT_RECLAIM)] == [{"slot_id": 1, "is_retry": True}]


async def test_actions_need_the_right_state(env, make_slot_user) -> None:
    await make_slot_user(env.context, 1)
    for path in ("1/disable", "1/enable", "1/retry", "1/clear-fault", "2/enable", "2/retry", "2/clear-fault"):
        assert notice_of(await env.post(env.owner, f"/admin/slots/{path}")) == "slot_conflict", path
    assert notice_of(await env.post(env.owner, "/admin/slots/2/reclaim", **reauth(env.owner))) == "slot_conflict"
    assert env.calls.calls == []
    assert await env.audit(AuditAction.SLOT_DISABLE) == []


# ---------------------------------------------------------------- 手动分配


@pytest.mark.parametrize("status", [UserStatus.PENDING, UserStatus.DISABLED, UserStatus.REJECTED])
async def test_assign_rejects_inactive_target(env, make_user, status) -> None:
    target = await make_user(status=status)
    response = await env.post(env.owner, "/admin/slots/1/assign", username=target.username)
    assert notice_of(response) == "slot_target_invalid" and env.calls.calls == []


async def test_assign_rejects_unknown_or_occupying_target(env, make_slot_user) -> None:
    occupant = await make_slot_user(env.context, 1)
    for username in (occupant.username, "nobody_here", " "):
        response = await env.post(env.owner, "/admin/slots/2/assign", username=username)
        assert notice_of(response) == "slot_target_invalid", username
    assert env.calls.calls == [] and await env.audit(AuditAction.SLOT_ASSIGN) == []


async def test_assign_up_to_the_limit(env, make_slot_user) -> None:
    occupant = await make_slot_user(env.context, 1)
    path, form = "/admin/slots/2/assign", {"username": occupant.username}
    # 托管默认是 1 个
    assert notice_of(await env.post(env.owner, path, **form)) == "slot_target_invalid"
    await env.context.quota_admin.update_user_quota(env.owner, occupant.id, QuotaOverride(slot_limit=2))
    assert notice_of(await env.post(env.owner, path, **form)) == "slot_assigned"
    assert env.calls.calls == [("assign", 2, occupant.id)]
    # 真正占满两个之后，或调低上限之后，都不能再分；已有的不动
    await make_slot_user(env.context, 2, user=occupant)
    await env.edit_slot(3, state=SlotState.FREE)
    for limit in (2, 1):
        await env.context.quota_admin.update_user_quota(env.owner, occupant.id, QuotaOverride(slot_limit=limit))
        response = await env.post(env.owner, "/admin/slots/3/assign", **form)
        assert notice_of(response) == "slot_target_invalid"
    async with env.context.session_factory() as session:
        assert len(await qq_slot_dao.list_by_user(session, occupant.id)) == 2


async def test_assign_rejects_busy_slot(env, make_user, make_slot_user) -> None:
    await make_slot_user(env.context, 1)
    target = await make_user()
    for slot_id in (LEGACY_SLOT_ID, 1):
        response = await env.post(env.owner, f"/admin/slots/{slot_id}/assign", username=target.username)
        assert notice_of(response) == "slot_conflict"
    assert env.calls.calls == []


async def test_assign_shows_why_it_was_rejected(env, make_user) -> None:
    env.calls.assign_error = "对方的代理主机是 <IPv6>，出口边车不支持"
    target = await make_user()
    response = await env.post(env.owner, "/admin/slots/1/assign", username=target.username)
    assert response.status_code == HTTP_BAD_REQUEST
    assert "对方的代理主机是 &lt;IPv6&gt;，出口边车不支持" in response.text
    assert await env.audit(AuditAction.SLOT_ASSIGN) == []


async def set_proxy(env: Env, user: TestUser) -> None:
    async with env.context.session_factory() as session:
        url = "socks5://proxy.example.com:1080"
        await user_setting_dao.upsert_value(session, user.id, UserSettingKey.PROXY_URL, url, now_millis())
        await session.commit()


async def test_assign_refuses_slot_without_sidecar_for_proxy_user(env, make_user) -> None:
    target = await make_user()
    await set_proxy(env, target)
    await env.edit_slot(1, has_egress=False)
    response = await env.post(env.owner, "/admin/slots/1/assign", username=target.username)
    assert notice_of(response) == "slot_egress_required" and env.calls.calls == []


# ---------------------------------------------------------------- 等级规则


@pytest.mark.parametrize("occupant_role", [Role.OWNER, Role.ADMIN])
async def test_admin_cannot_touch_slot_of_equal_or_higher_rank(env, make_user, make_slot_user, occupant_role) -> None:
    admin = await make_user(role=Role.ADMIN)
    # 库里只能有一个 owner：0 号让出来，把 1 号给他
    if occupant_role == Role.OWNER:
        occupant = env.owner
        await env.edit_slot(LEGACY_SLOT_ID, user_id=None)
        await env.edit_slot(1, user_id=occupant.id, state=SlotState.ASSIGNED)
    else:
        occupant = await make_slot_user(env.context, 1, role=occupant_role)
    forms = {"reclaim": reauth(admin), "retry": {}, "clear-fault": {}}
    await env.edit_slot(1, state=SlotState.PROVISIONING, fault=SlotFault.PROVISION_FAILED)
    page = await env.get(admin, "/admin/slots")
    for action, form in forms.items():
        assert (await env.post(admin, f"/admin/slots/1/{action}", **form)).status_code == HTTP_FORBIDDEN, action
        assert f'action="/admin/slots/1/{action}"' not in page.text
    assert (await env.get(admin, LOGS_LINK.format(1))).status_code == HTTP_FORBIDDEN
    assert LOGS_LINK.format(1) not in page.text
    await env.edit_slot(1, user_id=None, state=SlotState.FREE, fault=None)
    response = await env.post(admin, "/admin/slots/1/assign", username=occupant.username)
    assert response.status_code == HTTP_FORBIDDEN
    assert env.calls.calls == []


async def test_admin_can_manage_own_slot(env, make_slot_user) -> None:
    admin = await make_slot_user(env.context, 1, role=Role.ADMIN)
    env.slots.llbot[1].instances[SLOT_INSTANCE_NAME].logs = ["own line"]
    assert "own line" in (await env.get(admin, LOGS_LINK.format(1))).text
    assert (
        notice_of(await env.post(admin, "/admin/slots/1/reclaim", **reclaim_form(admin, admin.id))) == "slot_reclaimed"
    )


# ---------------------------------------------------------------- 回收的二次验证


async def test_reclaim_needs_password_and_totp(env, make_slot_user) -> None:
    await make_slot_user(env.context, 1)
    good = reauth(env.owner)
    for form in ({}, {"code": good["code"]}, {"password": good["password"]}):
        response = await env.post(env.owner, "/admin/slots/1/reclaim", **form)
        assert notice_of(response) == "reauth_failed"
    assert env.calls.calls == [] and await env.audit(AuditAction.SLOT_RECLAIM) == []


@pytest.mark.parametrize("has_field", [True, False])
async def test_stale_page_cannot_reclaim_the_next_occupant(env, make_user, make_slot_user, has_field) -> None:
    before = await make_slot_user(env.context, 1)
    page = await env.get(env.owner, "/admin/slots")
    assert f'name="expected_user_id" value="{before.id}"' in page.text
    after = await make_user()
    await env.edit_slot(1, user_id=after.id)
    form = reclaim_form(env.owner, before.id) if has_field else reauth(env.owner)
    assert notice_of(await env.post(env.owner, "/admin/slots/1/reclaim", **form)) == "slot_occupant_changed"
    assert "槽位已经换了占用者" in (await env.get(env.owner, "/admin/slots?notice=slot_occupant_changed")).text
    assert env.calls.calls == [] and await env.audit(AuditAction.SLOT_RECLAIM) == []
    bad = {**reauth(env.owner), "expected_user_id": "1 or 1"}
    assert (await env.post(env.owner, "/admin/slots/1/reclaim", **bad)).status_code == HTTP_UNPROCESSABLE


async def test_reclaim_failures_lock_the_actor(env, make_slot_user) -> None:
    await make_slot_user(env.context, 1)
    for _ in range(LOGIN_MAX_FAILURES):
        await env.post(env.owner, "/admin/slots/1/reclaim", password=secrets.token_urlsafe(MARKER_BYTES))
    response = await env.post(env.owner, "/admin/slots/1/reclaim", **reauth(env.owner))
    assert notice_of(response) == "reauth_locked" and env.calls.calls == []


# ---------------------------------------------------------------- 清除异常的限制


async def test_manifest_fault_cannot_be_cleared_by_hand(env, make_slot_user) -> None:
    await make_slot_user(env.context, 1)
    await env.edit_slot(1, fault=SlotFault.MANIFEST_MISSING)
    assert '/admin/slots/1/clear-fault"' not in (await env.get(env.owner, "/admin/slots")).text
    assert notice_of(await env.post(env.owner, "/admin/slots/1/clear-fault")) == "slot_manifest_missing"
    assert env.calls.calls == []


async def test_clearing_fault_never_exposes_proxy_user(env, make_slot_user) -> None:
    occupant = await make_slot_user(env.context, 1)
    await set_proxy(env, occupant)
    await env.edit_slot(1, fault=SlotFault.EGRESS_REMOVED, has_egress=False)
    assert notice_of(await env.post(env.owner, "/admin/slots/1/clear-fault")) == "slot_egress_required"
    assert env.calls.calls == [] and await env.audit(AuditAction.SLOT_FAULT_CLEAR) == []
    # 边车回来了就可以清
    await env.edit_slot(1, has_egress=True)
    assert notice_of(await env.post(env.owner, "/admin/slots/1/clear-fault")) == "slot_fault_cleared"


# ---------------------------------------------------------------- 实例日志


async def test_owner_sees_logs_and_view_is_audited(env, make_slot_user, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    occupant = await make_slot_user(env.context, 1)
    line = f"{QQ_NUMBER} <b>{secrets.token_hex(MARKER_BYTES)}</b>"
    env.slots.llbot[1].instances[SLOT_INSTANCE_NAME].logs = [line]
    response = await env.get(env.owner, LOGS_LINK.format(1))
    assert response.status_code == HTTP_OK and response.headers["cache-control"] == "no-store"
    assert line.replace("<", "&lt;").replace(">", "&gt;") in response.text and line not in response.text
    logs = await env.audit(AuditAction.SLOT_LOGS_VIEW)
    assert [(log.actor_id, log.target_user_id, log.detail) for log in logs] == [
        (env.owner.id, occupant.id, {"slot_id": 1})
    ]
    assert QQ_NUMBER not in caplog.text


async def test_admin_cannot_read_logs_of_others(env, make_user, make_slot_user) -> None:
    admin = await make_user(role=Role.ADMIN)
    await make_slot_user(env.context, 1)
    env.slots.llbot[1].requests.clear()
    response = await env.get(admin, LOGS_LINK.format(1))
    assert response.status_code == HTTP_FORBIDDEN
    assert env.slots.llbot[1].requests == [] and await env.audit(AuditAction.SLOT_LOGS_VIEW) == []
    page = await env.get(admin, "/admin/slots")
    assert LOGS_LINK.format(1) not in page.text and LOGS_LINK.format(2) in page.text
    assert (await env.get(admin, LOGS_LINK.format(2))).status_code == HTTP_OK


async def test_logs_of_deleted_occupant_stay_hidden_until_wiped(env, make_user) -> None:
    admin = await make_user(role=Role.ADMIN)
    await env.edit_slot(1, state=SlotState.RECLAIMING)
    await env.edit_slot(LEGACY_SLOT_ID, user_id=None, state=SlotState.DISABLED)
    for slot_id in (LEGACY_SLOT_ID, 1):
        assert (await env.get(admin, LOGS_LINK.format(slot_id))).status_code == HTTP_FORBIDDEN


async def test_logs_page_survives_unreachable_llbot(env) -> None:
    env.slots.llbot[1].is_down = True
    response = await env.get(env.owner, LOGS_LINK.format(1))
    assert response.status_code == HTTP_BAD_GATEWAY and "取不到日志" in response.text
    assert await env.audit(AuditAction.SLOT_LOGS_VIEW) == []


# ---------------------------------------------------------------- 用户列表与详情


async def test_user_pages_show_slot_metadata(env, make_user, make_slot_user, monkeypatch) -> None:
    staff = await make_user(role=Role.STAFF)
    occupant = await make_slot_user(env.context, 1, username="slot_holder")
    await set_proxy(env, occupant)
    await env.edit_slot(1, qq_last_online_at=now_millis())
    monkeypatch.setattr(env.context.tenants, "is_slot_online", lambda slot_id: slot_id == 1)
    detail = await env.get(staff, f"/admin/users/{occupant.id}")
    listing = await env.get(staff, "/admin/users?q=slot_holder")
    for page in (detail, listing):
        assert page.status_code == HTTP_OK
        for text in ("QQ 槽位", "使用中", "QQ 在线", "在线", "QQ 最近在线"):
            assert text in page.text, text
        assert "proxy.example.com" not in page.text and occupant.password not in page.text
    assert "未开通" in (await env.get(staff, f"/admin/users/{staff.id}")).text
    # 只有一个 QQ 时不出现「第几个」与「在线数/总数」
    assert "第 1 个 QQ" not in detail.text and "1/1" not in detail.text + listing.text


async def test_pages_show_every_slot_of_a_user(env, make_user, make_slot_user, monkeypatch) -> None:
    staff = await make_user(role=Role.STAFF)
    occupant = await make_slot_user(env.context, 1, username="slot_holder")
    await make_slot_user(env.context, 2, user=occupant)
    label = f"label-{secrets.token_hex(MARKER_BYTES)}"
    now = now_millis()
    async with env.context.session_factory() as session:
        account = await user_qq_dao.ensure_account(session, occupant.id, int(QQ_NUMBER), now)
        await user_qq_dao.set_label(session, occupant.id, account.seq, label, now)
        await qq_slot_dao.bind_user_qq(session, 2, occupant.id, account.id, now)
        await session.commit()
    await env.edit_slot(1, state=SlotState.SUSPENDED)
    monkeypatch.setattr(env.context.tenants, "is_slot_online", lambda slot_id: slot_id == 2)
    detail = (await env.get(staff, f"/admin/users/{occupant.id}")).text
    listing = (await env.get(staff, "/admin/users?q=slot_holder")).text
    slots = (await env.get(env.owner, "/admin/slots")).text
    for page in (detail, listing):
        assert "1/2" in page and "已暂停" in page and "使用中" in page
    assert "第 1 个 QQ" in detail and "第 2 个 QQ" in detail
    # 在线状态按槽位取：只有 2 号在线，不会因为同一个人而两行都显示在线
    assert re.findall(r'<td data-label="QQ">(在线|离线)</td>', slots) == ["离线", "在线"]
    assert "第 1 个 QQ，共 2 个" in slots and "第 2 个 QQ，共 2 个" in slots
    for page in (detail, listing, slots):
        assert QQ_NUMBER not in page and QQ_NUMBER[-4:] not in page and label not in page


# ---------------------------------------------------------------- 账号动作的槽位钩子


def user_reauth(actor: TestUser) -> dict[str, str]:
    fields = reauth(actor)
    return {"current_password": fields["password"], "totp_code": fields["code"]}


async def test_delete_user_releases_slot_after_all_checks(env, make_user) -> None:
    admin, peer = await make_user(role=Role.ADMIN), await make_user(role=Role.ADMIN)
    target = await make_user()
    bad = {"current_password": secrets.token_urlsafe(MARKER_BYTES), "totp_code": "000000"}
    assert notice_of(await env.post(admin, f"/admin/users/{target.id}/delete", **bad)) == "reauth_failed"
    assert (await env.post(admin, f"/admin/users/{peer.id}/delete", **user_reauth(admin))).status_code == HTTP_FORBIDDEN
    assert env.calls.calls == []
    response = await env.post(env.owner, f"/admin/users/{target.id}/delete", **user_reauth(env.owner))
    assert notice_of(response) == "deleted"
    assert env.calls.calls == [("release_for_user", target.id, SlotReleaseReason.USER_DELETED)]


async def test_account_deletion_releases_slot_after_all_checks(env, make_user) -> None:
    user = await make_user(totp=True)
    code = pyotp.TOTP(user.totp_seed).now()
    service = env.context.account_data
    wrong = secrets.token_urlsafe(MARKER_BYTES)
    assert await service.delete_account(user, DeleteRequest(wrong, code)) == DeleteResult.WRONG_CREDENTIAL
    assert await service.delete_account(user, DeleteRequest(user.password, "")) == DeleteResult.TOTP_INVALID
    owner_form = DeleteRequest(env.owner.password, pyotp.TOTP(env.owner.totp_seed).now())
    assert await service.delete_account(env.owner, owner_form) == DeleteResult.OWNER_FORBIDDEN
    assert env.calls.calls == []
    assert await service.delete_account(user, DeleteRequest(user.password, code)) == DeleteResult.DELETED
    assert env.calls.calls == [("release_for_user", user.id, SlotReleaseReason.ACCOUNT_DELETED)]


async def test_disable_suspends_slot_and_enable_leaves_it(env, make_user) -> None:
    user, admin = await make_user(), await make_user(role=Role.ADMIN)
    staff = await make_user(role=Role.STAFF)
    assert (await env.post(staff, f"/admin/users/{admin.id}/disable")).status_code == HTTP_FORBIDDEN
    assert env.calls.calls == []
    assert notice_of(await env.post(staff, f"/admin/users/{user.id}/disable")) == "disabled"
    assert notice_of(await env.post(staff, f"/admin/users/{user.id}/enable")) == "enabled"
    assert env.calls.calls == [("on_user_disabled", user.id)]


# ---------------------------------------------------------------- 不活跃策略


async def save_policy(env: Env, idle: object, reclaim: object) -> str:
    form = {"registration_open": "on", "slot_idle_days": str(idle), "slot_reclaim_days": str(reclaim)}
    return notice_of(await env.post(env.owner, "/admin/system", **form))


@pytest.mark.parametrize("idle", [SLOT_POLICY_OFF, MIN_SLOT_IDLE_DAYS, MAX_SLOT_DAYS])
async def test_slot_policy_is_saved_and_audited(env, idle) -> None:
    assert await save_policy(env, idle, SLOT_POLICY_OFF) == "saved"
    policy = await env.context.system_settings.get_slot_policy()
    assert (policy.idle_days, policy.reclaim_days) == (idle, SLOT_POLICY_OFF)
    details = [log.detail for log in await env.audit(AuditAction.SYSTEM_SETTINGS_UPDATE)]
    assert {"section": "slot_policy", "idle_days": idle, "reclaim_days": SLOT_POLICY_OFF} in details
    page = await env.get(env.owner, "/admin/system")
    assert f'name="slot_idle_days" type="number" min="0" max="{MAX_SLOT_DAYS}" value="{idle}"' in page.text


@pytest.mark.parametrize(
    ("idle", "reclaim"),
    [
        (1, 0),
        (MIN_SLOT_IDLE_DAYS - 1, 0),
        (MAX_SLOT_DAYS + 1, 0),
        (0, MAX_SLOT_DAYS + 1),
        (-1, 0),
        ("x", 0),
        ("", 0),
    ],
)
async def test_invalid_slot_policy_saves_nothing(env, idle, reclaim) -> None:
    before = await env.context.system_settings.get_slot_policy()
    was_open = (await env.context.system_settings.overview()).is_registration_open
    form = {"slot_idle_days": str(idle), "slot_reclaim_days": str(reclaim)}
    if was_open is False:
        form["registration_open"] = "on"
    response = await env.post(env.owner, "/admin/system", **form)
    assert response.status_code == HTTP_BAD_REQUEST and "没有保存" in response.text
    is_reclaim_wrong = reclaim > MAX_SLOT_DAYS
    assert ('id="slot_reclaim_days-error"' in response.text) == is_reclaim_wrong
    assert ('id="slot_idle_days-error"' in response.text) != is_reclaim_wrong
    # 填过的内容与开关都留着
    assert re.search(rf'name="slot_idle_days"[^>]* value="{re.escape(str(idle))}"', response.text)
    has_open_checked = re.search(r'name="registration_open" checked', response.text) is not None
    assert has_open_checked == ("registration_open" in form)
    assert await env.context.system_settings.get_slot_policy() == before
    assert (await env.context.system_settings.overview()).is_registration_open == was_open
    assert await env.audit(AuditAction.SYSTEM_SETTINGS_UPDATE) == []


async def test_policy_service_checks_permission_and_range(env, make_user) -> None:
    staff = await make_user(role=Role.STAFF)
    with pytest.raises(InvalidInputError):
        await env.context.user_admin.update_slot_policy(env.owner, MIN_SLOT_IDLE_DAYS - 1, 0)
    response = await env.post(staff, "/admin/system", slot_idle_days="0", slot_reclaim_days="0")
    assert response.status_code == HTTP_FORBIDDEN


# ---------------------------------------------------------------- 托管开关


async def hosted_logs(env: Env) -> list[dict]:
    logs = await env.audit(AuditAction.SYSTEM_SETTINGS_UPDATE)
    return [log.detail for log in logs if log.detail.get("section") == "hosted_slots"]


async def test_hosted_switch_is_saved_and_audited_once(env, make_user) -> None:
    settings = env.context.system_settings
    await settings.set_hosted_slots_enabled(False)
    admin = await make_user(role=Role.ADMIN)
    page = (await env.get(admin, "/admin/system")).text
    assert re.search(r'name="hosted_slots_enabled"\s*>', page) and "不起作用" not in page
    for _ in range(2):
        assert notice_of(await env.post(admin, "/admin/system", hosted_slots_enabled="on")) == "saved"
        assert await settings.is_hosted_slots_enabled()
    assert re.search(r'name="hosted_slots_enabled" checked>', (await env.get(admin, "/admin/system")).text)
    assert notice_of(await env.post(admin, "/admin/system")) == "saved"
    assert not await settings.is_hosted_slots_enabled()
    expected = [{"section": "hosted_slots", "is_hosted_slots_enabled": value} for value in (True, False)]
    assert await hosted_logs(env) == expected


async def test_hosted_switch_needs_system_settings(env, make_user) -> None:
    service = env.context.slot_admin
    before = await env.context.system_settings.is_hosted_slots_enabled()
    for role in (Role.USER, Role.STAFF):
        actor = await make_user(role=role)
        assert (await env.post(actor, "/admin/system", hosted_slots_enabled="on")).status_code == HTTP_FORBIDDEN
        with pytest.raises(AdminForbiddenError):
            await service.update_hosted_slots(actor, is_enabled=not before)
        with pytest.raises(AdminForbiddenError):
            await service.is_hosted_slots_enabled(actor)
    client, _ = await env.client_for(env.owner)
    forged = {"csrf_token": "x", "hosted_slots_enabled": "on"}
    assert (await client.post("/admin/system", data=forged)).status_code == HTTP_FORBIDDEN
    assert await env.context.system_settings.is_hosted_slots_enabled() == before and await hosted_logs(env) == []


async def test_invalid_policy_leaves_hosted_switch_alone(env) -> None:
    await env.context.system_settings.set_hosted_slots_enabled(False)
    form = {"hosted_slots_enabled": "on", "slot_idle_days": "abc", "slot_reclaim_days": "0"}
    response = await env.post(env.owner, "/admin/system", **form)
    assert response.status_code == HTTP_BAD_REQUEST
    assert re.search(r'name="hosted_slots_enabled" checked', response.text)
    assert not await env.context.system_settings.is_hosted_slots_enabled() and await hosted_logs(env) == []


async def test_manual_assign_ignores_hosted_switch(env, make_user) -> None:
    await env.context.system_settings.set_hosted_slots_enabled(False)
    target = await make_user()
    response = await env.post(env.owner, "/admin/slots/1/assign", username=target.username)
    assert notice_of(response) == "slot_assigned" and env.calls.calls == [("assign", 1, target.id)]


async def test_node_mode_marks_hosted_switch_as_ineffective(slot_env, owner_user) -> None:
    context = await slot_env(1).open_context(operator_id=owner_user.id, settings_overrides={"node_mode": True})
    transport = httpx.ASGITransport(app=create_app(context))
    async with httpx.AsyncClient(transport=transport, base_url=TEST_BASE_URL) as client:
        await login_as(client, owner_user)
        page = (await client.get("/admin/system")).text
    assert "这个开关不起作用" in page
    # 节点上每个账号默认能接 3 个 QQ
    assert 'max="3" value="" placeholder="3"' in page


# ---------------------------------------------------------------- 与真实槽位流程联动


@pytest.mark.parametrize("is_self", [False, True])
async def test_deleting_an_account_reclaims_all_its_slots(
    slot_env, owner_user, make_slot_user, monkeypatch, is_self
) -> None:
    context = await slot_env(SLOT_COUNT).open_context(operator_id=owner_user.id)
    user = await make_slot_user(context, 1)
    for slot_id in (2, 3):
        await make_slot_user(context, slot_id, user=user)
    released: list[int] = []

    async def release_study(user_id: int) -> None:
        released.append(user_id)

    monkeypatch.setattr(context.study_accounts, "release_user", release_study)
    if is_self:
        form = DeleteRequest(user.password, "")
        assert await context.account_data.delete_account(user, form) == DeleteResult.DELETED
    else:
        credential = Reauth(owner_user.password, pyotp.TOTP(owner_user.totp_seed).now())
        await context.user_admin.delete_user(owner_user, user.id, credential)
    await context.slots.wait_idle()
    assert released == [user.id]
    async with context.session_factory() as session:
        assert await user_dao.get_user(session, user.id) is None
        rows = [slot for slot in await qq_slot_dao.list_slots(session) if slot.id != LEGACY_SLOT_ID]
    assert [(slot.state, slot.fault, slot.user_id) for slot in rows] == [(SlotState.FREE, None, None)] * SLOT_COUNT


async def test_disabling_stops_study_tasks(slot_env, owner_user, make_slot_user, monkeypatch) -> None:
    context = await slot_env(SLOT_COUNT).open_context(operator_id=owner_user.id)
    user = await make_slot_user(context, 1)
    released: list[int] = []

    async def release_study(user_id: int) -> None:
        released.append(user_id)

    monkeypatch.setattr(context.study_accounts, "release_user", release_study)
    await context.user_admin.disable(owner_user, user.id)
    assert released == [user.id]


async def test_disabling_suspends_the_rest_when_one_slot_fails(
    slot_env, owner_user, make_slot_user, monkeypatch
) -> None:
    context = await slot_env(SLOT_COUNT).open_context(operator_id=owner_user.id)
    user = await make_slot_user(context, 1)
    for slot_id in (2, 3):
        await make_slot_user(context, slot_id, user=user)
    suspend = context.slots.suspend

    async def fail_second(slot_id: int, **kwargs) -> None:
        if slot_id == 2:
            raise SlotOperationError(slot_id, SlotStep.STOP_INSTANCE)
        await suspend(slot_id, **kwargs)

    monkeypatch.setattr(context.slots, "suspend", fail_second)
    await context.user_admin.disable(owner_user, user.id)
    async with context.session_factory() as session:
        assert (await user_dao.get_user(session, user.id)).status == UserStatus.DISABLED
        states = {slot.id: slot.state for slot in await qq_slot_dao.list_by_user(session, user.id)}
    assert states == {1: SlotState.SUSPENDED, 2: SlotState.ASSIGNED, 3: SlotState.SUSPENDED}


async def test_real_lifecycle_behind_admin_actions(slot_env, owner_user, make_slot_user) -> None:
    slots = slot_env(SLOT_COUNT)
    context = await slots.open_context(operator_id=owner_user.id)
    reclaimed, deleted, disabled = [await make_slot_user(context, slot_id) for slot_id in (1, 2, 3)]
    credentials = [Reauth(owner_user.password, code) for code in _distinct_codes(owner_user)]
    await context.slot_admin.reclaim(owner_user, 1, credentials[0], expected_user_id=reclaimed.id)
    await context.user_admin.delete_user(owner_user, deleted.id, credentials[1])
    await context.user_admin.disable(owner_user, disabled.id)
    await context.slots.wait_idle()
    async with context.session_factory() as session:
        rows = {slot.id: slot for slot in await qq_slot_dao.list_slots(session)}
        assert await user_dao.get_user(session, reclaimed.id) is not None
        assert await user_dao.get_user(session, deleted.id) is None
    for slot_id in (1, 2):
        assert (rows[slot_id].state, rows[slot_id].fault, rows[slot_id].user_id) == (SlotState.FREE, None, None)
    assert (rows[3].state, rows[3].user_id) == (SlotState.SUSPENDED, disabled.id)


def _distinct_codes(user: TestUser) -> list[str]:
    """上一个与当前时间窗的验证码：同一个码用过就不能再用。"""
    totp, now = pyotp.TOTP(user.totp_seed), int(time.time())
    return [totp.at(now - totp.interval), totp.at(now)]
