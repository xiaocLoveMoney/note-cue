"""管理后台的权限矩阵：每条管理路由 × 七种身份，再从 Web 层覆盖等级规则、自我操作保护与二次验证。

路由从应用的路由表枚举，与 ``ROUTE_PERMISSIONS`` 逐条核对：新增管理路由没有登记权限点时
``test_every_admin_route_is_registered`` 失败。
"""

import ast
import asyncio
import secrets
from dataclasses import dataclass
from email.message import EmailMessage
from enum import StrEnum
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pyotp
import pytest
from fastapi.routing import iter_route_contexts

import note_cue_hub.api
from note_cue.api.security import LoginRateLimiter, WindowRateLimiter
from note_cue.clock import now_millis
from note_cue.consts.auth_consts import Permission, Role, UserStatus, outranks
from note_cue.consts.web_consts import LOGIN_MAX_FAILURES
from note_cue.dao import invite_dao, user_dao
from note_cue.manager import mailer
from note_cue.manager.password_hasher import token_digest
from note_cue.model.account_orm import AppUser, InviteCode
from note_cue.service import user_admin_service
from note_cue_hub.api import admin_reauth, admin_system_routes
from note_cue_hub.consts.auth_consts import HubPermission
from note_cue_hub.consts.node_consts import NODE_PUBLIC_ID_BYTES
from note_cue_hub.consts.release_consts import ReleaseState
from note_cue_hub.dao import node_dao
from note_cue_hub.model.orm import Release
from tests.fakes import TEST_SECRET_BYTES, TestUser
from tests.hub.conftest import HubWebEnv, MakeHubUser, MakeNode, hub_login
from tests.hub.release_fakes import make_release

HTTP_OK = 200
HTTP_SEE_OTHER = 303
HTTP_FORBIDDEN = 403
ONE_DAY_MILLIS = 86_400_000
TEST_MAX_PER_HOUR = 5
FAILURE_NOTICES = {
    "state_conflict",
    "reauth_failed",
    "reauth_locked",
    "invalid",
    "reset_mail_unavailable",
    "reset_mail_failed",
    "smtp_test_skipped",
    "smtp_test_failed",
    "rate_limited",
    "node_conflict",
    "release_conflict",
}
"""允许的请求不该带的提示：带了说明动作没有真的执行，用例就失去了意义。"""

RouteKey = tuple[str, str]
STAFF_AND_UP = frozenset({Role.STAFF, Role.ADMIN, Role.OWNER})
ADMIN_AND_UP = frozenset({Role.ADMIN, Role.OWNER})
OWNER_ONLY = frozenset({Role.OWNER})

PERMISSION_ROLES: dict[Permission | HubPermission, frozenset[Role]] = {
    Permission.USER_VIEW_META: STAFF_AND_UP,
    Permission.USER_APPROVE: STAFF_AND_UP,
    Permission.USER_DISABLE: STAFF_AND_UP,
    Permission.USER_RESET_PASSWORD_LINK: STAFF_AND_UP,
    Permission.USER_FORCE_LOGOUT: STAFF_AND_UP,
    Permission.INVITE_MANAGE: STAFF_AND_UP,
    Permission.USER_CHANGE_ROLE: ADMIN_AND_UP,
    Permission.USER_DELETE: ADMIN_AND_UP,
    Permission.AUDIT_VIEW: ADMIN_AND_UP,
    Permission.SYSTEM_SETTINGS: ADMIN_AND_UP,
    HubPermission.NODE_VIEW_ALL: ADMIN_AND_UP,
    HubPermission.NODE_REVOKE: ADMIN_AND_UP,
    HubPermission.RELEASE_VIEW: ADMIN_AND_UP,
    HubPermission.RELEASE_PAUSE: ADMIN_AND_UP,
    HubPermission.RELEASE_MANAGE: OWNER_ONLY,
    Permission.SYSTEM_SMTP: OWNER_ONLY,
    Permission.OWNER_TRANSFER: OWNER_ONLY,
}
"""按契约的权限表抄写，不从代码里的映射推导。"""
ROUTE_PERMISSIONS: dict[RouteKey, Permission | HubPermission] = {
    ("GET", "/admin"): Permission.USER_VIEW_META,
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
    ("POST", "/admin/system/smtp"): Permission.SYSTEM_SMTP,
    ("POST", "/admin/system/smtp/test"): Permission.SYSTEM_SMTP,
    ("GET", "/admin/nodes"): HubPermission.NODE_VIEW_ALL,
    ("GET", "/admin/nodes/{public_id}"): HubPermission.NODE_VIEW_ALL,
    ("POST", "/admin/nodes/{public_id}/revoke"): HubPermission.NODE_REVOKE,
    ("POST", "/admin/system/rollout"): HubPermission.RELEASE_MANAGE,
    ("POST", "/admin/system/release-address"): HubPermission.RELEASE_MANAGE,
    ("GET", "/admin/releases"): HubPermission.RELEASE_VIEW,
    ("GET", "/admin/releases/{sequence}"): HubPermission.RELEASE_VIEW,
    ("POST", "/admin/releases/{sequence}/pause"): HubPermission.RELEASE_PAUSE,
    ("POST", "/admin/releases/{sequence}/approve"): HubPermission.RELEASE_MANAGE,
    ("POST", "/admin/releases/{sequence}/resume"): HubPermission.RELEASE_MANAGE,
    ("POST", "/admin/releases/{sequence}/withdraw"): HubPermission.RELEASE_MANAGE,
}
TARGET_STATUS: dict[RouteKey, UserStatus] = {
    ("POST", "/admin/users/{user_id}/approve"): UserStatus.PENDING,
    ("POST", "/admin/users/{user_id}/reject"): UserStatus.PENDING,
    ("POST", "/admin/users/{user_id}/enable"): UserStatus.DISABLED,
}
"""动作对象的初始状态，让允许的请求真的走通；没列出的用 active。"""
RELEASE_SEQUENCE = 7
RELEASE_STATES: dict[RouteKey, ReleaseState] = {
    ("POST", "/admin/releases/{sequence}/pause"): ReleaseState.ROLLING,
    ("POST", "/admin/releases/{sequence}/resume"): ReleaseState.PAUSED,
}
"""版本的初始状态；没列出的用 ``AVAILABLE``。"""


class Principal(StrEnum):
    """请求者身份。pending、disabled 用 admin 角色建，证明账号状态先于角色生效。"""

    ANONYMOUS = "anonymous"
    PENDING = "pending"
    DISABLED = "disabled"
    USER = "user"
    STAFF = "staff"
    ADMIN = "admin"
    OWNER = "owner"


PRINCIPAL_ROLES = {
    Principal.USER: Role.USER,
    Principal.STAFF: Role.STAFF,
    Principal.ADMIN: Role.ADMIN,
    Principal.OWNER: Role.OWNER,
}
INACTIVE_PRINCIPALS = {Principal.PENDING: UserStatus.PENDING, Principal.DISABLED: UserStatus.DISABLED}


@dataclass(slots=True)
class Session:
    """一个请求者：客户端、CSRF token 与账号（未登录时账号为空）。"""

    client: httpx.AsyncClient
    csrf: str
    actor: TestUser | None

    async def post(self, path: str, **fields: str) -> httpx.Response:
        """带 CSRF token 提交表单。"""
        return await self.client.post(path, data={"csrf_token": self.csrf, **fields})


@pytest.fixture(autouse=True)
def fresh_limiters(monkeypatch: pytest.MonkeyPatch) -> None:
    """频控器是模块级单例，测试库里的用户 id 每次都从头开始：每个测试换新的。"""
    monkeypatch.setattr(admin_reauth, "reauth_limiter", LoginRateLimiter())
    for name in ("smtp_test_account_limiter", "smtp_test_ip_limiter"):
        monkeypatch.setattr(admin_system_routes, name, WindowRateLimiter(TEST_MAX_PER_HOUR))


@pytest.fixture
def lenient_totp(hub_web: HubWebEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    """同一个测试里要连续做几次敏感动作：换成不防重放的校验。"""
    context = hub_web.context

    async def verify(user_id: int, code: str) -> bool:
        row = await load(hub_web, user_id)
        assert row is not None and row.totp_secret is not None
        return pyotp.TOTP(context.secret_box.for_user(user_id).decrypt(row.totp_secret)).verify(code, valid_window=1)

    monkeypatch.setattr(context.totp, "verify", verify)


async def load(env: HubWebEnv, user_id: int) -> AppUser | None:
    async with env.context.session_factory() as session:
        return await user_dao.get_user(session, user_id)


async def open_session(env: HubWebEnv, make_hub_user: MakeHubUser, role: Role) -> Session:
    if role == Role.OWNER:
        return Session(env.client, env.csrf, env.owner)
    actor = await make_hub_user(role=role)
    client = env.open_client()
    return Session(client, await hub_login(client, actor), actor)


async def open_principal(env: HubWebEnv, make_hub_user: MakeHubUser, principal: Principal) -> Session:
    if principal in PRINCIPAL_ROLES:
        return await open_session(env, make_hub_user, PRINCIPAL_ROLES[principal])
    client = env.open_client()
    if principal == Principal.ANONYMOUS:
        return Session(client, secrets.token_urlsafe(TEST_SECRET_BYTES), None)
    actor = await make_hub_user(role=Role.ADMIN, status=INACTIVE_PRINCIPALS[principal])
    return Session(client, await hub_login(client, actor), actor)


def reauth(actor: TestUser | None) -> dict[str, str]:
    """二次验证字段：操作者的口令与当前验证码。"""
    if actor is None:
        return {}
    code = pyotp.TOTP(actor.totp_seed).now() if actor.totp_seed else ""
    return {"current_password": actor.password, "totp_code": code}


def notice_of(response: httpx.Response) -> str:
    return parse_qs(urlsplit(response.headers.get("location", "")).query).get("notice", [""])[0]


async def insert_invite(env: HubWebEnv, creator_id: int) -> int:
    now = now_millis()
    async with env.context.session_factory() as session:
        invite = InviteCode(
            code_hash=token_digest(secrets.token_urlsafe(TEST_SECRET_BYTES)),
            note="",
            max_uses=1,
            used_count=0,
            is_revoked=False,
            expires_at=now + ONE_DAY_MILLIS,
            created_by=creator_id,
            gmt_create=now,
            gmt_modified=now,
        )
        invite_id = (await invite_dao.insert_invite(session, invite)).id
        await session.commit()
    return invite_id


async def discard_mail(_config: mailer.SmtpConfig, _message: EmailMessage) -> None:
    """发信测试用的 ``send_email`` 替身：``user_admin_service`` 按名字导入它，``hub_mails`` 截不到。"""


# ---------- 路由 × 身份 ----------


def test_every_admin_route_is_registered(hub_web: HubWebEnv) -> None:
    app = hub_web.client._transport.app  # noqa: SLF001 -- 取被测应用
    routes = {
        (method, route.path)
        for route in iter_route_contexts(app.routes)
        for method in (route.methods or set()) - {"HEAD", "OPTIONS"}
        if route.path is not None and route.path.startswith("/admin")
    }
    assert routes == set(ROUTE_PERMISSIONS)


SENSITIVE_SUFFIXES = (
    "/role",
    "/delete",
    "/transfer",
    "}/revoke",
    "/approve",
    "/resume",
    "/withdraw",
    "/release-address",
)


async def insert_release(env: HubWebEnv, route: RouteKey) -> Release:
    """放一个处于合适状态的版本。"""
    release = make_release(RELEASE_SEQUENCE, RELEASE_STATES.get(route, ReleaseState.AVAILABLE))
    async with env.context.session_factory() as session:
        session.add(release)
        await session.commit()
    return release


async def release_state(env: HubWebEnv) -> str:
    async with env.context.session_factory() as session:
        release = await session.get(Release, RELEASE_SEQUENCE)
    assert release is not None
    return release.state


def matrix_form(route: RouteKey, actor: TestUser | None, target: TestUser) -> dict[str, str]:
    """让允许的请求真的执行成功的表单。"""
    path = route[1]
    form = reauth(actor) if path.endswith(SENSITIVE_SUFFIXES) else {}
    if path.endswith("/role"):
        form["role"] = Role.STAFF.value
    if path.endswith("/transfer"):
        form["target_user_id"] = str(target.id)
    if path.endswith("/rollout"):
        form["canary_hours"] = "24"
    if path.endswith("/smtp"):
        form |= {"smtp_port": "465", "smtp_security": "ssl", "mail_from_name": "note-cue"}
    return form


@pytest.mark.parametrize("principal", list(Principal))
@pytest.mark.parametrize("route", sorted(ROUTE_PERMISSIONS), ids=" ".join)
async def test_route_matrix(
    hub_web: HubWebEnv,
    make_hub_user: MakeHubUser,
    make_node: MakeNode,
    monkeypatch: pytest.MonkeyPatch,
    route: RouteKey,
    principal: Principal,
) -> None:
    monkeypatch.setattr(user_admin_service, "send_email", discard_mail)
    session = await open_principal(hub_web, make_hub_user, principal)
    status = TARGET_STATUS.get(route, UserStatus.ACTIVE)
    target = await make_hub_user(role=Role.USER, status=status)
    # 协管只能吊销自己生成的，邀请码记在请求者名下，允许的请求才能走通
    invite_id = await insert_invite(hub_web, session.actor.id if session.actor else hub_web.owner.id)
    node = await make_node(target)
    release = await insert_release(hub_web, route)
    method, template = route
    path = template.format(user_id=target.id, invite_id=invite_id, public_id=node.public_id, sequence=release.sequence)
    if method == "GET":
        response = await session.client.get(path)
    else:
        response = await session.post(path, **matrix_form(route, session.actor, target))
    role = PRINCIPAL_ROLES.get(principal)
    if role in PERMISSION_ROLES[ROUTE_PERMISSIONS[route]]:
        assert response.status_code in (HTTP_OK, HTTP_SEE_OTHER)
        assert response.headers.get("location", "") != "/login"
        assert notice_of(response) not in FAILURE_NOTICES
        return
    if role is None:
        assert (response.status_code, response.headers["location"]) == (HTTP_SEE_OTHER, "/login")
    else:
        assert response.status_code == HTTP_FORBIDDEN
    row = await load(hub_web, target.id)
    assert row is not None and (row.status, row.role) == (status, Role.USER)
    assert await release_state(hub_web) == release.state
    async with hub_web.context.session_factory() as db:
        kept = await node_dao.get_by_public_id(db, node.public_id)
    assert kept is not None and kept.token_hash == node.token_hash


POST_ROUTES = sorted(key for key in ROUTE_PERMISSIONS if key[0] == "POST")


@pytest.mark.parametrize("route", POST_ROUTES, ids=" ".join)
async def test_every_post_requires_csrf_token(hub_web: HubWebEnv, make_hub_user: MakeHubUser, route: RouteKey) -> None:
    target = await make_hub_user(status=TARGET_STATUS.get(route, UserStatus.ACTIVE))
    invite_id = await insert_invite(hub_web, hub_web.owner.id)
    public_id = secrets.token_hex(NODE_PUBLIC_ID_BYTES)
    path = route[1].format(user_id=target.id, invite_id=invite_id, public_id=public_id, sequence=RELEASE_SEQUENCE)
    form = {"csrf_token": secrets.token_urlsafe(), **matrix_form(route, hub_web.owner, target)}
    response = await hub_web.client.post(path, data=form)
    assert response.status_code == HTTP_FORBIDDEN
    assert "页面已过期" in response.text


def test_routes_do_not_compare_roles() -> None:
    """角色比较只能在共享服务与 ``user_action_policy`` 里：路由文件不得引用等级函数，也不得取具体角色。"""
    for path in Path(note_cue_hub.api.__file__).parent.glob("admin_*_routes.py"):
        nodes = list(ast.walk(ast.parse(path.read_text(encoding="utf-8"))))
        names = {node.id for node in nodes if isinstance(node, ast.Name)}
        assert names.isdisjoint({"outranks", "ROLE_RANK", "has_permission", "MANAGEMENT_ROLES"}), path.name
        attributes = [node for node in nodes if isinstance(node, ast.Attribute)]
        used_roles = [node.attr for node in attributes if isinstance(node.value, ast.Name) and node.value.id == "Role"]
        assert used_roles == [], path.name
        assert {node.attr for node in attributes}.isdisjoint({"role", "is_owner"}), path.name


# ---------- 等级规则 ----------


@pytest.mark.parametrize("target_role", [Role.USER, Role.STAFF, Role.ADMIN])
@pytest.mark.parametrize("actor_role", [Role.STAFF, Role.ADMIN, Role.OWNER])
async def test_actor_must_strictly_outrank_target(
    hub_web: HubWebEnv, make_hub_user: MakeHubUser, actor_role: Role, target_role: Role
) -> None:
    session = await open_session(hub_web, make_hub_user, actor_role)
    target = await make_hub_user(role=target_role)
    before = await load(hub_web, target.id)
    is_allowed = outranks(actor_role, target_role)
    for action in ("force-logout", "disable"):
        response = await session.post(f"/admin/users/{target.id}/{action}")
        assert response.status_code == (HTTP_SEE_OTHER if is_allowed else HTTP_FORBIDDEN), action
    after = await load(hub_web, target.id)
    assert before is not None and after is not None
    assert after.status == (UserStatus.DISABLED if is_allowed else UserStatus.ACTIVE)
    assert (after.session_version > before.session_version) == is_allowed


@pytest.mark.usefixtures("lenient_totp")
@pytest.mark.parametrize("is_self", [True, False])
@pytest.mark.parametrize("actor_role", [Role.STAFF, Role.ADMIN, Role.OWNER])
async def test_nobody_operates_on_self_or_owner(
    hub_web: HubWebEnv, make_hub_user: MakeHubUser, actor_role: Role, is_self: bool
) -> None:
    session = await open_session(hub_web, make_hub_user, actor_role)
    assert session.actor is not None
    target = session.actor if is_self else hub_web.owner
    before = await load(hub_web, target.id)
    sensitive = reauth(session.actor)
    forms = {
        "disable": {},
        "force-logout": {},
        "reset-link": {},
        "role": {"role": Role.USER.value, **sensitive},
        "delete": sensitive,
    }
    for action, fields in forms.items():
        assert (await session.post(f"/admin/users/{target.id}/{action}", **fields)).status_code == HTTP_FORBIDDEN
    transfer = await session.post("/admin/owner/transfer", target_user_id=str(target.id), **sensitive)
    assert transfer.status_code == HTTP_FORBIDDEN
    after = await load(hub_web, target.id)
    assert before is not None and after is not None
    state = (before.role, before.status, before.session_version)
    assert (after.role, after.status, after.session_version) == state


@pytest.mark.usefixtures("lenient_totp")
async def test_only_owner_grants_admin_and_nobody_grants_owner(hub_web: HubWebEnv, make_hub_user: MakeHubUser) -> None:
    target = await make_hub_user()
    path = f"/admin/users/{target.id}/role"
    admin = await open_session(hub_web, make_hub_user, Role.ADMIN)
    owner = Session(hub_web.client, hub_web.csrf, hub_web.owner)
    for session, role in ((admin, Role.ADMIN), (admin, Role.OWNER), (owner, Role.OWNER)):
        assert (await session.post(path, role=role.value, **reauth(session.actor))).status_code == HTTP_FORBIDDEN
    assert notice_of(await owner.post(path, role=Role.ADMIN.value, **reauth(owner.actor))) == "role_changed"
    row = await load(hub_web, target.id)
    assert row is not None and row.role == Role.ADMIN


async def test_role_is_read_from_the_database_each_time(hub_web: HubWebEnv, make_hub_user: MakeHubUser) -> None:
    """操作者被降级后，手里还没过期的会话也做不了管理动作。"""
    session = await open_session(hub_web, make_hub_user, Role.ADMIN)
    assert session.actor is not None
    async with hub_web.context.session_factory() as db:
        row = await user_dao.get_user(db, session.actor.id)
        assert row is not None
        row.role = Role.USER
        await db.commit()
    for path in ("/admin/users", "/admin/nodes", "/admin/releases", "/admin/audit"):
        assert (await session.client.get(path)).status_code == HTTP_FORBIDDEN, path


# ---------- 二次验证 ----------


SENSITIVE_PATHS = ("/admin/users/{id}/role", "/admin/users/{id}/delete", "/admin/owner/transfer")


@pytest.mark.usefixtures("lenient_totp")
@pytest.mark.parametrize("path", SENSITIVE_PATHS)
@pytest.mark.parametrize("wrong_field", ["current_password", "totp_code"])
async def test_sensitive_actions_need_password_and_code(
    hub_web: HubWebEnv, make_hub_user: MakeHubUser, path: str, wrong_field: str
) -> None:
    target = await make_hub_user()
    owner = Session(hub_web.client, hub_web.csrf, hub_web.owner)
    fields = {**reauth(hub_web.owner), "role": Role.STAFF.value, "target_user_id": str(target.id)}
    for value in ("", secrets.token_hex(4)):
        response = await owner.post(path.format(id=target.id), **{**fields, wrong_field: value})
        assert notice_of(response) == "reauth_failed"
    row = await load(hub_web, target.id)
    assert row is not None and (row.role, row.status) == (Role.USER, UserStatus.ACTIVE)


async def test_concurrent_reauth_does_not_add_guesses(hub_web: HubWebEnv, make_hub_user: MakeHubUser) -> None:
    """用户管理、服务器吊销两处同时提交，合计也只能猜这么多次。"""
    target = await make_hub_user()
    owner = Session(hub_web.client, hub_web.csrf, hub_web.owner)
    paths = [f"/admin/users/{target.id}/delete", f"/admin/nodes/{secrets.token_hex(16)}/revoke"]
    attempts = [owner.post(paths[0], current_password=secrets.token_hex(4)) for _ in range(LOGIN_MAX_FAILURES * 2)]
    notices = [notice_of(reply) for reply in await asyncio.gather(*attempts)]
    assert (notices.count("reauth_failed"), notices.count("reauth_locked")) == (LOGIN_MAX_FAILURES, LOGIN_MAX_FAILURES)
    assert notice_of(await owner.post(paths[1], **reauth(hub_web.owner))) == "reauth_locked"


async def test_repeated_reauth_failures_lock_the_actor(hub_web: HubWebEnv, make_hub_user: MakeHubUser) -> None:
    target = await make_hub_user()
    owner = Session(hub_web.client, hub_web.csrf, hub_web.owner)
    path = f"/admin/users/{target.id}/delete"
    for _ in range(LOGIN_MAX_FAILURES):
        assert notice_of(await owner.post(path, current_password=secrets.token_hex(4))) == "reauth_failed"
    # 锁定后连正确的口令也不接受
    assert notice_of(await owner.post(path, **reauth(hub_web.owner))) == "reauth_locked"
    assert await load(hub_web, target.id) is not None
