"""管理后台（Web 层）：权限依赖、审批与通知邮件、敏感动作二次验证、邀请码、重置链接、审计、系统设置、公告，
以及「管理端响应里不出现别人的事务、群、设置值」。

A 的 ``TotpService.verify`` 与 ``AuthService.send_review_result_mail`` 用替身代替，只验证 M 的调用与处理。
"""

import asyncio
import re
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path

import httpx
import pyotp
import pytest
from sqlalchemy import select

from note_cue.api import admin_routes
from note_cue.api.app import create_app
from note_cue.api.security import LoginRateLimiter, WindowRateLimiter
from note_cue.app_context import build_context
from note_cue.clock import now_millis
from note_cue.consts.auth_consts import (
    SMTP_TEST_ACCOUNT_MAX_PER_HOUR,
    AuditAction,
    Role,
    UserStatus,
)
from note_cue.consts.group_consts import GroupTier
from note_cue.consts.item_consts import ItemCategory, ItemStatus, Urgency
from note_cue.consts.setting_consts import UserSettingKey
from note_cue.consts.web_consts import INVITE_FRAGMENT_KEY, LOGIN_MAX_FAILURES, REGISTER_PATH
from note_cue.dao import group_dao, user_dao, user_setting_dao
from note_cue.manager.password_hasher import token_digest
from note_cue.model.orm import Announcement, AuditLog, InviteCode, NoticeItem
from tests.conftest import TEST_BASE_URL
from tests.fakes import ScriptedCompleter, TestUser, login_as, make_settings

MARKER_BYTES = 8
GROUP_ID = 4242
HTTP_OK = 200
HTTP_SEE_OTHER = 303
HTTP_BAD_REQUEST = 400
HTTP_FORBIDDEN = 403
HTTP_NOT_FOUND = 404
HTTP_UNPROCESSABLE = 422


def marker(prefix: str) -> str:
    return f"{prefix}{secrets.token_hex(MARKER_BYTES)}"


@pytest.fixture(autouse=True)
def fresh_limiters(monkeypatch) -> None:
    monkeypatch.setattr(admin_routes, "reauth_limiter", LoginRateLimiter())
    monkeypatch.setattr(admin_routes, "smtp_test_account_limiter", WindowRateLimiter(SMTP_TEST_ACCOUNT_MAX_PER_HOUR))
    monkeypatch.setattr(admin_routes, "smtp_test_ip_limiter", WindowRateLimiter(SMTP_TEST_ACCOUNT_MAX_PER_HOUR))


@pytest.fixture(autouse=True)
def fake_totp(web, monkeypatch) -> None:
    context = web.context

    async def verify(user_id: int, code: str) -> bool:
        async with context.session_factory() as session:
            row = await user_dao.get_user(session, user_id)
        if row is None or row.totp_secret is None:
            return False
        return pyotp.TOTP(context.secret_box.for_user(user_id).decrypt(row.totp_secret)).verify(code, valid_window=1)

    monkeypatch.setattr(context.totp, "verify", verify)


class MailRecorder:
    """``AuthService.send_review_result_mail`` 的替身：记下调用，返回预设结果。"""

    def __init__(self) -> None:
        self.calls: list[tuple[int, bool]] = []
        self.result = True

    async def __call__(self, user_id: int, *, is_approved: bool) -> bool:
        self.calls.append((user_id, is_approved))
        return self.result


@pytest.fixture(autouse=True)
def review_mail(web, monkeypatch) -> MailRecorder:
    recorder = MailRecorder()
    monkeypatch.setattr(web.context.auth, "send_review_result_mail", recorder, raising=False)
    return recorder


ClientFor = Callable[[TestUser], Awaitable[tuple[httpx.AsyncClient, str]]]


@pytest.fixture
async def client_for(web) -> AsyncIterator[ClientFor]:
    """为指定账号建一个已登录的客户端（同一个应用），返回 (客户端, CSRF token)。"""
    app = web.client._transport.app  # noqa: SLF001 - 复用 web 夹具里的被测应用
    clients: list[httpx.AsyncClient] = []

    async def make(user: TestUser) -> tuple[httpx.AsyncClient, str]:
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=TEST_BASE_URL)
        clients.append(client)
        return client, await login_as(client, user)

    yield make
    for client in clients:
        await client.aclose()


def reauth_form(user: TestUser, csrf: str) -> dict[str, str]:
    return {"csrf_token": csrf, "current_password": user.password, "totp_code": pyotp.TOTP(user.totp_seed).now()}


async def load(web, user_id: int):
    async with web.context.session_factory() as session:
        return await user_dao.get_user(session, user_id)


async def audit_actions(web) -> list[str]:
    async with web.context.session_factory() as session:
        return [row.action for row in await session.scalars(select(AuditLog))]


# ---------------------------------------------------------------- Web 层权限


ADMIN_PAGES = [
    "/admin/users",
    "/admin/invites",
    "/admin/audit",
    "/admin/system",
    "/admin/announcements",
    "/admin/slots",
]
EXPECTED_STATUS = {
    Role.USER: [HTTP_FORBIDDEN] * 6,
    Role.STAFF: [HTTP_OK, HTTP_OK, *[HTTP_FORBIDDEN] * 4],
    Role.ADMIN: [HTTP_OK] * 6,
}


@pytest.mark.parametrize("role", [Role.USER, Role.STAFF, Role.ADMIN])
async def test_page_permissions(web, make_user, client_for, role) -> None:
    user = await make_user(role=role)
    client, _ = await client_for(user)
    statuses = [(await client.get(path)).status_code for path in ADMIN_PAGES]
    assert statuses == EXPECTED_STATUS[role]


async def test_owner_sees_all_pages(web) -> None:
    for path in ADMIN_PAGES:
        assert (await web.client.get(path)).status_code == HTTP_OK


async def test_anonymous_is_redirected_to_login(web) -> None:
    web.client.cookies.clear()
    response = await web.client.get("/admin/users")
    assert response.status_code == HTTP_SEE_OTHER and response.headers["location"] == "/login"


async def test_staff_cannot_post_admin_only_actions(web, make_user, client_for) -> None:
    staff = await make_user(role=Role.STAFF)
    user = await make_user(role=Role.USER)
    client, csrf = await client_for(staff)
    form = reauth_form(staff, csrf)
    assert (await client.post(f"/admin/users/{user.id}/role", data={**form, "role": "staff"})).status_code == (
        HTTP_FORBIDDEN
    )
    assert (await client.post(f"/admin/users/{user.id}/delete", data=form)).status_code == HTTP_FORBIDDEN
    assert (await client.post("/admin/owner/transfer", data={**form, "target_user_id": user.id})).status_code == (
        HTTP_FORBIDDEN
    )
    assert (await client.post("/admin/announcements", data={"csrf_token": csrf, "body": "x"})).status_code == (
        HTTP_FORBIDDEN
    )
    assert (await load(web, user.id)).role == Role.USER


async def test_staff_cannot_disable_staff_via_web(web, make_user, client_for) -> None:
    staff = await make_user(role=Role.STAFF)
    other = await make_user(role=Role.STAFF)
    client, csrf = await client_for(staff)
    response = await client.post(f"/admin/users/{other.id}/disable", data={"csrf_token": csrf})
    assert response.status_code == HTTP_FORBIDDEN
    assert (await load(web, other.id)).status == UserStatus.ACTIVE


async def test_post_without_csrf_is_rejected(web, make_user) -> None:
    pending = await make_user(role=Role.USER, status=UserStatus.PENDING)
    response = await web.client.post(f"/admin/users/{pending.id}/approve", data={"csrf_token": "x"})
    assert response.status_code == HTTP_FORBIDDEN
    assert (await load(web, pending.id)).status == UserStatus.PENDING


async def test_invalid_filters_are_422(web) -> None:
    assert (await web.client.get("/admin/users?status=bogus")).status_code == HTTP_UNPROCESSABLE
    assert (await web.client.get("/admin/users?role=root")).status_code == HTTP_UNPROCESSABLE
    assert (await web.client.get("/admin/audit?action=bogus")).status_code == HTTP_UNPROCESSABLE
    assert (await web.client.get("/admin/users?page=0")).status_code == HTTP_UNPROCESSABLE
    assert (await web.client.get("/admin/users?status=&role=&q=")).status_code == HTTP_OK


async def test_missing_user_is_404(web) -> None:
    assert (await web.client.get(f"/admin/users/{web.owner.id + 10_000}")).status_code == HTTP_NOT_FOUND


# ---------------------------------------------------------------- 审批与通知邮件


async def test_approve_sends_review_mail(web, make_user, client_for, review_mail) -> None:
    staff = await make_user(role=Role.STAFF)
    pending = await make_user(role=Role.USER, status=UserStatus.PENDING)
    client, csrf = await client_for(staff)
    response = await client.post(f"/admin/users/{pending.id}/approve", data={"csrf_token": csrf})
    assert response.status_code == HTTP_SEE_OTHER
    assert response.headers["location"] == f"/admin/users/{pending.id}?notice=approved"
    assert review_mail.calls == [(pending.id, True)]
    assert (await load(web, pending.id)).status == UserStatus.ACTIVE


async def test_reject_with_mail_failure_still_rejects(web, make_user, review_mail) -> None:
    review_mail.result = False
    pending = await make_user(role=Role.USER, status=UserStatus.PENDING)
    response = await web.client.post(f"/admin/users/{pending.id}/reject", data={"csrf_token": web.csrf})
    assert response.headers["location"].endswith("notice=rejected_mail_skipped")
    assert review_mail.calls == [(pending.id, False)]
    assert (await load(web, pending.id)).status == UserStatus.REJECTED


async def test_approve_twice_is_conflict_without_mail(web, make_user, review_mail) -> None:
    user = await make_user(role=Role.USER)
    response = await web.client.post(f"/admin/users/{user.id}/approve", data={"csrf_token": web.csrf})
    assert response.headers["location"].endswith("notice=state_conflict")
    assert review_mail.calls == []


async def test_disable_logs_target_out(web, make_user, client_for) -> None:
    user = await make_user(role=Role.USER)
    user_client, _ = await client_for(user)
    assert (await user_client.get("/admin/users")).status_code == HTTP_FORBIDDEN, "signed in, but no permission"
    await web.client.post(f"/admin/users/{user.id}/disable", data={"csrf_token": web.csrf})
    response = await user_client.get("/admin/users")
    assert response.status_code == HTTP_SEE_OTHER and response.headers["location"] == "/login"


# ---------------------------------------------------------------- 敏感动作


async def test_role_change_without_password_is_rejected(web, make_user) -> None:
    user = await make_user(role=Role.USER)
    data = {"csrf_token": web.csrf, "role": "staff", "totp_code": pyotp.TOTP(web.owner.totp_seed).now()}
    response = await web.client.post(f"/admin/users/{user.id}/role", data=data)
    assert response.headers["location"].endswith("notice=reauth_failed")
    assert (await load(web, user.id)).role == Role.USER
    assert AuditAction.USER_ROLE_CHANGE not in await audit_actions(web)


async def test_delete_without_totp_is_rejected(web, make_user) -> None:
    user = await make_user(role=Role.USER)
    data = {"csrf_token": web.csrf, "current_password": web.owner.password}
    response = await web.client.post(f"/admin/users/{user.id}/delete", data=data)
    assert response.headers["location"].endswith("notice=reauth_failed")
    assert await load(web, user.id) is not None


async def test_reauth_failures_lock_the_actor(web, make_user) -> None:
    user = await make_user(role=Role.USER)
    bad = {"csrf_token": web.csrf, "current_password": secrets.token_urlsafe(MARKER_BYTES), "totp_code": "000000"}
    for _ in range(LOGIN_MAX_FAILURES):
        await web.client.post(f"/admin/users/{user.id}/delete", data=bad)
    response = await web.client.post(f"/admin/users/{user.id}/delete", data=reauth_form(web.owner, web.csrf))
    assert response.headers["location"].endswith("notice=reauth_locked")
    assert await load(web, user.id) is not None


async def test_concurrent_reauth_does_not_add_guesses(web, make_user) -> None:
    user = await make_user(role=Role.USER)
    bad = {"csrf_token": web.csrf, "current_password": secrets.token_urlsafe(MARKER_BYTES), "totp_code": "000000"}
    path = f"/admin/users/{user.id}/delete"
    replies = await asyncio.gather(*(web.client.post(path, data=bad) for _ in range(LOGIN_MAX_FAILURES * 2)))
    notices = [reply.headers["location"].rpartition("notice=")[2] for reply in replies]
    assert (notices.count("reauth_failed"), notices.count("reauth_locked")) == (LOGIN_MAX_FAILURES, LOGIN_MAX_FAILURES)


async def test_role_change_and_delete_with_reauth(web, make_user) -> None:
    user = await make_user(role=Role.USER)
    form = reauth_form(web.owner, web.csrf)
    response = await web.client.post(f"/admin/users/{user.id}/role", data={**form, "role": "staff"})
    assert response.headers["location"].endswith("notice=role_changed")
    assert (await load(web, user.id)).role == Role.STAFF
    response = await web.client.post(f"/admin/users/{user.id}/delete", data=form)
    assert response.headers["location"] == "/admin/users?notice=deleted"
    assert await load(web, user.id) is None


async def test_owner_transfer_keeps_actor_signed_in(web, make_user) -> None:
    admin = await make_user(role=Role.ADMIN)
    data = {**reauth_form(web.owner, web.csrf), "target_user_id": str(admin.id)}
    response = await web.client.post("/admin/owner/transfer", data=data)
    assert response.headers["location"].endswith("notice=owner_transferred")
    assert (await load(web, admin.id)).role == Role.OWNER
    assert (await load(web, web.owner.id)).role == Role.ADMIN
    page = await web.client.get("/admin/users")
    assert page.status_code == HTTP_OK
    assert (await web.client.get("/admin/system")).status_code == HTTP_OK


# ---------------------------------------------------------------- 重置链接


async def test_reset_link_shown_once_and_relative_without_base_url(web, make_user) -> None:
    user = await make_user(role=Role.USER)
    response = await web.client.post(f"/admin/users/{user.id}/reset-link", data={"csrf_token": web.csrf})
    assert response.status_code == HTTP_OK
    start = response.text.index("/reset-password?token=")
    token = response.text[start:].split("token=", 1)[1].split("<", 1)[0].strip()
    assert token
    assert 'data-testid="reset-link">/reset-password?token=' in response.text
    assert "PUBLIC_BASE_URL" in response.text
    again = await web.client.get(f"/admin/users/{user.id}")
    assert token not in again.text
    audit = await web.client.get("/admin/audit")
    assert token not in audit.text
    assert AuditAction.USER_RESET_LINK in await audit_actions(web)


# ---------------------------------------------------------------- 邀请码


async def test_invite_plaintext_shown_once_and_only_digest_stored(web) -> None:
    note = marker("note-")
    response = await web.client.post("/admin/invites", data={"csrf_token": web.csrf, "note": note, "max_uses": "2"})
    assert response.status_code == HTTP_OK
    start = response.text.index('data-testid="invite-code">') + len('data-testid="invite-code">')
    code = response.text[start:].split("<", 1)[0]
    async with web.context.session_factory() as session:
        invite = await session.scalar(select(InviteCode).where(InviteCode.note == note))
    assert invite.code_hash == token_digest(code) and invite.max_uses == 2
    # 没配 PUBLIC_BASE_URL：给相对地址，并提示补上域名
    assert f'data-testid="register-link">/register#invite={code}<' in response.text
    assert 'data-copy="register-link"' in response.text and "PUBLIC_BASE_URL" in response.text
    listing = await web.client.get("/admin/invites")
    assert note in listing.text and code not in listing.text
    assert AuditAction.INVITE_CREATE in await audit_actions(web)


async def test_invite_out_of_range_is_rejected(web) -> None:
    response = await web.client.post("/admin/invites", data={"csrf_token": web.csrf, "max_uses": "100000"})
    assert response.status_code == HTTP_UNPROCESSABLE


async def test_usable_invites_per_creator_are_capped(web) -> None:
    """R 审阅 L5：每个操作者手里的可用邀请码有上限；吊销一个之后又能再建。"""
    from note_cue.consts.auth_consts import MAX_USABLE_INVITES_PER_CREATOR

    for _ in range(MAX_USABLE_INVITES_PER_CREATOR):
        assert (await web.client.post("/admin/invites", data={"csrf_token": web.csrf})).status_code == HTTP_OK
    refused = await web.client.post("/admin/invites", data={"csrf_token": web.csrf})
    assert refused.status_code == 429
    async with web.context.session_factory() as session:
        first = await session.scalar(select(InviteCode).order_by(InviteCode.id))
        count = len(list(await session.scalars(select(InviteCode))))
    assert count == MAX_USABLE_INVITES_PER_CREATOR
    revoked = await web.client.post(f"/admin/invites/{first.id}/revoke", data={"csrf_token": web.csrf})
    assert revoked.status_code == 303
    assert (await web.client.post("/admin/invites", data={"csrf_token": web.csrf})).status_code == HTTP_OK


async def test_staff_sees_and_revokes_only_own_invites(web, make_user, client_for) -> None:
    staff = await make_user(role=Role.STAFF)
    owner_note, staff_note = marker("owner-"), marker("staff-")
    await web.client.post("/admin/invites", data={"csrf_token": web.csrf, "note": owner_note})
    client, csrf = await client_for(staff)
    await client.post("/admin/invites", data={"csrf_token": csrf, "note": staff_note})
    staff_page = await client.get("/admin/invites")
    assert staff_note in staff_page.text and owner_note not in staff_page.text
    owner_page = await web.client.get("/admin/invites")
    assert staff_note in owner_page.text and owner_note in owner_page.text

    async with web.context.session_factory() as session:
        owner_invite = await session.scalar(select(InviteCode).where(InviteCode.note == owner_note))
        staff_invite = await session.scalar(select(InviteCode).where(InviteCode.note == staff_note))
    response = await client.post(f"/admin/invites/{owner_invite.id}/revoke", data={"csrf_token": csrf})
    assert response.status_code == HTTP_NOT_FOUND
    response = await web.client.post(f"/admin/invites/{staff_invite.id}/revoke", data={"csrf_token": web.csrf})
    assert response.headers["location"].endswith("notice=invite_revoked")
    async with web.context.session_factory() as session:
        owner_invite = await session.get(InviteCode, owner_invite.id)
        staff_invite = await session.get(InviteCode, staff_invite.id)
    assert (owner_invite.is_revoked, staff_invite.is_revoked) == (False, True)
    assert AuditAction.INVITE_REVOKE in await audit_actions(web)


# ---------------------------------------------------------------- 管理端只出元数据


async def seed_private_data(web, user: TestUser) -> list[str]:
    """给 user 造一批私有数据（事务标题、群名、设置值），返回这些标记文本。"""
    title, group_name, mail_to = marker("title-"), marker("group-"), f"{marker('mail')}@example.com"
    now = now_millis()
    async with web.context.session_factory() as session:
        session.add(
            NoticeItem(
                user_id=user.id,
                title=title,
                category=ItemCategory.MEETING,
                urgency=Urgency.DIGEST,
                status=ItemStatus.PENDING,
                fingerprint=marker("fp"),
                group_id=GROUP_ID,
                gmt_create=now,
                gmt_modified=now,
            )
        )
        await group_dao.insert_if_absent(
            session, user.id, GROUP_ID, name=group_name, note="", tier=GroupTier.FULL, now=now
        )
        await user_setting_dao.upsert_value(session, user.id, UserSettingKey.MAIL_TO, mail_to, now)
        await session.commit()
    return [title, group_name, mail_to]


async def test_admin_pages_expose_only_metadata(web, make_user) -> None:
    user = await make_user(role=Role.USER)
    private = await seed_private_data(web, user)
    await web.client.post(f"/admin/users/{user.id}/force-logout", data={"csrf_token": web.csrf})
    pages = [
        await web.client.get("/admin/users"),
        await web.client.get(f"/admin/users?q={user.username}"),
        await web.client.get(f"/admin/users/{user.id}"),
        await web.client.get("/admin/audit"),
        await web.client.get("/admin/system"),
    ]
    for page in pages:
        assert page.status_code == HTTP_OK
        for text in private:
            assert text not in page.text
    detail = pages[2].text
    assert user.email in detail, "detail page shows the full email to user.view_meta holders"
    assert ">1<" in detail.replace(" ", ""), "stats show counts only"
    listing = pages[1].text
    assert user.email not in listing and f"{user.email[0]}***@" in listing


async def test_system_page_never_echoes_auth_code(web) -> None:
    auth_code = secrets.token_urlsafe(MARKER_BYTES)
    data = {
        "csrf_token": web.csrf,
        "smtp_host": "smtp.example.com",
        "smtp_port": "465",
        "smtp_security": "ssl",
        "smtp_user": "noreply@example.com",
        "smtp_password": auth_code,
        "mail_from_name": "note-cue",
    }
    response = await web.client.post("/admin/system", data=data)
    assert response.headers["location"] == "/admin/system?notice=saved"
    page = await web.client.get("/admin/system")
    assert auth_code not in page.text
    assert not await web.context.system_settings.is_registration_open()
    async with web.context.session_factory() as session:
        logs = list(
            await session.scalars(select(AuditLog).where(AuditLog.action == AuditAction.SYSTEM_SETTINGS_UPDATE))
        )
    assert len(logs) == 1 and auth_code not in str(logs[0].detail)
    assert logs[0].detail["is_registration_open"] is False


async def test_system_from_name_rejects_control_chars(web) -> None:
    data = {"csrf_token": web.csrf, "smtp_port": "465", "smtp_security": "ssl", "mail_from_name": "a\x07b"}
    response = await web.client.post("/admin/system/smtp", data=data)
    assert response.status_code == HTTP_BAD_REQUEST and 'id="mail_from_name-error"' in response.text


@pytest.mark.parametrize(
    "changes",
    [
        {"smtp_host": "http://smtp.example.com"},
        {"smtp_port": "0"},
        {"smtp_port": "abc"},
        {"smtp_security": "none"},
        {"smtp_user": "a b"},
        {"smtp_password": "a\nb"},
        {"mail_from_name": "a\r\nBcc: x"},
        {"smtp_host": "bad host", "smtp_port": "0", "mail_from_name": "a\x07b"},
    ],
)
async def test_invalid_system_smtp_keeps_what_was_typed(web, changes: dict[str, str]) -> None:
    before = await web.context.system_settings.overview()
    auth_code = secrets.token_urlsafe(MARKER_BYTES)
    typed = {
        "smtp_host": "typed.example.com",
        "smtp_port": "2525",
        "smtp_security": "starttls",
        "smtp_user": "typed@example.com",
        "smtp_password": auth_code,
        "mail_from_name": "刚填的名字",
    }
    response = await web.client.post("/admin/system/smtp", data={"csrf_token": web.csrf, **typed, **changes})
    assert response.status_code == HTTP_BAD_REQUEST and "没有保存" in response.text
    errors = set(re.findall(r'<p class="field-error" id="(\w+)-error"', response.text))
    assert errors == set(changes)
    for name in typed.keys() - changes.keys() - {"smtp_password", "smtp_security"}:
        assert typed[name] in response.text, name
    assert auth_code not in response.text
    assert await web.context.system_settings.overview() == before


async def test_changed_smtp_host_asks_for_the_code_again(web) -> None:
    form = {"csrf_token": web.csrf, "smtp_port": "465", "smtp_security": "ssl", "smtp_user": "a@example.com"}
    auth_code = secrets.token_urlsafe(MARKER_BYTES)
    first = {**form, "smtp_host": "smtp.example.com", "smtp_password": auth_code}
    saved = await web.client.post("/admin/system/smtp", data=first)
    assert saved.headers["location"].endswith("notice=saved")
    moved = await web.client.post("/admin/system/smtp", data={**form, "smtp_host": "other.example.com"})
    assert moved.status_code == HTTP_BAD_REQUEST
    assert 'id="smtp_password-error"' in moved.text and 'value="other.example.com"' in moved.text
    assert auth_code not in moved.text


async def test_smtp_test_without_config_and_rate_limit(web) -> None:
    for _ in range(SMTP_TEST_ACCOUNT_MAX_PER_HOUR):
        response = await web.client.post("/admin/system/smtp/test", data={"csrf_token": web.csrf})
        assert response.headers["location"].endswith("notice=smtp_test_skipped")
    response = await web.client.post("/admin/system/smtp/test", data={"csrf_token": web.csrf})
    assert response.headers["location"].endswith("notice=rate_limited")


# ---------------------------------------------------------------- 审计页


async def test_audit_filters(web, make_user) -> None:
    a = await make_user(role=Role.USER)
    b = await make_user(role=Role.USER)
    await web.client.post(f"/admin/users/{a.id}/force-logout", data={"csrf_token": web.csrf})
    await web.client.post(f"/admin/users/{b.id}/disable", data={"csrf_token": web.csrf})
    page = await web.client.get(f"/admin/audit?target={a.username}")
    assert a.username in page.text and b.username not in page.text
    page = await web.client.get("/admin/audit?action=user.disable")
    assert b.username in page.text and a.username not in page.text
    page = await web.client.get(f"/admin/audit?actor={web.owner.username.upper()}&action=")
    assert a.username in page.text and b.username in page.text


USERS_TABLE_HEAD_PATTERN = re.compile(r"<thead><tr>(.*?)</tr></thead>", re.S)
TABLE_HEADER_PATTERN = re.compile(r"<th[^>]*>([^<]+)</th>")
OPTIONAL_COLUMN_CLASS = "admin-col-optional"
NARROW_FIRST_COLUMNS = ["用户名", "角色", "状态"]
ADMIN_CSS_PATH = Path(admin_routes.__file__).parent / "static" / "css" / "admin.css"


async def test_users_table_keeps_key_columns_first_on_narrow_screens(web) -> None:
    """窄屏首屏要能看到用户名、角色、状态：这三列排最前，次要列带隐藏用的类，样式里窄屏隐藏它们。"""
    page = (await web.client.get("/admin/users")).text
    head = USERS_TABLE_HEAD_PATTERN.search(page)
    assert head is not None
    assert TABLE_HEADER_PATTERN.findall(head.group(1))[: len(NARROW_FIRST_COLUMNS)] == NARROW_FIRST_COLUMNS
    assert OPTIONAL_COLUMN_CLASS in head.group(1)
    css = ADMIN_CSS_PATH.read_text(encoding="utf-8")
    narrow = css[css.index("@media (max-width: 720px)") :]
    assert f".{OPTIONAL_COLUMN_CLASS} {{ display: none; }}" in narrow


# ---------------------------------------------------------------- 公告


async def test_announcement_lifecycle(web, make_user, client_for) -> None:
    body = f"<script>{marker('a')}</script>"
    response = await web.client.post("/admin/announcements", data={"csrf_token": web.csrf, "body": body})
    assert response.headers["location"].endswith("notice=announcement_created")
    staff = await make_user(role=Role.STAFF)
    client, _ = await client_for(staff)
    page = await client.get("/admin/invites")
    assert body not in page.text and "&lt;script&gt;" in page.text, "shown escaped on every page"

    async with web.context.session_factory() as session:
        row = await session.scalar(select(Announcement))
    await web.client.post(f"/admin/announcements/{row.id}/toggle", data={"csrf_token": web.csrf})
    assert await web.context.announcements.list_active() == []
    response = await web.client.post(f"/admin/announcements/{row.id}/delete", data={"csrf_token": web.csrf})
    assert response.headers["location"].endswith("notice=announcement_deleted")
    response = await web.client.post(f"/admin/announcements/{row.id}/delete", data={"csrf_token": web.csrf})
    assert response.status_code == HTTP_NOT_FOUND
    actions = await audit_actions(web)
    assert {AuditAction.ANNOUNCEMENT_CREATE, AuditAction.ANNOUNCEMENT_UPDATE, AuditAction.ANNOUNCEMENT_DELETE} <= set(
        actions
    )


ANONYMOUS_PAGES = ["/login", "/register", "/forgot-password", "/reset-password?token=invalid"]
"""未登录也能打开的页面：不显示站内公告。"""


async def test_announcement_only_shown_to_logged_in_users(web, make_user, client_for) -> None:
    body = marker("notice")
    await web.client.post("/admin/announcements", data={"csrf_token": web.csrf, "body": body})
    user = await make_user(role=Role.USER)
    member, _ = await client_for(user)
    assert body in (await member.get("/today")).text
    app = web.client._transport.app  # noqa: SLF001 - 复用 web 夹具里的被测应用
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=TEST_BASE_URL) as anonymous:
        for path in ANONYMOUS_PAGES:
            page = await anonymous.get(path)
            assert body not in page.text and "announcement-bar" not in page.text, path


async def test_blank_announcement_is_rejected(web) -> None:
    response = await web.client.post("/admin/announcements", data={"csrf_token": web.csrf, "body": "   "})
    assert response.status_code == HTTP_BAD_REQUEST
    assert await web.context.announcements.list_active() == []


@pytest.mark.parametrize("status", list(UserStatus))
async def test_detail_page_shows_actions_by_status(web, make_user, status) -> None:
    user = await make_user(role=Role.USER, status=status)
    page = await web.client.get(f"/admin/users/{user.id}")
    assert page.status_code == HTTP_OK
    has_approve = f"/admin/users/{user.id}/approve" in page.text
    has_reset = f"/admin/users/{user.id}/reset-link" in page.text
    assert has_approve == (status == UserStatus.PENDING)
    assert has_reset == (status in (UserStatus.ACTIVE, UserStatus.DISABLED))
    assert (
        "/admin/owner/transfer" in page.text
        if status == UserStatus.ACTIVE
        else "/admin/owner/transfer" not in page.text
    )


async def test_staff_detail_hides_admin_only_forms(web, make_user, client_for) -> None:
    staff = await make_user(role=Role.STAFF)
    user = await make_user(role=Role.USER)
    admin = await make_user(role=Role.ADMIN)
    client, _ = await client_for(staff)
    page = await client.get(f"/admin/users/{user.id}")
    assert page.status_code == HTTP_OK
    assert f"/admin/users/{user.id}/disable" in page.text
    assert f"/admin/users/{user.id}/role" not in page.text and f"/admin/users/{user.id}/delete" not in page.text
    page = await client.get(f"/admin/users/{admin.id}")
    assert page.status_code == HTTP_OK and f"/admin/users/{admin.id}/disable" not in page.text


async def test_one_time_links_use_public_base_url_not_host_header(
    tmp_path, database_url, owner_user, make_user
) -> None:
    base = "https://note.example.com"
    settings = make_settings(tmp_path, database_url=database_url, public_base_url=base)
    context = build_context(settings, completer=ScriptedCompleter(["{}"]), notifiers=[], operator_id=owner_user.id)
    user = await make_user(role=Role.USER)
    transport = httpx.ASGITransport(app=create_app(context))
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://evil.example.net") as client:
            csrf = await login_as(client, owner_user)
            response = await client.post(f"/admin/users/{user.id}/reset-link", data={"csrf_token": csrf})
            invited = await client.post("/admin/invites", data={"csrf_token": csrf})
    finally:
        await context.close()
    assert f'data-testid="reset-link">{base}/reset-password?token=' in response.text
    assert "evil.example.net" not in response.text
    code = re.search(r'data-testid="invite-code">([^<]+)<', invited.text).group(1)
    assert f'data-testid="register-link">{base}/register#invite={code}<' in invited.text
    assert "PUBLIC_BASE_URL" not in invited.text and "evil.example.net" not in invited.text


async def test_register_page_loads_the_script_that_fills_the_invite(web) -> None:
    app = web.client._transport.app  # noqa: SLF001 - 复用 web 夹具里的被测应用
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=TEST_BASE_URL) as anonymous:
        page = (await anonymous.get(REGISTER_PATH)).text
        script = (await anonymous.get("/static/js/auth.js")).text
    assert 'src="/static/js/auth.js"' in page and 'id="invite_code"' in page
    # 脚本里抄了一份的键名与输入框 id，要和服务端、模板一致
    assert f'INVITE_FRAGMENT_KEY = "{INVITE_FRAGMENT_KEY}";' in script
    assert 'INVITE_INPUT_ID = "invite_code";' in script
