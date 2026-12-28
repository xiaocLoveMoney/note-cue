"""管理后台各管理页的行为：审批与邮件、禁用连带吊销、重置链接、转让、邀请码、审计、系统设置、服务器页，以及页面用词。"""

import re
import secrets
from email.message import EmailMessage

import httpx
import pyotp
import pytest
from sqlalchemy import func, select

from note_cue.api.security import LoginRateLimiter, WindowRateLimiter
from note_cue.consts.auth_consts import (
    ADMIN_PAGE_SIZE,
    MAX_USABLE_INVITES_PER_CREATOR,
    SMTP_TEST_ACCOUNT_MAX_PER_HOUR,
    AuditAction,
    Role,
    UserStatus,
)
from note_cue.consts.setting_consts import SecretSource
from note_cue.dao import user_dao
from note_cue.manager import mailer
from note_cue.model.account_orm import AppUser, AuditLog, InviteCode
from note_cue.service import user_admin_service
from note_cue_hub.api import (
    admin_audit_routes,
    admin_invite_routes,
    admin_node_routes,
    admin_reauth,
    admin_release_routes,
    admin_system_routes,
    admin_user_routes,
)
from note_cue_hub.api.render import HUB_TEMPLATE_DIR
from note_cue_hub.consts.auth_consts import HubAuditAction
from note_cue_hub.model.orm import Node
from tests.fakes import TestUser
from tests.hub.conftest import HUB_PUBLIC_BASE_URL, HubWebEnv, MakeHubUser, MakeNode, hub_login

HTTP_OK = 200
HTTP_SEE_OTHER = 303
HTTP_BAD_REQUEST = 400
HTTP_FORBIDDEN = 403
HTTP_NOT_FOUND = 404
HTTP_UNPROCESSABLE = 422
HTTP_TOO_MANY_REQUESTS = 429
MISSING_ID = 999_999
HUGE_ID = 2**40
XSS_TEXT = "<script>alert(1)</script>"
FRONT_WORDS = ("QQ", "事务", "群消息", "公告", "配额", "槽位", "看板")
# 页面里的随机串（CSRF 令牌、邀请码等）可能碰巧含有 "QQ"，比对用词前先去掉，否则用例会偶发失败
RANDOM_TOKEN_PATTERN = re.compile(r"[A-Za-z0-9+/=_-]{16,}")
FRONT_PATHS = ("/admin/slots", "/admin/announcements", "/admin/system/quota", "/qq", "/items", "/groups", "/settings")
CODE_PATTERN = re.compile(r'data-testid="invite-code">([A-Za-z0-9_-]+)<')
LINK_PATTERN = re.compile(r'data-testid="reset-link">([^<]+)<')
SMTP_FORM = {
    "smtp_host": "smtp.example.test",
    "smtp_port": "465",
    "smtp_security": "ssl",
    "smtp_user": "a@example.test",
}


@pytest.fixture(autouse=True)
def fresh_limiters(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(admin_reauth, "reauth_limiter", LoginRateLimiter())
    for name in ("smtp_test_account_limiter", "smtp_test_ip_limiter"):
        monkeypatch.setattr(admin_system_routes, name, WindowRateLimiter(SMTP_TEST_ACCOUNT_MAX_PER_HOUR))


async def post(env: HubWebEnv, path: str, **fields: str) -> httpx.Response:
    """以 owner 提交表单。"""
    return await env.client.post(path, data={"csrf_token": env.csrf, **fields})


def reauth(user: TestUser) -> dict[str, str]:
    return {"current_password": user.password, "totp_code": pyotp.TOTP(user.totp_seed).now()}


async def load(env: HubWebEnv, user_id: int) -> AppUser | None:
    async with env.context.session_factory() as session:
        return await user_dao.get_user(session, user_id)


async def audit_logs(env: HubWebEnv, action: AuditAction) -> list[AuditLog]:
    async with env.context.session_factory() as session:
        return list(await session.scalars(select(AuditLog).where(AuditLog.action == action.value)))


async def count_nodes(env: HubWebEnv, user_id: int) -> int:
    async with env.context.session_factory() as session:
        return int(await session.scalar(select(func.count()).select_from(Node).where(Node.user_id == user_id)) or 0)


# ---------- 用户 ----------


async def test_user_list_filters_and_masks_email(hub_web: HubWebEnv, make_hub_user: MakeHubUser) -> None:
    await make_hub_user(username="alice_one", email="alice@example.com", nickname=XSS_TEXT)
    await make_hub_user(username="bob_two", status=UserStatus.PENDING)
    page = (await hub_web.client.get("/admin/users")).text
    assert "a***@example.com" in page and "alice@example.com" not in page
    assert XSS_TEXT not in page and "&lt;script&gt;" in page
    pending_view = r'<a class="hub-view" href="/admin/users\?status=pending"[^>]*>待审核 <span[^>]*>(\d+)</span></a>'
    assert re.findall(pending_view, page) == ["1"]
    pending = (await hub_web.client.get("/admin/users", params={"status": "pending", "role": ""})).text
    assert "bob_two" in pending and "alice_one" not in pending
    found = (await hub_web.client.get("/admin/users", params={"q": " ALICE "})).text
    assert "alice_one" in found and "bob_two" not in found


async def test_user_list_pages(hub_web: HubWebEnv, make_hub_user: MakeHubUser) -> None:
    for _ in range(ADMIN_PAGE_SIZE):
        await make_hub_user()
    first = (await hub_web.client.get("/admin/users")).text
    second = (await hub_web.client.get("/admin/users", params={"page": 2})).text
    row = re.compile(r'<a class="link mono" href="/admin/users/\d+"')
    assert (len(row.findall(first)), len(row.findall(second))) == (ADMIN_PAGE_SIZE, 1)
    assert f"1–{ADMIN_PAGE_SIZE} / 共 {ADMIN_PAGE_SIZE + 1}<" in first


@pytest.mark.parametrize(
    "path",
    [
        "/admin/users?status=nope",
        "/admin/users?role=nope",
        "/admin/users?page=0",
        "/admin/users?page=999999999",
        "/admin/users?notice=nope",
        "/admin/users/0",
        f"/admin/users/{HUGE_ID}",
        "/admin/invites?page=0",
        "/admin/audit?action=nope",
        "/admin/audit?action=slot.assign",
        "/admin/audit?page=0",
        "/admin/nodes?page=0",
        "/admin/system?notice=nope",
    ],
)
async def test_invalid_parameters_are_rejected(hub_web: HubWebEnv, path: str) -> None:
    assert (await hub_web.client.get(path)).status_code == HTTP_UNPROCESSABLE


async def test_missing_targets_are_404(hub_web: HubWebEnv) -> None:
    assert (await hub_web.client.get(f"/admin/users/{MISSING_ID}")).status_code == HTTP_NOT_FOUND
    for action in ("approve", "reject", "disable", "enable", "force-logout", "reset-link"):
        response = await post(hub_web, f"/admin/users/{MISSING_ID}/{action}")
        assert response.status_code == HTTP_NOT_FOUND, action
    response = await post(hub_web, f"/admin/users/{MISSING_ID}/delete", **reauth(hub_web.owner))
    assert response.status_code == HTTP_NOT_FOUND


@pytest.mark.parametrize(
    ("action", "status", "notice"),
    [("approve", UserStatus.ACTIVE, "approved"), ("reject", UserStatus.REJECTED, "rejected")],
)
async def test_review_changes_status_and_sends_mail(
    hub_web: HubWebEnv,
    make_hub_user: MakeHubUser,
    hub_mails: list[EmailMessage],
    action: str,
    status: UserStatus,
    notice: str,
) -> None:
    target = await make_hub_user(status=UserStatus.PENDING)
    response = await post(hub_web, f"/admin/users/{target.id}/{action}")
    assert response.headers["location"] == f"/admin/users/{target.id}?notice={notice}"
    row = await load(hub_web, target.id)
    assert row is not None and row.status == status
    assert [mail["To"] for mail in hub_mails] == [target.email]
    again = await post(hub_web, f"/admin/users/{target.id}/{action}")
    assert again.headers["location"].endswith("notice=state_conflict")
    assert len(hub_mails) == 1


@pytest.mark.parametrize(
    ("return_to", "location"),
    [("pending", "/admin/users?status=pending&notice=approved"), ("all", "/admin/users?notice=approved")],
)
async def test_approve_from_list_returns_to_list(
    hub_web: HubWebEnv, make_hub_user: MakeHubUser, hub_mails: list[EmailMessage], return_to: str, location: str
) -> None:
    target = await make_hub_user(status=UserStatus.PENDING)
    listing = await hub_web.client.get("/admin/users", params={"status": "pending"})
    assert f'action="/admin/users/{target.id}/approve"' in listing.text
    response = await post(hub_web, f"/admin/users/{target.id}/approve", return_to=return_to)
    assert response.headers["location"] == location
    assert len(hub_mails) == 1


async def test_approve_refuses_other_return_places(hub_web: HubWebEnv, make_hub_user: MakeHubUser) -> None:
    target = await make_hub_user(status=UserStatus.PENDING)
    response = await post(hub_web, f"/admin/users/{target.id}/approve", return_to="https://evil.example.test")
    assert response.status_code == HTTP_UNPROCESSABLE
    row = await load(hub_web, target.id)
    assert row is not None and row.status == UserStatus.PENDING


async def test_paging_drops_old_notice(hub_web: HubWebEnv, make_hub_user: MakeHubUser) -> None:
    for _ in range(ADMIN_PAGE_SIZE):
        await make_hub_user()
    page = (await hub_web.client.get("/admin/users", params={"status": "active", "notice": "deleted"})).text
    links = re.findall(r'href="([^"]*page=2[^"]*)"', page)
    assert links and all("notice" not in link and "status=active" in link for link in links)


async def test_disable_revokes_nodes_and_enable_does_not_restore(
    hub_web: HubWebEnv, make_hub_user: MakeHubUser, make_node: MakeNode
) -> None:
    target = await make_hub_user()
    node = await make_node(target)
    page = await hub_web.client.get(f"/admin/nodes/{node.public_id}")
    assert "已断开" not in page.text
    assert (await post(hub_web, f"/admin/users/{target.id}/disable")).headers["location"].endswith("notice=disabled")
    assert (await post(hub_web, f"/admin/users/{target.id}/enable")).headers["location"].endswith("notice=enabled")
    async with hub_web.context.session_factory() as session:
        row = await session.get(Node, node.id)
    assert row is not None and row.token_hash is None and row.revoked_at is not None
    assert "已断开" in (await hub_web.client.get(f"/admin/nodes/{node.public_id}")).text


async def test_delete_user_removes_nodes_and_keeps_audit(
    hub_web: HubWebEnv, make_hub_user: MakeHubUser, make_node: MakeNode
) -> None:
    target = await make_hub_user()
    await make_node(target)
    response = await post(hub_web, f"/admin/users/{target.id}/delete", **reauth(hub_web.owner))
    assert response.headers["location"] == "/admin/users?notice=deleted"
    assert await load(hub_web, target.id) is None
    assert await count_nodes(hub_web, target.id) == 0
    logs = await audit_logs(hub_web, AuditAction.USER_DELETE)
    assert [log.target_name for log in logs] == [target.username]


async def test_reset_link_goes_to_mail_when_smtp_is_ready(
    hub_web: HubWebEnv, make_hub_user: MakeHubUser, hub_mails: list[EmailMessage]
) -> None:
    target = await make_hub_user()
    response = await post(hub_web, f"/admin/users/{target.id}/reset-link")
    assert response.headers["location"].endswith("notice=reset_link_mailed")
    assert [mail["To"] for mail in hub_mails] == [target.email]


async def test_only_owner_sees_reset_link_without_smtp(hub_web: HubWebEnv, make_hub_user: MakeHubUser) -> None:
    cleared = {**SMTP_FORM, "smtp_host": "", "clear_smtp_password": "on"}
    await post(hub_web, "/admin/system/smtp", **cleared)
    target = await make_hub_user()
    path = f"/admin/users/{target.id}"
    response = await hub_web.client.post(
        f"{path}/reset-link", data={"csrf_token": hub_web.csrf}, headers={"Host": "evil.example"}
    )
    found = LINK_PATTERN.search(response.text)
    assert response.status_code == HTTP_OK and found is not None
    link = found.group(1)
    assert link.startswith(f"{HUB_PUBLIC_BASE_URL}/reset-password?token=")
    assert link not in (await hub_web.client.get(path)).text
    assert (await hub_web.open_client().get(link.removeprefix(HUB_PUBLIC_BASE_URL))).status_code == HTTP_OK
    [log] = await audit_logs(hub_web, AuditAction.USER_RESET_LINK)
    assert link.partition("token=")[2] not in str(log.detail)
    admin = hub_web.open_client()
    csrf = await hub_login(admin, await make_hub_user(role=Role.ADMIN))
    assert "生成重置链接" not in (await admin.get(path)).text
    refused = await admin.post(f"{path}/reset-link", data={"csrf_token": csrf})
    assert refused.headers["location"].endswith("notice=reset_mail_unavailable")


async def test_transfer_owner_keeps_the_current_browser_logged_in(
    hub_web: HubWebEnv, make_hub_user: MakeHubUser
) -> None:
    target = await make_hub_user(role=Role.ADMIN)
    other = hub_web.open_client()
    await hub_login(other, hub_web.owner)
    response = await post(hub_web, "/admin/owner/transfer", target_user_id=str(target.id), **reauth(hub_web.owner))
    page = await hub_web.client.get(response.headers["location"])
    assert page.status_code == HTTP_OK and "你现在是管理员" in page.text
    assert (await other.get("/nodes")).headers["location"] == "/login"
    old, new = await load(hub_web, hub_web.owner.id), await load(hub_web, target.id)
    assert old is not None and new is not None
    assert (old.role, new.role) == (Role.ADMIN, Role.OWNER)


async def test_detail_shows_only_possible_actions(hub_web: HubWebEnv, make_hub_user: MakeHubUser) -> None:
    staff = hub_web.open_client()
    await hub_login(staff, await make_hub_user(role=Role.STAFF))
    user = await make_hub_user()
    page = (await staff.get(f"/admin/users/{user.id}")).text
    assert "禁用</button>" in page
    assert all(text not in page for text in ("修改角色</button>", "删除账号</button>", "转让所有者", "最近的相关记录"))
    own = (await hub_web.client.get(f"/admin/users/{hub_web.owner.id}")).text
    assert 'method="post" action="/admin' not in own


# ---------- 邀请码 ----------


async def test_invite_code_is_shown_once_and_works(hub_web: HubWebEnv) -> None:
    response = await post(hub_web, "/admin/invites", max_uses="2", valid_days="3", note=XSS_TEXT)
    found = CODE_PATTERN.search(response.text)
    assert response.status_code == HTTP_OK and found is not None
    assert XSS_TEXT not in response.text
    code = found.group(1)
    link = f"{HUB_PUBLIC_BASE_URL}/register#invite={code}"
    assert f'data-testid="register-link">{link}<' in response.text and 'data-copy="register-link"' in response.text
    assert "PUBLIC_BASE_URL" not in response.text
    assert code not in (await hub_web.client.get("/admin/invites")).text
    async with hub_web.context.session_factory() as session:
        invite = await session.scalar(select(InviteCode))
    assert invite is not None and invite.max_uses == 2 and code not in invite.code_hash
    revoked = await post(hub_web, f"/admin/invites/{invite.id}/revoke")
    assert revoked.headers["location"] == "/admin/invites?notice=invite_revoked"
    assert (await post(hub_web, f"/admin/invites/{invite.id}/revoke")).status_code == HTTP_NOT_FOUND


async def test_register_link_is_relative_without_base_url(hub_web: HubWebEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hub_web.context.settings, "public_base_url", "")
    response = await post(hub_web, "/admin/invites")
    found = CODE_PATTERN.search(response.text)
    assert found is not None and f'data-testid="register-link">/register#invite={found.group(1)}<' in response.text
    assert "PUBLIC_BASE_URL" in response.text


async def test_register_page_loads_the_script_that_fills_the_invite(hub_web: HubWebEnv) -> None:
    visitor = hub_web.open_client()
    page = (await visitor.get("/register")).text
    assert 'id="invite_code"' in page
    # 先由 hub.js 找回出错前填的内容，再由 auth.js 决定要不要填链接里的邀请码
    assert -1 < page.find('src="/static/js/hub.js"') < page.find('src="/static/js/auth.js"')
    assert "INVITE_FRAGMENT_KEY" in (await visitor.get("/static/js/auth.js")).text


@pytest.mark.parametrize("fields", [{"max_uses": "0"}, {"valid_days": "31"}, {"max_uses": "x"}, {"note": "n" * 129}])
async def test_invite_limits(hub_web: HubWebEnv, fields: dict[str, str]) -> None:
    assert (await post(hub_web, "/admin/invites", **fields)).status_code == HTTP_UNPROCESSABLE


async def test_too_many_usable_invites(hub_web: HubWebEnv) -> None:
    for _ in range(MAX_USABLE_INVITES_PER_CREATOR):
        assert (await post(hub_web, "/admin/invites")).status_code == HTTP_OK
    response = await post(hub_web, "/admin/invites")
    assert response.status_code == HTTP_TOO_MANY_REQUESTS and "可用的邀请码太多" in response.text


async def test_staff_only_manages_own_invites(hub_web: HubWebEnv, make_hub_user: MakeHubUser) -> None:
    await post(hub_web, "/admin/invites", note="by-owner")
    async with hub_web.context.session_factory() as session:
        invite_id = await session.scalar(select(InviteCode.id))
    staff = hub_web.open_client()
    csrf = await hub_login(staff, await make_hub_user(role=Role.STAFF))
    assert "by-owner" not in (await staff.get("/admin/invites")).text
    response = await staff.post(f"/admin/invites/{invite_id}/revoke", data={"csrf_token": csrf})
    assert response.status_code == HTTP_NOT_FOUND


# ---------- 审计 ----------


async def test_audit_filters(hub_web: HubWebEnv, make_hub_user: MakeHubUser) -> None:
    first, second = await make_hub_user(username="first_target"), await make_hub_user(username="second_target")
    await post(hub_web, f"/admin/users/{first.id}/disable")
    await post(hub_web, f"/admin/users/{second.id}/force-logout")
    everything = (await hub_web.client.get("/admin/audit")).text
    assert "first_target" in everything and "second_target" in everything
    by_action = (await hub_web.client.get("/admin/audit", params={"action": "user.disable", "actor": ""})).text
    assert "first_target" in by_action and "second_target" not in by_action
    by_target = (await hub_web.client.get("/admin/audit", params={"target": "SECOND_target"})).text
    assert f'href="/admin/users/{second.id}"' in by_target and f'href="/admin/users/{first.id}"' not in by_target
    assert "没有符合条件的记录" in (await hub_web.client.get("/admin/audit", params={"actor": "nobody"})).text


def _admin_module(env: HubWebEnv):
    templates = env.client._transport.app.state.templates  # noqa: SLF001 -- 取被测应用
    return templates.env.get_template("admin/_admin.html").module


def test_every_label_exists(hub_web: HubWebEnv) -> None:
    """枚举加了值而模板没补文案时，页面会显示英文原值或空白。"""
    module = _admin_module(hub_web)
    assert set(module.ACTION_LABELS) == {action.value for action in admin_audit_routes.FILTER_ACTIONS}
    notices = {
        item.value
        for enum in (
            admin_user_routes.UserNotice,
            admin_invite_routes.InviteNotice,
            admin_system_routes.SystemNotice,
            admin_node_routes.NodeNotice,
            admin_release_routes.ReleaseNotice,
        )
        for item in enum
    }
    assert set(module.NOTICES) == notices
    assert set(module.SECRET_SOURCES) == {item.value for item in SecretSource}
    assert set(module.SMTP_SECURITIES) == {item.value for item in admin_system_routes.SmtpSecurity}


def test_audit_filter_covers_every_shared_action() -> None:
    """共享动作加了新值时，要决定管理后台显示不显示。"""
    front_only = {item for item in AuditAction if item.value.startswith(("slot.", "announcement."))}
    front_only |= {
        AuditAction.USER_QUOTA_UPDATE,
        AuditAction.OWNER_SETUP,
        AuditAction.SYSTEM_UPDATE_APPROVE,
        AuditAction.SYSTEM_UPDATE_POLICY,
    }
    assert set(admin_audit_routes.FILTER_ACTIONS) == (set(AuditAction) - front_only) | set(HubAuditAction)


# ---------- 系统设置 ----------


async def test_registration_switch(hub_web: HubWebEnv) -> None:
    visitor = hub_web.open_client()
    assert (await post(hub_web, "/admin/system")).headers["location"] == "/admin/system?notice=saved"
    assert "暂未开放注册" in (await visitor.get("/register")).text
    await post(hub_web, "/admin/system", registration_open="on")
    assert "暂未开放注册" not in (await visitor.get("/register")).text


async def test_smtp_secret_is_stored_encrypted_and_never_shown(hub_web: HubWebEnv) -> None:
    code = secrets.token_urlsafe()
    response = await post(hub_web, "/admin/system/smtp", smtp_password=code, **SMTP_FORM)
    assert response.headers["location"].endswith("notice=saved")
    page = (await hub_web.client.get("/admin/system")).text
    assert code not in page and "已在本页设置" in page
    config = await hub_web.context.system_settings.get_smtp_config()
    assert config is not None and config.password == code
    [log] = await audit_logs(hub_web, AuditAction.SYSTEM_SETTINGS_UPDATE)
    assert code not in str(log.detail)
    moved = await post(hub_web, "/admin/system/smtp", **{**SMTP_FORM, "smtp_host": "other.example.test"})
    assert moved.status_code == HTTP_BAD_REQUEST and "请重新填写授权码" in moved.text
    kept = await hub_web.context.system_settings.get_smtp_config()
    assert kept is not None and kept.host == SMTP_FORM["smtp_host"]


@pytest.mark.parametrize(
    "changes",
    [
        {"smtp_host": "bad host"},
        {"smtp_host": "http://smtp.example.test"},
        {"smtp_port": "0"},
        {"smtp_port": "65536"},
        {"smtp_port": "abc"},
        {"smtp_security": "none"},
        {"smtp_user": "a b"},
        {"smtp_password": "a\nb"},
        {"mail_from_name": "x\r\nBcc: y@example.test"},
    ],
)
async def test_invalid_smtp_form_is_not_saved(hub_web: HubWebEnv, changes: dict[str, str]) -> None:
    before = await hub_web.context.system_settings.overview()
    auth_code = secrets.token_hex(8)
    response = await post(hub_web, "/admin/system/smtp", **{**SMTP_FORM, "smtp_password": auth_code, **changes})
    assert response.status_code == HTTP_BAD_REQUEST
    field = next(iter(changes))
    assert f'id="{field}-error"' in response.text
    # 填过的其他内容还在，授权码不回填
    assert SMTP_FORM["smtp_user"] in response.text or field == "smtp_user"
    assert auth_code not in response.text
    assert await hub_web.context.system_settings.overview() == before


async def test_admin_does_not_see_smtp(hub_web: HubWebEnv, make_hub_user: MakeHubUser) -> None:
    admin = hub_web.open_client()
    await hub_login(admin, await make_hub_user(role=Role.ADMIN))
    page = (await admin.get("/admin/system")).text
    assert "开放注册" in page
    assert "smtp" not in page.lower() and "发件服务器" not in page


async def test_smtp_test_mail_and_its_limit(hub_web: HubWebEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    path = "/admin/system/smtp/test"
    mails: list[EmailMessage] = []

    async def capture(_config: mailer.SmtpConfig, message: EmailMessage) -> None:
        mails.append(message)

    # user_admin_service 按名字导入 send_email，hub_mails 截不到，在它那里替换
    monkeypatch.setattr(user_admin_service, "send_email", capture)
    assert (await post(hub_web, path)).headers["location"].endswith("notice=smtp_test_sent")
    assert [mail["To"] for mail in mails] == [hub_web.owner.email]

    async def fail(_config: mailer.SmtpConfig, _message: EmailMessage) -> None:
        raise mailer.MailError("refused")

    monkeypatch.setattr(user_admin_service, "send_email", fail)
    for _ in range(SMTP_TEST_ACCOUNT_MAX_PER_HOUR - 1):
        assert (await post(hub_web, path)).headers["location"].endswith("notice=smtp_test_failed")
    assert (await post(hub_web, path)).headers["location"].endswith("notice=rate_limited")


# ---------- 服务器 ----------


async def test_nodes_list_and_detail_show_registration(
    hub_web: HubWebEnv, make_hub_user: MakeHubUser, make_node: MakeNode
) -> None:
    assert "还没有服务器接入" in (await hub_web.client.get("/admin/nodes")).text
    user = await make_hub_user(username="node_owner")
    node = await make_node(user, name=XSS_TEXT, arch="arm64")
    waiting = await make_node(user, name="waiting", token_hash=None, registered_at=None)
    listing = (await hub_web.client.get("/admin/nodes")).text
    # 登记了还没上报的、没登记的，都是还没装好；登记没有看详情页的登记时间
    rows = re.search(r"<tbody>.*?</tbody>", listing, re.S)
    assert rows and "node_owner" in rows[0] and rows[0].count("还没装好") == 2
    detail = (await hub_web.client.get(f"/admin/nodes/{node.public_id}")).text
    assert "node_owner" in detail and "arm64" in detail and node.public_id in detail
    for page in (listing, detail):
        assert XSS_TEXT not in page
        assert node.token_hash is not None and node.token_hash not in page
    unregistered = (await hub_web.client.get(f"/admin/nodes/{waiting.public_id}")).text
    never_registered = re.compile(r"<dt>登记时间</dt><dd>\s*—\s*</dd>")
    assert never_registered.search(unregistered) and not never_registered.search(detail)


async def test_nodes_are_paged(hub_web: HubWebEnv, make_hub_user: MakeHubUser, make_node: MakeNode) -> None:
    user = await make_hub_user()
    for _ in range(ADMIN_PAGE_SIZE + 1):
        await make_node(user)
    assert f"1–{ADMIN_PAGE_SIZE} / 共 {ADMIN_PAGE_SIZE + 1}<" in (await hub_web.client.get("/admin/nodes")).text
    second = (await hub_web.client.get("/admin/nodes", params={"page": 2})).text
    assert len(re.findall(r'href="/admin/nodes/[0-9a-f]{32}"', second)) == 1


async def test_node_detail_unknown_id_is_404(hub_web: HubWebEnv) -> None:
    for public_id in (secrets.token_hex(16), "x", "%27%20OR%201=1"):
        assert (await hub_web.client.get(f"/admin/nodes/{public_id}")).status_code == HTTP_NOT_FOUND


async def test_plain_user_cannot_open_any_node_in_admin(
    hub_web: HubWebEnv, make_hub_user: MakeHubUser, make_node: MakeNode
) -> None:
    """普通用户连自己的服务器也不能从管理端打开；存在与不存在的结果相同。"""
    user = await make_hub_user()
    client = hub_web.open_client()
    await hub_login(client, user)
    own, others = await make_node(user), await make_node(hub_web.owner)
    for public_id in (own.public_id, others.public_id, secrets.token_hex(16)):
        assert (await client.get(f"/admin/nodes/{public_id}")).status_code == HTTP_FORBIDDEN


# ---------- 用词与入口 ----------


async def test_admin_pages_have_no_front_entries(
    hub_web: HubWebEnv, make_hub_user: MakeHubUser, make_node: MakeNode
) -> None:
    user = await make_hub_user()
    node = await make_node(user)
    # 换成新部件的页面不再用共享的 admin.css；其余的迁移后挪到前一组
    migrated = ("/admin", "/admin/users", "/admin/nodes")
    legacy = (
        f"/admin/users/{user.id}",
        "/admin/invites",
        "/admin/audit",
        "/admin/system",
        "/admin/releases",
        f"/admin/nodes/{node.public_id}",
    )
    for path in (*migrated, *legacy):
        response = await hub_web.client.get(path)
        assert response.status_code == HTTP_OK, path
        visible_text = RANDOM_TOKEN_PATTERN.sub("", response.text)
        assert [word for word in FRONT_WORDS if word in visible_text] == [], path
        assert [link for link in FRONT_PATHS if f'"{link}"' in response.text] == [], path
        assert ("/static/css/admin.css" in response.text) == (path in legacy), path
    assert (await hub_web.client.get("/static/css/admin.css")).status_code == HTTP_OK
    for path in FRONT_PATHS:
        assert (await hub_web.client.get(path)).status_code == HTTP_NOT_FOUND, path


def test_admin_templates_have_no_front_words_or_unsafe_output() -> None:
    """提示语只在特定操作后出现，扫描模板源码才能覆盖全部分支。"""
    for path in (HUB_TEMPLATE_DIR / "admin").glob("*.html"):
        source = path.read_text(encoding="utf-8")
        assert [word for word in (*FRONT_WORDS, "| safe", "|safe", "innerHTML") if word in source] == [], path.name
