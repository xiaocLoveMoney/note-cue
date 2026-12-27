"""权限矩阵：CONTRACT.md「角色与权限」表里的每个权限点 × 每个角色，以及 ``/admin`` 下每条路由 × 七种身份
（未登录、pending、disabled、user、staff、admin、owner）的允许 / 拒绝；再从 Web 层覆盖等级规则。

``/admin`` 的路由从应用的路由表枚举，与 ``ADMIN_ROUTE_PERMISSIONS`` 逐条核对：新增管理路由没有登记权限点时
``test_every_admin_route_is_registered`` 失败。
"""

import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from urllib.parse import parse_qs, urlsplit

import httpx
import pyotp
import pytest
from sqlalchemy import func, select

from note_cue.api.admin_routes import AdminNotice
from note_cue.clock import now_millis
from note_cue.consts.auth_consts import ROLE_PERMISSIONS, Permission, Role, UserStatus, has_permission, outranks
from note_cue.consts.slot_consts import LEGACY_SLOT_ID, SlotFault, SlotState
from note_cue.dao import user_dao
from note_cue.manager.password_hasher import token_digest
from note_cue.model.orm import Announcement, AppUser, AuthToken, InviteCode, QqSlot
from tests.conftest import TEST_BASE_URL, WebEnv
from tests.fakes import TEST_SECRET_BYTES, TestUser, login_as
from tests.web_support import RouteKey, isolate_rate_limiters, list_route_keys

HTTP_OK = 200
HTTP_SEE_OTHER = 303
HTTP_FORBIDDEN = 403
LOGIN_PATH = "/login"
ADMIN_PREFIX = "/admin"
ONE_DAY_MILLIS = 86_400_000
INVITE_MAX_USES = 1
ANNOUNCEMENT_BODY = "停机维护"
SMTP_PORT = "465"
SMTP_SECURITY = "ssl"
FAILURE_NOTICES = frozenset(
    {
        AdminNotice.STATE_CONFLICT,
        AdminNotice.REAUTH_FAILED,
        AdminNotice.REAUTH_LOCKED,
        AdminNotice.INVALID,
        AdminNotice.RESET_MAIL_UNAVAILABLE,
        AdminNotice.RESET_MAIL_FAILED,
        AdminNotice.SLOT_CONFLICT,
        AdminNotice.SLOT_TARGET_INVALID,
        AdminNotice.SLOT_EGRESS_REQUIRED,
        AdminNotice.SLOT_MANIFEST_MISSING,
    }
)
"""允许的请求跳回时不该带的提示：带了说明动作没有真的执行（表单或前置状态没准备对），用例就失去了意义。"""

STAFF_AND_UP = frozenset({Role.STAFF, Role.ADMIN, Role.OWNER})
ADMIN_AND_UP = frozenset({Role.ADMIN, Role.OWNER})
OWNER_ONLY = frozenset({Role.OWNER})

CONTRACT_MATRIX: dict[Permission, frozenset[Role]] = {
    Permission.USER_VIEW_META: STAFF_AND_UP,
    Permission.USER_APPROVE: STAFF_AND_UP,
    Permission.USER_DISABLE: STAFF_AND_UP,
    Permission.USER_RESET_PASSWORD_LINK: STAFF_AND_UP,
    Permission.USER_RESET_LINK_VIEW: OWNER_ONLY,
    Permission.USER_FORCE_LOGOUT: STAFF_AND_UP,
    Permission.INVITE_MANAGE: STAFF_AND_UP,
    Permission.USER_CHANGE_ROLE: ADMIN_AND_UP,
    Permission.USER_DELETE: ADMIN_AND_UP,
    Permission.AUDIT_VIEW: ADMIN_AND_UP,
    Permission.SYSTEM_SETTINGS: ADMIN_AND_UP,
    Permission.SYSTEM_SMTP: OWNER_ONLY,
    Permission.ANNOUNCEMENT_MANAGE: ADMIN_AND_UP,
    Permission.SLOT_MANAGE: ADMIN_AND_UP,
    Permission.USER_GRANT_ADMIN: OWNER_ONLY,
    Permission.OWNER_TRANSFER: OWNER_ONLY,
    Permission.SYSTEM_UPDATE: OWNER_ONLY,
}
"""CONTRACT.md「角色与权限」表，原样抄写；普通用户没有任何权限点。

2026-12-21 安全审阅后协调者调整：系统 SMTP 的查看、修改、测试只有 owner（``system.smtp``）；重置口令在配了
系统发信时 staff 及以上可发起、链接只发到目标邮箱，没配时只有 owner 能生成并看到链接（``user.reset_link_view``）。
"""

ADMIN_ROUTE_PERMISSIONS: dict[RouteKey, Permission] = {
    ("GET", "/admin/users"): Permission.USER_VIEW_META,
    ("GET", "/admin/users/{user_id}"): Permission.USER_VIEW_META,
    ("POST", "/admin/users/{user_id}/approve"): Permission.USER_APPROVE,
    ("POST", "/admin/users/{user_id}/reject"): Permission.USER_APPROVE,
    ("POST", "/admin/users/{user_id}/disable"): Permission.USER_DISABLE,
    ("POST", "/admin/users/{user_id}/enable"): Permission.USER_DISABLE,
    ("POST", "/admin/users/{user_id}/force-logout"): Permission.USER_FORCE_LOGOUT,
    ("POST", "/admin/users/{user_id}/reset-link"): Permission.USER_RESET_PASSWORD_LINK,
    ("POST", "/admin/users/{user_id}/role"): Permission.USER_CHANGE_ROLE,
    ("POST", "/admin/users/{user_id}/delete"): Permission.USER_DELETE,
    ("POST", "/admin/owner/transfer"): Permission.OWNER_TRANSFER,
    ("GET", "/admin/invites"): Permission.INVITE_MANAGE,
    ("POST", "/admin/invites"): Permission.INVITE_MANAGE,
    ("POST", "/admin/invites/{invite_id}/revoke"): Permission.INVITE_MANAGE,
    ("GET", "/admin/audit"): Permission.AUDIT_VIEW,
    ("GET", "/admin/system"): Permission.SYSTEM_SETTINGS,
    ("POST", "/admin/system"): Permission.SYSTEM_SETTINGS,
    ("POST", "/admin/system/quota"): Permission.SYSTEM_SETTINGS,
    ("POST", "/admin/users/{user_id}/quota"): Permission.SYSTEM_SETTINGS,
    ("POST", "/admin/system/smtp"): Permission.SYSTEM_SMTP,
    ("POST", "/admin/system/smtp/test"): Permission.SYSTEM_SMTP,
    ("GET", "/admin/announcements"): Permission.ANNOUNCEMENT_MANAGE,
    ("POST", "/admin/announcements"): Permission.ANNOUNCEMENT_MANAGE,
    ("POST", "/admin/announcements/{announcement_id}/toggle"): Permission.ANNOUNCEMENT_MANAGE,
    ("POST", "/admin/announcements/{announcement_id}/delete"): Permission.ANNOUNCEMENT_MANAGE,
    ("GET", "/admin/slots"): Permission.SLOT_MANAGE,
    ("GET", "/admin/slots/{slot_id}/logs"): Permission.SLOT_MANAGE,
    ("POST", "/admin/slots/{slot_id}/assign"): Permission.SLOT_MANAGE,
    ("POST", "/admin/slots/{slot_id}/reclaim"): Permission.SLOT_MANAGE,
    ("POST", "/admin/slots/{slot_id}/disable"): Permission.SLOT_MANAGE,
    ("POST", "/admin/slots/{slot_id}/enable"): Permission.SLOT_MANAGE,
    ("POST", "/admin/slots/{slot_id}/clear-fault"): Permission.SLOT_MANAGE,
    ("POST", "/admin/slots/{slot_id}/retry"): Permission.SLOT_MANAGE,
}
"""CONTRACT.md「路由与模板」里 M 的每条管理路由要求的权限点。``user.grant_admin`` 与 ``user.reset_link_view``
没有独立路由，见专门的用例；矩阵里的重置链接按「配了系统发信」走。"""

TARGET_STATUS: dict[RouteKey, UserStatus] = {
    ("POST", "/admin/users/{user_id}/approve"): UserStatus.PENDING,
    ("POST", "/admin/users/{user_id}/reject"): UserStatus.PENDING,
    ("POST", "/admin/users/{user_id}/enable"): UserStatus.DISABLED,
}
"""动作对象的初始状态，让允许的请求真的走通；没列出的用 active。"""


MATRIX_SLOT_ID = LEGACY_SLOT_ID + 1
SLOT_SETUP: dict[RouteKey, tuple[SlotState, SlotFault | None]] = {
    ("POST", "/admin/slots/{slot_id}/reclaim"): (SlotState.ASSIGNED, None),
    ("POST", "/admin/slots/{slot_id}/enable"): (SlotState.DISABLED, None),
    ("POST", "/admin/slots/{slot_id}/clear-fault"): (SlotState.PROVISIONING, SlotFault.PROVISION_FAILED),
    ("POST", "/admin/slots/{slot_id}/retry"): (SlotState.PROVISIONING, SlotFault.PROVISION_FAILED),
}
"""槽位的初始状态，让允许的请求真的走通；没列出的是空闲。除空闲与停用外由动作对象占用。"""


class Principal(StrEnum):
    """请求者身份。pending、disabled 用 admin 角色建，证明账号状态先于角色生效。"""

    ANONYMOUS = "anonymous"
    PENDING = "pending"
    DISABLED = "disabled"
    USER = "user"
    STAFF = "staff"
    ADMIN = "admin"
    OWNER = "owner"


PRINCIPAL_ROLES: dict[Principal, Role] = {
    Principal.USER: Role.USER,
    Principal.STAFF: Role.STAFF,
    Principal.ADMIN: Role.ADMIN,
    Principal.OWNER: Role.OWNER,
}
"""登录有效的身份对应的角色；其余三种没有有效会话。"""
INACTIVE_PRINCIPALS: dict[Principal, UserStatus] = {
    Principal.PENDING: UserStatus.PENDING,
    Principal.DISABLED: UserStatus.DISABLED,
}


def totp_now(user: TestUser) -> str:
    return pyotp.TOTP(user.totp_seed).now() if user.totp_seed else ""


def reauth_fields(actor: TestUser | None) -> dict[str, str]:
    """敏感动作的二次验证字段：操作者的口令与当前验证码（未登录时为空）。"""
    if actor is None:
        return {"current_password": "", "totp_code": ""}
    return {"current_password": actor.password, "totp_code": totp_now(actor)}


def is_login_redirect(response: httpx.Response) -> bool:
    return response.status_code == HTTP_SEE_OTHER and response.headers.get("location", "").startswith(LOGIN_PATH)


@pytest.fixture(autouse=True)
def fresh_limiters(monkeypatch: pytest.MonkeyPatch) -> None:
    isolate_rate_limiters(monkeypatch)


ClientFor = Callable[[TestUser | None], Awaitable[tuple[httpx.AsyncClient, str]]]


@pytest.fixture
async def client_for(web: WebEnv) -> AsyncIterator[ClientFor]:
    """为指定账号建一个已登录的客户端（同一个应用）；传 None 得到未登录的客户端。"""
    app = web.client._transport.app  # noqa: SLF001 - 复用 web 夹具里的被测应用
    clients: list[httpx.AsyncClient] = []

    async def make(user: TestUser | None) -> tuple[httpx.AsyncClient, str]:
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=TEST_BASE_URL)
        clients.append(client)
        if user is None:
            return client, secrets.token_urlsafe(TEST_SECRET_BYTES)
        return client, await login_as(client, user)

    yield make
    for client in clients:
        await client.aclose()


class ResetMailer:
    """``AuthService`` 发重置邮件那两个方法的替身：可切换「配没配系统发信」，记下发给了谁（链接只发到目标邮箱）。"""

    def __init__(self, *, is_available: bool) -> None:
        self.is_available = is_available
        self.sent_to: list[int] = []

    async def is_mail_available(self) -> bool:
        return self.is_available

    async def send_admin_reset_mail(self, user_id: int, plain: str) -> bool:
        assert plain
        self.sent_to.append(user_id)
        return True


def install_reset_mailer(web: WebEnv, monkeypatch: pytest.MonkeyPatch, *, is_available: bool) -> ResetMailer:
    mailer = ResetMailer(is_available=is_available)
    monkeypatch.setattr(web.context.auth, "is_mail_available", mailer.is_mail_available)
    monkeypatch.setattr(web.context.auth, "send_admin_reset_mail", mailer.send_admin_reset_mail)
    return mailer


class SlotGatewayStub:
    """只会返回空日志的槽位网关。"""

    async def get_instance_logs(self, name: str) -> list[str]:
        assert name
        return []


def stub_slot_backend(web: WebEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    """矩阵只验证权限：槽位的后台流程与 LLBot 换成立即成功的替身（流程本身由槽位的测试覆盖）。"""

    async def succeed(*_args: object, **_kwargs: object) -> bool:
        return True

    async def for_slot(_slot_id: int) -> SlotGatewayStub:
        return SlotGatewayStub()

    for name in ("assign", "reclaim", "set_disabled", "clear_fault", "retry"):
        monkeypatch.setattr(web.context.slots, name, succeed)
    monkeypatch.setattr(web.context.gateways, "for_slot", for_slot)


async def load(web: WebEnv, user_id: int) -> AppUser | None:
    async with web.context.session_factory() as session:
        return await user_dao.get_user(session, user_id)


# ---------------------------------------------------------------- 权限点 × 角色


def test_contract_matrix_lists_every_permission() -> None:
    assert set(CONTRACT_MATRIX) == set(Permission)
    assert ROLE_PERMISSIONS[Role.USER] == frozenset()


@pytest.mark.parametrize("role", list(Role))
@pytest.mark.parametrize("permission", list(Permission))
def test_permission_point(permission: Permission, role: Role) -> None:
    assert has_permission(role, permission) == (role in CONTRACT_MATRIX[permission])


# ---------------------------------------------------------------- 管理路由 × 身份


async def test_every_admin_route_is_registered(web: WebEnv) -> None:
    routes = list_route_keys(web.client._transport.app)  # noqa: SLF001 - 取被测应用
    admin_routes = {key for key in routes if key[1].startswith(ADMIN_PREFIX)}
    assert admin_routes - set(ADMIN_ROUTE_PERMISSIONS) == set(), "新增的管理路由没有登记到权限矩阵"
    assert set(ADMIN_ROUTE_PERMISSIONS) - admin_routes == set(), "权限矩阵里有已经不存在的管理路由"


@dataclass(slots=True)
class Scenario:
    client: httpx.AsyncClient
    csrf: str
    actor: TestUser | None
    path_values: dict[str, int]
    target: TestUser


async def _scenario(web: WebEnv, make_user, client_for: ClientFor, principal: Principal, route: RouteKey) -> Scenario:
    """建好请求者、动作对象（普通用户，等级低于任何管理角色）、一张邀请码与一条公告。"""
    actor: TestUser | None = None
    if principal == Principal.OWNER:
        actor = web.owner
    elif principal in PRINCIPAL_ROLES:
        actor = await make_user(role=PRINCIPAL_ROLES[principal])
    elif principal in INACTIVE_PRINCIPALS:
        actor = await make_user(role=Role.ADMIN, status=INACTIVE_PRINCIPALS[principal])
    target = await make_user(role=Role.USER, status=TARGET_STATUS.get(route, UserStatus.ACTIVE))
    now = now_millis()
    async with web.context.session_factory() as session:
        invite = InviteCode(
            code_hash=token_digest(secrets.token_urlsafe(TEST_SECRET_BYTES)),
            note="",
            max_uses=INVITE_MAX_USES,
            used_count=0,
            is_revoked=False,
            expires_at=now + ONE_DAY_MILLIS,
            # staff 只能吊销自己建的，邀请码记在请求者名下，允许的请求才能真的走通
            created_by=actor.id if actor is not None else web.owner.id,
            gmt_create=now,
            gmt_modified=now,
        )
        announcement = Announcement(
            body=ANNOUNCEMENT_BODY, is_active=True, created_by=web.owner.id, gmt_create=now, gmt_modified=now
        )
        state, fault = SLOT_SETUP.get(route, (SlotState.FREE, None))
        slot = QqSlot(
            id=MATRIX_SLOT_ID,
            service_name=f"slot{MATRIX_SLOT_ID}-llbot",
            webui_url="",
            onebot_ws_url="",
            data_dir="",
            has_egress=True,
            is_reclaimable=True,
            state=state,
            fault=fault,
            user_id=None if state in (SlotState.FREE, SlotState.DISABLED) else target.id,
            gmt_create=now,
            gmt_modified=now,
        )
        session.add_all([invite, announcement, slot])
        await session.commit()
        path_values = {"user_id": target.id, "invite_id": invite.id, "announcement_id": announcement.id}
        path_values["slot_id"] = slot.id
    if principal == Principal.OWNER:
        return Scenario(web.client, web.csrf, actor, path_values, target)
    client, csrf = await client_for(actor)
    return Scenario(client, csrf, actor, path_values, target)


def _form(route: RouteKey, scenario: Scenario) -> dict[str, str]:
    """让允许的请求真的执行成功的表单。"""
    form = {"csrf_token": scenario.csrf}
    path = route[1]
    if path.endswith(("/role", "/delete", "/transfer")) and "announcements" not in path:
        form.update(reauth_fields(scenario.actor))
    if path.endswith("/reclaim"):
        fields = reauth_fields(scenario.actor)
        form.update({"password": fields["current_password"], "code": fields["totp_code"]})
        form["expected_user_id"] = str(scenario.target.id)
    if path.endswith("/assign"):
        form["username"] = scenario.target.username
    if path.endswith("/role"):
        form["role"] = Role.STAFF.value
    if path.endswith("/transfer"):
        form["target_user_id"] = str(scenario.target.id)
    if route == ("POST", "/admin/announcements"):
        form["body"] = ANNOUNCEMENT_BODY
    if route == ("POST", "/admin/system"):
        form["registration_open"] = "on"
    if route == ("POST", "/admin/system/quota"):
        form.update({"group_limit": "0", "retention_days": "0"})
    if route == ("POST", "/admin/system/smtp"):
        form.update({"smtp_port": SMTP_PORT, "smtp_security": SMTP_SECURITY, "mail_from_name": "note-cue"})
    return form


def _expected_allowed(principal: Principal, permission: Permission) -> bool:
    role = PRINCIPAL_ROLES.get(principal)
    return role is not None and role in CONTRACT_MATRIX[permission]


@pytest.mark.parametrize("principal", list(Principal))
@pytest.mark.parametrize("route", sorted(ADMIN_ROUTE_PERMISSIONS), ids=" ".join)
async def test_admin_route_matrix(
    web: WebEnv, make_user, client_for: ClientFor, monkeypatch: pytest.MonkeyPatch, route: RouteKey, principal
) -> None:
    install_reset_mailer(web, monkeypatch, is_available=True)
    stub_slot_backend(web, monkeypatch)
    scenario = await _scenario(web, make_user, client_for, principal, route)
    method, template = route
    path = template.format(**scenario.path_values)
    data = _form(route, scenario) if method == "POST" else None
    response = await scenario.client.request(method, path, data=data)
    if _expected_allowed(principal, ADMIN_ROUTE_PERMISSIONS[route]):
        assert response.status_code in (HTTP_OK, HTTP_SEE_OTHER), response.status_code
        assert not is_login_redirect(response)
        notice = parse_qs(urlsplit(response.headers.get("location", "")).query).get("notice", [""])[0]
        assert notice not in FAILURE_NOTICES, notice
        return
    if principal in PRINCIPAL_ROLES:
        assert response.status_code == HTTP_FORBIDDEN
    else:
        assert is_login_redirect(response)
    # 被拒的请求不改动对象账号
    row = await load(web, scenario.target.id)
    assert row is not None and row.status == TARGET_STATUS.get(route, UserStatus.ACTIVE) and row.role == Role.USER


# ---------------------------------------------------------------- 等级规则（经 Web 层）


@pytest.fixture
def lenient_totp(web: WebEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    """同一个测试里要连续做几次敏感动作：换成不防重放的校验（防重放由 A 的测试覆盖）。"""
    context = web.context

    async def verify(user_id: int, code: str) -> bool:
        row = await load(web, user_id)
        if row is None or row.totp_secret is None:
            return False
        seed = context.secret_box.for_user(user_id).decrypt(row.totp_secret)
        return pyotp.TOTP(seed).verify(code, valid_window=1)

    monkeypatch.setattr(context.totp, "verify", verify)


async def _actor_client(
    web: WebEnv, make_user, client_for: ClientFor, role: Role
) -> tuple[TestUser, httpx.AsyncClient, str]:
    if role == Role.OWNER:
        return web.owner, web.client, web.csrf
    actor = await make_user(role=role)
    client, csrf = await client_for(actor)
    return actor, client, csrf


MANAGEMENT_ACTORS = [Role.STAFF, Role.ADMIN, Role.OWNER]
NON_OWNER_TARGETS = [Role.USER, Role.STAFF, Role.ADMIN]


@pytest.mark.parametrize("target_role", NON_OWNER_TARGETS)
@pytest.mark.parametrize("actor_role", MANAGEMENT_ACTORS)
async def test_actor_must_strictly_outrank_target(web, make_user, client_for, actor_role, target_role) -> None:
    actor, client, csrf = await _actor_client(web, make_user, client_for, actor_role)
    target = await make_user(role=target_role)
    before = await load(web, target.id)
    assert before is not None
    for action in ("force-logout", "disable"):
        response = await client.post(f"/admin/users/{target.id}/{action}", data={"csrf_token": csrf})
        if outranks(actor_role, target_role):
            assert response.status_code == HTTP_SEE_OTHER, action
        else:
            assert response.status_code == HTTP_FORBIDDEN, action
    after = await load(web, target.id)
    assert after is not None
    if outranks(actor_role, target_role):
        assert after.status == UserStatus.DISABLED and after.session_version > before.session_version
    else:
        assert (after.status, after.session_version) == (UserStatus.ACTIVE, before.session_version)


@pytest.mark.usefixtures("lenient_totp")
@pytest.mark.parametrize("actor_role", [Role.STAFF, Role.ADMIN])
async def test_owner_cannot_be_demoted_disabled_or_deleted(web, make_user, client_for, actor_role) -> None:
    actor, client, csrf = await _actor_client(web, make_user, client_for, actor_role)
    owner_id = web.owner.id
    before = await load(web, owner_id)
    assert before is not None
    requests = {
        "disable": {},
        "force-logout": {},
        "reset-link": {},
        "role": {"role": Role.USER.value, **reauth_fields(actor)},
        "delete": reauth_fields(actor),
    }
    for action, extra in requests.items():
        response = await client.post(f"/admin/users/{owner_id}/{action}", data={"csrf_token": csrf, **extra})
        assert response.status_code == HTTP_FORBIDDEN, action
    after = await load(web, owner_id)
    assert after is not None
    assert (after.role, after.status, after.session_version) == (Role.OWNER, UserStatus.ACTIVE, before.session_version)


@pytest.mark.usefixtures("lenient_totp")
@pytest.mark.parametrize("actor_role", MANAGEMENT_ACTORS)
async def test_cannot_operate_on_self(web, make_user, client_for, actor_role) -> None:
    actor, client, csrf = await _actor_client(web, make_user, client_for, actor_role)
    before = await load(web, actor.id)
    assert before is not None
    lower_role = Role.USER.value
    requests = {
        "role": {"role": lower_role, **reauth_fields(actor)},
        "disable": {},
        "force-logout": {},
        "reset-link": {},
        "delete": reauth_fields(actor),
    }
    for action, extra in requests.items():
        response = await client.post(f"/admin/users/{actor.id}/{action}", data={"csrf_token": csrf, **extra})
        assert response.status_code == HTTP_FORBIDDEN, action
    transfer = {"csrf_token": csrf, "target_user_id": str(actor.id), **reauth_fields(actor)}
    assert (await client.post("/admin/owner/transfer", data=transfer)).status_code == HTTP_FORBIDDEN
    after = await load(web, actor.id)
    assert after is not None
    assert (after.role, after.status, after.session_version) == (actor_role, UserStatus.ACTIVE, before.session_version)


async def role_of(web: WebEnv, user_id: int) -> Role | None:
    row = await load(web, user_id)
    return None if row is None else Role(row.role)


async def _owner_count(web: WebEnv) -> int:
    async with web.context.session_factory() as session:
        return int(await session.scalar(select(func.count()).select_from(AppUser).where(AppUser.role == Role.OWNER)))


@pytest.mark.usefixtures("lenient_totp")
async def test_owner_is_unique_and_only_owner_grants_admin(web, make_user, client_for) -> None:
    admin, admin_client, admin_csrf = await _actor_client(web, make_user, client_for, Role.ADMIN)
    user = await make_user(role=Role.USER)
    # admin 不能任免 admin，也不能把人提成 owner
    for role in (Role.ADMIN, Role.OWNER):
        form = {"csrf_token": admin_csrf, "role": role.value, **reauth_fields(admin)}
        response = await admin_client.post(f"/admin/users/{user.id}/role", data=form)
        assert response.status_code == HTTP_FORBIDDEN, role
    # owner 也不能经改角色再造一个 owner；只能转让
    form = {"csrf_token": web.csrf, "role": Role.OWNER.value, **reauth_fields(web.owner)}
    assert (await web.client.post(f"/admin/users/{user.id}/role", data=form)).status_code == HTTP_FORBIDDEN
    assert await role_of(web, user.id) == Role.USER
    form = {"csrf_token": web.csrf, "role": Role.ADMIN.value, **reauth_fields(web.owner)}
    assert (await web.client.post(f"/admin/users/{user.id}/role", data=form)).status_code == HTTP_SEE_OTHER
    assert await role_of(web, user.id) == Role.ADMIN
    assert await _owner_count(web) == 1
    form = {"csrf_token": web.csrf, "target_user_id": str(admin.id), **reauth_fields(web.owner)}
    assert (await web.client.post("/admin/owner/transfer", data=form)).status_code == HTTP_SEE_OTHER
    assert await _owner_count(web) == 1
    assert await role_of(web, admin.id) == Role.OWNER
    assert await role_of(web, web.owner.id) == Role.ADMIN


async def test_owner_cannot_delete_own_account(web) -> None:
    form = {"csrf_token": web.csrf, "current_password": web.owner.password, "code": totp_now(web.owner)}
    assert (await web.client.post("/account/delete", data=form)).status_code == HTTP_FORBIDDEN
    assert (await load(web, web.owner.id)) is not None


# ---------------------------------------------------------------- 重置口令：配没配系统发信


RESET_TOKEN_MARKER = "/reset-password?token="


@pytest.mark.parametrize("is_mail_available", [True, False])
@pytest.mark.parametrize("actor_role", MANAGEMENT_ACTORS)
async def test_reset_link_delivery(web, make_user, client_for, monkeypatch, actor_role, is_mail_available) -> None:
    mailer = install_reset_mailer(web, monkeypatch, is_available=is_mail_available)
    actor, client, csrf = await _actor_client(web, make_user, client_for, actor_role)
    target = await make_user(role=Role.USER)
    response = await client.post(f"/admin/users/{target.id}/reset-link", data={"csrf_token": csrf})
    async with web.context.session_factory() as session:
        token_count = await session.scalar(
            select(func.count()).select_from(AuthToken).where(AuthToken.user_id == target.id)
        )
    notice = parse_qs(urlsplit(response.headers.get("location", "")).query).get("notice", [""])[0]
    if is_mail_available:
        # 配了发信：谁发起都只发到目标邮箱，页面上看不到链接
        assert response.status_code == HTTP_SEE_OTHER and notice == AdminNotice.RESET_LINK_MAILED
        assert mailer.sent_to == [target.id] and token_count == 1
    elif has_permission(actor_role, Permission.USER_RESET_LINK_VIEW):
        # 没配发信：只有 owner 能生成并亲眼看到链接
        assert response.status_code == HTTP_OK and RESET_TOKEN_MARKER in response.text
        assert mailer.sent_to == [] and token_count == 1
    else:
        assert response.status_code == HTTP_SEE_OTHER and notice == AdminNotice.RESET_MAIL_UNAVAILABLE
        assert mailer.sent_to == [] and token_count == 0
    assert RESET_TOKEN_MARKER not in response.headers.get("location", "")


async def test_plain_user_cannot_request_reset_link(web, make_user, client_for, monkeypatch) -> None:
    install_reset_mailer(web, monkeypatch, is_available=True)
    user = await make_user(role=Role.USER)
    target = await make_user(role=Role.USER)
    client, csrf = await client_for(user)
    response = await client.post(f"/admin/users/{target.id}/reset-link", data={"csrf_token": csrf})
    assert response.status_code == HTTP_FORBIDDEN
