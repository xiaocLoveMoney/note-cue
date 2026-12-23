"""管理后台骨架：配置隔离、权限点、模板与静态文件名单、导航、会话隔离、节点 DAO 的越权条件。"""

import json
import re
import secrets
import subprocess
import sys
from base64 import b64decode, b64encode
from pathlib import Path

import pytest
from itsdangerous import TimestampSigner
from jinja2 import TemplateNotFound
from sqlalchemy.exc import IntegrityError

from note_cue.api.security import CurrentUser, PermissionDeniedError
from note_cue.clock import now_millis
from note_cue.config_base import MissingConfigError
from note_cue.consts.auth_consts import AuditAction, Permission, Role, UserStatus
from note_cue.consts.web_consts import SESSION_COOKIE_NAME
from note_cue.service.user_admin_service import AdminForbiddenError
from note_cue_hub import main
from note_cue_hub.api.app import hub_session_secret
from note_cue_hub.api.hub_security import load_hub_actor, require_hub_permission
from note_cue_hub.api.render import FRONT_TEMPLATE_DIR, HUB_TEMPLATE_DIR, build_templates
from note_cue_hub.app_context import HubContext, build_context
from note_cue_hub.config import DEFAULT_HUB_DATABASE_URL, HubSettings
from note_cue_hub.consts.auth_consts import HubAuditAction, HubPermission, has_hub_permission
from note_cue_hub.consts.node_consts import NODE_PUBLIC_ID_LENGTH, UPDATE_ERROR_LENGTH, UpdateErrorCode
from note_cue_hub.consts.web_consts import HUB_SESSION_COOKIE_NAME, SHARED_STATIC_FILES, SHARED_TEMPLATES
from note_cue_hub.dao import node_dao
from tests.hub.conftest import HubWebEnv, MakeHubUser, MakeNode, hub_login, make_hub_settings
from tests.validation_support import MISSING_PATH, assert_friendly_http_errors

ROOT = Path(__file__).parent.parent.parent
START_TIMEOUT_SECONDS = 60
AUDIT_ACTION_COLUMN_LENGTH = 32
FRONT_WORDS = ("QQ", "事务", "群消息", "公告", "配额", "槽位")
# 页面里的随机串（CSRF 令牌、二步验证密钥等）可能碰巧含有 "QQ"，比对用词前先去掉，否则用例会偶发失败
RANDOM_TOKEN_PATTERN = re.compile(r"[A-Za-z0-9+/=_-]{16,}")
ADMIN_PERMISSIONS = {
    HubPermission.NODE_VIEW_ALL,
    HubPermission.NODE_REVOKE,
    HubPermission.RELEASE_VIEW,
    HubPermission.RELEASE_PAUSE,
}
NAV_BY_ROLE = {
    Role.USER: set(),
    Role.STAFF: {"/admin/users", "/admin/invites"},
    Role.ADMIN: {"/admin/users", "/admin/invites", "/admin/nodes", "/admin/releases", "/admin/audit", "/admin/system"},
    Role.OWNER: {"/admin/users", "/admin/invites", "/admin/nodes", "/admin/releases", "/admin/audit", "/admin/system"},
}


# ---------- 配置 ----------


def test_front_database_url_is_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "sqlite+aiosqlite:///front.db")
    monkeypatch.delenv("HUB_DATABASE_URL", raising=False)
    assert HubSettings(_env_file=None).database_url == DEFAULT_HUB_DATABASE_URL
    monkeypatch.setenv("HUB_DATABASE_URL", "sqlite+aiosqlite:///own.db")
    assert HubSettings(_env_file=None).database_url == "sqlite+aiosqlite:///own.db"


def test_settings_come_from_env_hub_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HUB_DATABASE_URL", "DATABASE_URL", "WEB_PORT"):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / ".env").write_text("WEB_PORT=8101\nDATABASE_URL=sqlite+aiosqlite:///front.db\n", encoding="utf-8")
    (tmp_path / ".env.hub").write_text(
        "WEB_PORT=8102\nDATABASE_URL=sqlite+aiosqlite:///front.db\nHUB_DATABASE_URL=sqlite+aiosqlite:///own.db\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    settings = HubSettings()
    assert (settings.web_port, settings.database_url) == (8102, "sqlite+aiosqlite:///own.db")


async def test_refuses_to_start_without_session_secret(tmp_path: Path) -> None:
    database = tmp_path / "hub.db"
    settings = make_hub_settings(f"sqlite+aiosqlite:///{database}", session_secret="")
    with pytest.raises(MissingConfigError):
        await main.run(settings)
    assert not database.exists()


def test_command_line_exits_with_error_without_session_secret(tmp_path: Path) -> None:
    result = subprocess.run(  # noqa: S603 -- 固定的解释器与模块名
        [sys.executable, "-m", "note_cue_hub.main"],
        capture_output=True,
        text=True,
        timeout=START_TIMEOUT_SECONDS,
        env={"PYTHONPATH": str(ROOT / "src")},
        cwd=tmp_path,
        check=False,
    )
    assert result.returncode == main.EXIT_CONFIG_ERROR
    assert "SESSION_SECRET" in result.stderr
    assert "Traceback" not in result.stderr


# ---------- 权限 ----------


def test_hub_permissions_by_role() -> None:
    granted = {role: {item for item in HubPermission if has_hub_permission(role, item)} for role in Role}
    assert granted == {
        Role.USER: set(),
        Role.STAFF: set(),
        Role.ADMIN: ADMIN_PERMISSIONS,
        Role.OWNER: ADMIN_PERMISSIONS | {HubPermission.RELEASE_MANAGE},
    }


def test_front_enums_do_not_know_hub_values() -> None:
    assert {item.value for item in HubPermission}.isdisjoint({item.value for item in Permission})
    assert {item.value for item in HubAuditAction}.isdisjoint({item.value for item in AuditAction})
    assert all(len(item.value) <= AUDIT_ACTION_COLUMN_LENGTH for item in HubAuditAction)
    assert all(len(item.value) <= UPDATE_ERROR_LENGTH for item in UpdateErrorCode)


@pytest.mark.parametrize("role", list(Role))
async def test_web_layer_permission_check(role: Role) -> None:
    user = CurrentUser(1, "someone", "", role, is_totp_enabled=True, must_change_password=False)
    dependency = require_hub_permission(HubPermission.NODE_REVOKE)
    if role in (Role.ADMIN, Role.OWNER):
        assert await dependency(user) is user
        return
    with pytest.raises(PermissionDeniedError):
        await dependency(user)


async def test_service_layer_reloads_actor(hub_context: HubContext, make_hub_user: MakeHubUser) -> None:
    sessions = hub_context.session_factory
    admin = await make_hub_user(role=Role.ADMIN)
    assert (await load_hub_actor(sessions, admin.id, HubPermission.NODE_REVOKE)).id == admin.id
    with pytest.raises(AdminForbiddenError):
        await load_hub_actor(sessions, admin.id, HubPermission.RELEASE_MANAGE)
    disabled = await make_hub_user(role=Role.ADMIN, status=UserStatus.DISABLED)
    staff = await make_hub_user(role=Role.STAFF)
    for actor_id in (disabled.id, staff.id, staff.id + 1000):
        with pytest.raises(AdminForbiddenError):
            await load_hub_actor(sessions, actor_id, HubPermission.NODE_VIEW_ALL)


# ---------- 页面 ----------


async def test_health_check_reveals_nothing(hub_web: HubWebEnv) -> None:
    response = await hub_web.open_client().get("/healthz")
    assert (response.status_code, response.json()) == (200, {"status": "ok"})


@pytest.mark.parametrize("path", ["/", "/nodes", "/account"])
async def test_pages_require_login(hub_web: HubWebEnv, path: str) -> None:
    response = await hub_web.open_client().get(path)
    assert (response.status_code, response.headers["location"]) == (303, "/login")


@pytest.mark.parametrize("role", list(Role))
async def test_navigation_follows_permissions(hub_web: HubWebEnv, make_hub_user: MakeHubUser, role: Role) -> None:
    client = hub_web.open_client()
    await hub_login(client, await make_hub_user(role=role, username="nav_user"))
    page = (await client.get("/nodes")).text
    shown = {path for path in NAV_BY_ROLE[Role.OWNER] if f'href="{path}"' in page}
    assert shown == NAV_BY_ROLE[role]


async def test_pages_have_no_front_wording(hub_web: HubWebEnv) -> None:
    visitor = hub_web.open_client()
    pages = [await visitor.get(path) for path in ("/login", "/register", "/forgot-password")]
    account_paths = ("/nodes", "/account", "/account/password", "/account/totp", "/account?tab=data")
    pages += [await hub_web.client.get(path) for path in account_paths]
    for page in pages:
        assert page.status_code == 200, page.url
        visible_text = RANDOM_TOKEN_PATTERN.sub("", page.text)
        assert [word for word in FRONT_WORDS if word in visible_text] == [], page.url


async def test_missing_pages_are_friendly(hub_web: HubWebEnv) -> None:
    for client in (hub_web.open_client(), hub_web.client):
        await assert_friendly_http_errors(client, "/logout")
        for path in (MISSING_PATH, "/logout"):
            visible_text = RANDOM_TOKEN_PATTERN.sub("", (await client.get(path)).text)
            assert [word for word in FRONT_WORDS if word in visible_text] == [], path


async def test_security_headers_and_cookie_name(hub_web: HubWebEnv) -> None:
    response = await hub_web.open_client().get("/login")
    assert response.headers["x-frame-options"] == "DENY"
    assert "default-src 'self'" in response.headers["content-security-policy"]
    assert response.headers["cache-control"] == "no-store"
    assert HUB_SESSION_COOKIE_NAME in response.cookies
    assert SESSION_COOKIE_NAME not in response.cookies


async def test_front_session_cookie_is_not_accepted(hub_web: HubWebEnv) -> None:
    client = hub_web.open_client()
    client.cookies.set(SESSION_COOKIE_NAME, hub_web.client.cookies[HUB_SESSION_COOKIE_NAME])
    assert (await client.get("/nodes")).headers["location"] == "/login"


async def test_shared_session_secret_does_not_share_sessions(hub_web: HubWebEnv) -> None:
    """两个应用误用同一个 ``SESSION_SECRET``：前台签出的登录态、等验证码的中间态改个名字也不能用。"""
    client = hub_web.open_client()
    secret = hub_web.context.settings.session_secret.get_secret_value()
    signed = hub_web.client.cookies[HUB_SESSION_COOKIE_NAME]
    session = json.loads(b64decode(TimestampSigner(hub_session_secret(secret)).unsign(signed)))
    pending = {"pending_totp_user_id": session["user_id"], "pending_totp_at": now_millis()}
    pending |= {"pending_totp_account_key": session["account_key"], "csrf_token": session["csrf_token"]}
    for path, data in (("/nodes", session), ("/login/totp", pending)):
        payload = b64encode(json.dumps(data).encode())
        for key, is_accepted in ((secret, False), (hub_session_secret(secret), True)):
            client.cookies.clear()
            client.cookies.set(HUB_SESSION_COOKIE_NAME, TimestampSigner(key).sign(payload).decode())
            response = await client.get(path)
            assert (response.status_code == 200) is is_accepted, (path, is_accepted)
            assert is_accepted or response.headers["location"] == "/login"


async def test_post_without_csrf_token_is_rejected(hub_web: HubWebEnv) -> None:
    response = await hub_web.client.post("/logout", data={"csrf_token": secrets.token_urlsafe()})
    assert response.status_code == 403
    assert "页面已过期" in response.text
    assert (await hub_web.client.get("/nodes")).status_code == 200


# ---------- 共用模板与静态文件 ----------


def test_only_listed_front_templates_are_available(hub_database_url: str) -> None:
    environment = build_templates(build_context(make_hub_settings(hub_database_url))).env
    for name in SHARED_TEMPLATES:
        environment.get_template(name)
    own = {path.relative_to(HUB_TEMPLATE_DIR).as_posix() for path in HUB_TEMPLATE_DIR.rglob("*.html")}
    front = {path.relative_to(FRONT_TEMPLATE_DIR).as_posix() for path in FRONT_TEMPLATE_DIR.rglob("*.html")}
    assert front >= SHARED_TEMPLATES
    for name in front - SHARED_TEMPLATES - own:
        with pytest.raises(TemplateNotFound):
            environment.get_template(name)
    for name in own:
        source = environment.get_template(name).filename
        assert source is not None
        assert Path(source).is_relative_to(HUB_TEMPLATE_DIR), name


async def test_only_listed_front_static_files_are_served(hub_web: HubWebEnv) -> None:
    for name in SHARED_STATIC_FILES:
        assert (await hub_web.client.get(f"/static/{name}")).status_code == 200, name
    assert "css/icons-motion.css" in SHARED_STATIC_FILES
    unlisted = ("css/qq-wizard.css", "js/bulk.js", "js/motion.js", "vendor/gsap/gsap.min.js", "vendor/gsap/Flip.min.js")
    for name in (*unlisted, "css/%2e%2e/js/bulk.js", "missing.css", "../deps.py"):
        assert (await hub_web.client.get(f"/static/{name}")).status_code == 404, name


async def test_hub_pages_use_the_shared_logo(hub_web: HubWebEnv) -> None:
    page = (await hub_web.client.get("/account")).text
    assert '<link rel="icon" type="image/svg+xml" href="/static/img/logo.svg">' in page
    assert "· notice·cue 管理后台</title>" in page
    assert (await hub_web.client.get("/static/img/logo.svg")).headers["content-type"].startswith("image/svg+xml")


async def test_hub_static_files_come_first(hub_web: HubWebEnv, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "css").mkdir()
    (tmp_path / "css" / "admin.css").write_text(".hub {}", encoding="utf-8")
    static = next(route.app for route in hub_web.client._transport.app.routes if route.name == "static")
    monkeypatch.setattr(static, "all_directories", [tmp_path, *static.all_directories[1:]])
    assert (await hub_web.client.get("/static/css/admin.css")).text == ".hub {}"


# ---------- 节点 DAO ----------


async def test_nodes_are_scoped_to_their_owner(
    hub_context: HubContext, make_hub_user: MakeHubUser, make_node: MakeNode
) -> None:
    alice, bob = await make_hub_user(), await make_hub_user()
    first, second = await make_node(alice), await make_node(alice)
    foreign = await make_node(bob)
    assert len(first.public_id) == NODE_PUBLIC_ID_LENGTH
    async with hub_context.session_factory() as session:
        found = await node_dao.get_for_user(session, alice.id, first.public_id)
        assert found is not None
        assert found.id == first.id
        assert await node_dao.get_for_user(session, alice.id, foreign.public_id) is None
        assert await node_dao.get_for_user(session, alice.id, secrets.token_hex()) is None
        assert [node.id for node in await node_dao.list_for_user(session, alice.id)] == [first.id, second.id]


async def test_node_pages(hub_context: HubContext, make_hub_user: MakeHubUser, make_node: MakeNode) -> None:
    user = await make_hub_user()
    async with hub_context.session_factory() as session:
        empty = await node_dao.list_page(session, page=1, size=2)
    assert (empty.rows, empty.total, empty.page_count) == ([], 0, 1)
    ids = [(await make_node(user)).id for _ in range(3)]
    async with hub_context.session_factory() as session:
        assert await node_dao.count_all(session) == len(ids)
        first = await node_dao.list_page(session, page=1, size=2)
        last = await node_dao.list_page(session, page=2, size=2)
    assert [node.id for node in first.rows + last.rows] == ids[::-1]
    assert (last.page, last.size, last.total, last.page_count) == (2, 2, 3, 2)


async def test_token_digest_is_unique(make_hub_user: MakeHubUser, make_node: MakeNode) -> None:
    user = await make_hub_user()
    node = await make_node(user)
    with pytest.raises(IntegrityError):
        await make_node(user, token_hash=node.token_hash)
