"""认证流程：注册（邀请码次数 / 过期 / 吊销 / 并发）、邮箱验证、登录（四种状态、防枚举、频控）、TOTP 登录、
登出、找回与重置口令（两种令牌）、没配系统 SMTP 时的降级。口令与令牌一律运行时生成。"""

import asyncio
import re
import secrets
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from email.message import EmailMessage
from pathlib import Path

import httpx
import pyotp
import pytest
from sqlalchemy import func, select

from note_cue.api import account_routes, auth_routes
from note_cue.api.app import create_app
from note_cue.api.security import CooldownLimiter, LoginRateLimiter, WindowRateLimiter
from note_cue.app_context import AppContext, build_context
from note_cue.clock import now_millis
from note_cue.consts.auth_consts import (
    AUTH_TOKEN_TTL_MILLIS,
    FORGOT_ACCOUNT_MAX_PER_HOUR,
    FORGOT_IP_MAX_PER_HOUR,
    REGISTER_IP_MAX_PER_HOUR,
    TOTP_ACCOUNT_MAX_PER_HOUR,
    TOTP_IP_MAX_PER_HOUR,
    VERIFY_RESEND_ACCOUNT_MAX_PER_HOUR,
    VERIFY_RESEND_IP_MAX_PER_HOUR,
    AuditAction,
    AuthTokenPurpose,
    Role,
    UserStatus,
)
from note_cue.consts.web_consts import (
    EXPORT_COOLDOWN_SECONDS,
    LOGIN_ACCOUNT_GLOBAL_MAX_FAILURES,
    LOGIN_MAX_FAILURES,
    SESSION_COOKIE_NAME,
)
from note_cue.dao import user_dao
from note_cue.dao.database import SessionFactory
from note_cue.manager import mailer
from note_cue.manager.password_hasher import token_digest
from note_cue.model.orm import AppUser, AuditLog, AuthToken, InviteCode
from note_cue.service.auth_service import RegisterResult, RegistrationInput
from tests.fakes import ScriptedCompleter, TestUser, login_as, make_settings

TEST_BASE_URL = "http://testserver"
PUBLIC_BASE_URL = "https://note.example.test"
SMTP_HOST = "smtp.example.test"
SMTP_SENDER = "noreply@example.test"
SECRET_BYTES = 24
INVITE_BYTES = 16
DAY_MILLIS = 86_400_000
OTHER_CLIENT_IP = "198.51.100.7"
CSRF_PATTERN = re.compile(r'name="csrf_token" value="([^"]+)"')
LINK_TOKEN_PATTERN = re.compile(r"\?token=([A-Za-z0-9_\-]+)")
INVALID_LOGIN_TEXT = "账号或口令错误"
FORGOT_DONE_TEXT = "如果这个账号存在且绑定了邮箱"


def new_plain() -> str:
    """运行时生成的随机口令（满足最短长度）。"""
    return secrets.token_urlsafe(SECRET_BYTES)


@dataclass(slots=True)
class AuthEnv:
    """未登录的客户端 + 应用容器 + 截获的账号邮件。"""

    client: httpx.AsyncClient
    context: AppContext
    mails: list[EmailMessage]
    app: object


@pytest.fixture(autouse=True)
def fresh_limiters(monkeypatch: pytest.MonkeyPatch) -> None:
    """频控器是模块级单例：每个测试换一套新的，互不影响。"""
    for name in ("login_limiter", "login_account_limiter"):
        monkeypatch.setattr(auth_routes, name, LoginRateLimiter())
    monkeypatch.setattr(
        auth_routes, "login_account_global_limiter", LoginRateLimiter(max_failures=LOGIN_ACCOUNT_GLOBAL_MAX_FAILURES)
    )
    window_limits = {
        "totp_ip_limiter": TOTP_IP_MAX_PER_HOUR,
        "totp_account_limiter": TOTP_ACCOUNT_MAX_PER_HOUR,
        "register_ip_limiter": REGISTER_IP_MAX_PER_HOUR,
        "register_account_limiter": auth_routes.REGISTER_ACCOUNT_MAX_PER_HOUR,
        "forgot_ip_limiter": FORGOT_IP_MAX_PER_HOUR,
        "forgot_account_limiter": FORGOT_ACCOUNT_MAX_PER_HOUR,
    }
    for name, limit in window_limits.items():
        monkeypatch.setattr(auth_routes, name, WindowRateLimiter(limit))
    monkeypatch.setattr(account_routes, "credential_limiter", LoginRateLimiter())
    monkeypatch.setattr(account_routes, "export_limiter", CooldownLimiter(EXPORT_COOLDOWN_SECONDS))
    monkeypatch.setattr(account_routes, "resend_ip_limiter", WindowRateLimiter(VERIFY_RESEND_IP_MAX_PER_HOUR))
    monkeypatch.setattr(account_routes, "resend_account_limiter", WindowRateLimiter(VERIFY_RESEND_ACCOUNT_MAX_PER_HOUR))


async def _make_env(
    tmp_path: Path, database_url: str, owner: TestUser, monkeypatch: pytest.MonkeyPatch, *, with_mail: bool
) -> tuple[AppContext, list[EmailMessage]]:
    mails: list[EmailMessage] = []

    async def capture(_config: mailer.SmtpConfig, message: EmailMessage) -> None:
        mails.append(message)

    monkeypatch.setattr(mailer, "send_email", capture)
    overrides = {"public_base_url": PUBLIC_BASE_URL, "smtp_host": SMTP_HOST, "smtp_user": SMTP_SENDER}
    settings = make_settings(tmp_path, database_url=database_url, **(overrides if with_mail else {}))
    context = build_context(settings, completer=ScriptedCompleter(["{}"]), notifiers=[], operator_id=owner.id)
    return context, mails


@pytest.fixture
async def auth_env(
    tmp_path: Path,
    database_url: str,
    session_factory: SessionFactory,
    owner_user: TestUser,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[AuthEnv]:
    """配了系统 SMTP 与 ``public_base_url`` 的应用；邮件被截获在 ``mails`` 里，不连真实 SMTP。"""
    context, mails = await _make_env(tmp_path, database_url, owner_user, monkeypatch, with_mail=True)
    app = create_app(context)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=TEST_BASE_URL) as client:
            yield AuthEnv(client, context, mails, app)
    finally:
        await context.close()


@pytest.fixture
async def bare_env(
    tmp_path: Path,
    database_url: str,
    session_factory: SessionFactory,
    owner_user: TestUser,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[AuthEnv]:
    """没配系统 SMTP、没配 ``public_base_url`` 的应用。"""
    context, mails = await _make_env(tmp_path, database_url, owner_user, monkeypatch, with_mail=False)
    app = create_app(context)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=TEST_BASE_URL) as client:
            yield AuthEnv(client, context, mails, app)
    finally:
        await context.close()


def client_for(env: AuthEnv, ip: str = OTHER_CLIENT_IP) -> httpx.AsyncClient:
    """同一个应用的另一个客户端（另一个来源 IP、另一份 Cookie）。"""
    transport = httpx.ASGITransport(app=env.app, client=(ip, 123))
    return httpx.AsyncClient(transport=transport, base_url=TEST_BASE_URL)


async def page_csrf(client: httpx.AsyncClient, path: str = "/login") -> str:
    """打开一个带表单的页面，取出（匿名会话里的）CSRF token。"""
    response = await client.get(path)
    match = CSRF_PATTERN.search(response.text)
    assert match is not None, path
    return match.group(1)


async def post_login(client: httpx.AsyncClient, identifier: str, plain: str) -> httpx.Response:
    csrf = await page_csrf(client)
    return await client.post("/login", data={"csrf_token": csrf, "identifier": identifier, "password": plain})


async def post_totp(client: httpx.AsyncClient, code: str) -> httpx.Response:
    csrf = await page_csrf(client, "/login/totp")
    return await client.post("/login/totp", data={"csrf_token": csrf, "code": code})


async def make_invite(
    session_factory: SessionFactory,
    *,
    max_uses: int = 1,
    expires_at: int | None = None,
    is_revoked: bool = False,
    created_by: int | None = None,
) -> str:
    """插一个邀请码，返回明文。"""
    plain = secrets.token_urlsafe(INVITE_BYTES)
    now = now_millis()
    async with session_factory() as session:
        invite = InviteCode(
            code_hash=token_digest(plain),
            note="",
            max_uses=max_uses,
            used_count=0,
            expires_at=now + DAY_MILLIS if expires_at is None else expires_at,
            is_revoked=is_revoked,
            created_by=created_by,
            gmt_create=now,
            gmt_modified=now,
        )
        session.add(invite)
        await session.commit()
    return plain


def registration_form(invite: str, plain: str) -> dict[str, str]:
    name = f"u_{secrets.token_hex(4)}"
    return {
        "invite_code": invite,
        "username": name,
        "email": f"{name}@example.test",
        "nickname": "同学",
        "password": plain,
        "password_confirm": plain,
    }


async def post_register(client: httpx.AsyncClient, form: dict[str, str]) -> httpx.Response:
    csrf = await page_csrf(client, "/register")
    return await client.post("/register", data={"csrf_token": csrf, **form})


async def get_user(session_factory: SessionFactory, user_id: int) -> AppUser | None:
    async with session_factory() as session:
        return await user_dao.get_user(session, user_id)


async def audit_actions(session_factory: SessionFactory) -> list[AuditLog]:
    async with session_factory() as session:
        return list(await session.scalars(select(AuditLog).order_by(AuditLog.id)))


def wrong_totp_code(seed: str) -> str:
    """一个当前时间窗前后都不成立的 6 位验证码。"""
    totp = pyotp.TOTP(seed)
    now = time.time()
    valid = {totp.at(now, counter_offset=offset) for offset in (-1, 0, 1)}
    return next(code for code in (f"{n:06d}" for n in range(len(valid) + 1)) if code not in valid)


def mail_token(message: EmailMessage) -> str:
    body = message.get_content()
    assert PUBLIC_BASE_URL in body
    match = LINK_TOKEN_PATTERN.search(body)
    assert match is not None
    return match.group(1)


# ---------- 注册与邀请码 ----------


async def test_register_creates_pending_user_and_sends_verification(
    auth_env: AuthEnv, session_factory: SessionFactory, owner_user: TestUser
) -> None:
    invite = await make_invite(session_factory, created_by=owner_user.id)
    form = registration_form(invite, new_plain())
    form["username"] = form["username"].upper()
    response = await post_register(auth_env.client, form)
    assert response.status_code == 200
    assert "注册成功" in response.text
    async with session_factory() as session:
        user = await user_dao.get_by_username(session, form["username"].lower())
    assert user is not None
    assert user.status == UserStatus.PENDING
    assert user.role == Role.USER
    assert user.invited_by == owner_user.id
    assert not user.is_email_verified
    assert form["password"] not in user.password_hash
    assert len(auth_env.mails) == 1
    assert auth_env.mails[0]["To"] == user.email
    token = mail_token(auth_env.mails[0])
    verified = await auth_env.client.get(f"/verify-email?token={token}")
    assert verified.status_code == 200
    assert (await get_user(session_factory, user.id)).is_email_verified
    again = await auth_env.client.get(f"/verify-email?token={token}")
    assert again.status_code == 400
    actions = [log.action for log in await audit_actions(session_factory)]
    assert AuditAction.REGISTER in actions
    assert AuditAction.EMAIL_VERIFY in actions


async def test_invite_use_count_is_enforced(auth_env: AuthEnv, session_factory: SessionFactory) -> None:
    invite = await make_invite(session_factory, max_uses=1)
    first = await post_register(auth_env.client, registration_form(invite, new_plain()))
    assert first.status_code == 200
    second = await post_register(auth_env.client, registration_form(invite, new_plain()))
    assert second.status_code == 400
    assert "邀请码无效" in second.text


@pytest.mark.parametrize("variant", ["expired", "revoked", "unknown"])
async def test_unusable_invites_are_rejected(auth_env: AuthEnv, session_factory: SessionFactory, variant: str) -> None:
    if variant == "expired":
        invite = await make_invite(session_factory, expires_at=now_millis() - 1)
    elif variant == "revoked":
        invite = await make_invite(session_factory, is_revoked=True)
    else:
        invite = secrets.token_urlsafe(INVITE_BYTES)
    response = await post_register(auth_env.client, registration_form(invite, new_plain()))
    assert response.status_code == 400
    assert "邀请码无效" in response.text
    async with session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(AppUser)) == 1


async def test_duplicate_identity_does_not_consume_invite(
    auth_env: AuthEnv, session_factory: SessionFactory, owner_user: TestUser
) -> None:
    invite = await make_invite(session_factory, max_uses=1)
    form = registration_form(invite, new_plain())
    form["username"] = owner_user.username
    response = await post_register(auth_env.client, form)
    assert response.status_code == 400
    assert "用户名或邮箱已被占用" in response.text
    ok = await post_register(auth_env.client, registration_form(invite, new_plain()))
    assert ok.status_code == 200


async def test_concurrent_registration_cannot_overuse_invite(
    auth_env: AuthEnv, session_factory: SessionFactory
) -> None:
    invite = await make_invite(session_factory, max_uses=1)
    forms = []
    for _ in range(3):
        raw = registration_form(invite, new_plain())
        forms.append(RegistrationInput(invite, raw["username"], raw["email"], raw["nickname"], raw["password"]))
    outcomes = await asyncio.gather(*(auth_env.context.auth.register(form) for form in forms))
    results = sorted(outcome.result for outcome in outcomes)
    assert results.count(RegisterResult.CREATED) == 1
    assert results.count(RegisterResult.INVITE_INVALID) == 2
    async with session_factory() as session:
        used = await session.scalar(select(InviteCode.used_count))
    assert used == 1


async def test_register_validates_input(auth_env: AuthEnv, session_factory: SessionFactory) -> None:
    invite = await make_invite(session_factory)
    form = registration_form(invite, new_plain())
    form["password_confirm"] = new_plain()
    mismatch = await post_register(auth_env.client, form)
    assert mismatch.status_code == 400
    # 说明写在出错的那一栏旁边；口令之外已填的都留着，不用重新找邀请码
    assert 'id="password_confirm-error"' in mismatch.text and f'value="{invite}"' in mismatch.text
    assert form["password"] not in mismatch.text and form["password_confirm"] not in mismatch.text
    form = registration_form(invite, new_plain())
    form["username"] = "坏名字"
    bad_name = await post_register(auth_env.client, form)
    assert bad_name.status_code == 400 and 'id="username-error"' in bad_name.text
    async with session_factory() as session:
        assert await session.scalar(select(InviteCode.used_count)) == 0


async def test_register_page_states_what_the_server_keeps(auth_env: AuthEnv) -> None:
    """注册页如实说明服务器保存什么、部署者技术上能读到，不承诺「只有你自己能看到」。"""
    page = (await auth_env.client.get("/register")).text
    assert "密钥的密文" in page and "QQ 登录会话" in page and "部署这台服务器的人" in page
    assert "只有你自己能看到" not in page


async def test_registration_closed(auth_env: AuthEnv, session_factory: SessionFactory) -> None:
    await auth_env.context.system_settings.set_registration_open(False)
    page = await auth_env.client.get("/register")
    assert "暂未开放注册" in page.text
    login = await auth_env.client.get("/login")
    assert 'href="/register"' not in login.text


async def test_register_ip_rate_limit(auth_env: AuthEnv) -> None:
    form = registration_form(secrets.token_urlsafe(INVITE_BYTES), new_plain())
    form["username"] = "坏名字"
    for _ in range(REGISTER_IP_MAX_PER_HOUR):
        response = await post_register(auth_env.client, form)
        assert response.status_code == 400
    limited = await post_register(auth_env.client, form)
    assert limited.status_code == 429


# ---------- 登录 ----------


async def test_active_user_logs_in_with_username_or_email(
    auth_env: AuthEnv, make_user, session_factory: SessionFactory
) -> None:
    user = await make_user(role=Role.USER)
    response = await post_login(auth_env.client, user.username.upper(), user.password)
    assert response.status_code == 303
    assert response.headers["location"] == "/"
    assert (await auth_env.client.get("/account")).status_code == 200
    other = client_for(auth_env)
    async with other:
        by_email = await post_login(other, user.email, user.password)
        assert by_email.status_code == 303
    row = await get_user(session_factory, user.id)
    assert row.last_login_at is not None


@pytest.mark.parametrize(
    ("status", "text"),
    [
        (UserStatus.PENDING, "等待管理员审核"),
        (UserStatus.DISABLED, "已被停用"),
        (UserStatus.REJECTED, "未通过审核"),
    ],
)
async def test_blocked_statuses_only_revealed_after_correct_password(
    auth_env: AuthEnv, make_user, status: UserStatus, text: str
) -> None:
    user = await make_user(role=Role.USER, status=status)
    wrong = await post_login(auth_env.client, user.username, new_plain())
    assert wrong.status_code == 401
    assert INVALID_LOGIN_TEXT in wrong.text
    assert text not in wrong.text
    right = await post_login(auth_env.client, user.username, user.password)
    assert right.status_code == 403
    assert text in right.text
    assert (await auth_env.client.get("/account")).status_code == 303


async def test_login_error_is_tied_to_the_password_field(auth_env: AuthEnv, make_user) -> None:
    """账号或口令不对时说明挂在口令框上；与填的内容无关的状态说明（待审核等）不标红任何一栏。"""
    user = await make_user(role=Role.USER, status=UserStatus.PENDING)
    wrong = await post_login(auth_env.client, user.username, new_plain())
    assert 'aria-invalid="true" aria-describedby="password-error"' in wrong.text and 'id="password-error"' in wrong.text
    blocked = await post_login(auth_env.client, user.username, user.password)
    assert "aria-invalid" not in blocked.text and 'role="alert"' in blocked.text


@pytest.mark.parametrize("status", [UserStatus.PENDING, UserStatus.DISABLED, UserStatus.REJECTED])
async def test_blocked_login_audit_records_reason(
    auth_env: AuthEnv, make_user, session_factory: SessionFactory, status: UserStatus
) -> None:
    """口令正确但状态不允许登录时，审计 detail 里记原因（状态枚举值），登录标识脱敏，不含口令与完整邮箱。"""
    user = await make_user(role=Role.USER, status=status)
    wrong = await post_login(auth_env.client, user.email, new_plain())
    right = await post_login(auth_env.client, user.email, user.password)
    assert wrong.status_code == 401 and right.status_code == 403
    failures = [log for log in await audit_actions(session_factory) if log.action == AuditAction.LOGIN_FAILURE]
    assert [log.detail.get("reason") for log in failures] == [None, status.value]
    for log in failures:
        assert log.target_user_id == user.id
        assert "***" in log.detail["identifier"]
        assert user.email not in str(log.detail) and user.password not in str(log.detail)


async def test_unknown_account_and_wrong_password_look_the_same(
    auth_env: AuthEnv, make_user, session_factory: SessionFactory
) -> None:
    user = await make_user(role=Role.USER)
    wrong = await post_login(auth_env.client, user.username, new_plain())
    unknown = await post_login(auth_env.client, f"ghost_{secrets.token_hex(4)}", new_plain())
    assert wrong.status_code == unknown.status_code == 401
    assert INVALID_LOGIN_TEXT in wrong.text
    assert INVALID_LOGIN_TEXT in unknown.text
    failures = [log for log in await audit_actions(session_factory) if log.action == AuditAction.LOGIN_FAILURE]
    assert len(failures) == 2
    assert all("***" in log.detail["identifier"] for log in failures)
    assert all(user.username not in str(log.detail) for log in failures)


async def test_login_locks_by_ip(auth_env: AuthEnv, make_user) -> None:
    user = await make_user(role=Role.USER)
    for _ in range(LOGIN_MAX_FAILURES):
        response = await post_login(auth_env.client, f"ghost_{secrets.token_hex(4)}", new_plain())
        assert response.status_code == 401
    locked = await post_login(auth_env.client, user.username, user.password)
    assert locked.status_code == 429


async def test_attacker_ip_cannot_lock_out_the_account_owner(auth_env: AuthEnv, make_user) -> None:
    """R 审阅 L3：别人从一个来源对你的用户名、邮箱各错若干次，只锁住他那个来源，你从自己的来源照常登录。"""
    user = await make_user(role=Role.USER)
    async with client_for(auth_env, "198.51.100.7") as attacker:
        for identifier in (user.username, user.email):
            for _ in range(LOGIN_MAX_FAILURES):
                await post_login(attacker, identifier, new_plain())
        # 用户名与邮箱共用一份按账号的计数：换另一种写法也已被锁
        assert (await post_login(attacker, user.email, user.password)).status_code == 429
    async with client_for(auth_env, "198.51.100.200") as owner_device:
        response = await post_login(owner_device, user.username, user.password)
        assert response.status_code == 303


async def test_login_locks_by_account_across_many_ips(auth_env: AuthEnv, make_user, monkeypatch) -> None:
    """不分来源的按账号阈值仍在，挡分布式猜口令（阈值调小以便测试）。"""
    global_limit = 3
    monkeypatch.setattr(auth_routes, "login_account_global_limiter", LoginRateLimiter(max_failures=global_limit))
    user = await make_user(role=Role.USER)
    for index in range(global_limit):
        async with client_for(auth_env, f"198.51.100.{index + 1}") as attacker:
            assert (await post_login(attacker, user.username, new_plain())).status_code == 401
    async with client_for(auth_env, "198.51.100.200") as owner_device:
        assert (await post_login(owner_device, user.username, user.password)).status_code == 429


async def test_old_style_cookie_is_rejected(auth_env: AuthEnv) -> None:
    auth_env.client.cookies.set(SESSION_COOKIE_NAME, "logged_in")
    response = await auth_env.client.get("/today")
    assert response.status_code == 303
    assert response.headers["location"] == "/login"


# ---------- TOTP 登录 ----------


async def test_totp_login_and_replay_is_rejected(auth_env: AuthEnv, make_user, session_factory: SessionFactory) -> None:
    user = await make_user(role=Role.USER, totp=True)
    first = await post_login(auth_env.client, user.username, user.password)
    assert first.status_code == 303
    assert first.headers["location"] == "/login/totp"
    assert (await auth_env.client.get("/account")).status_code == 303
    code = pyotp.TOTP(user.totp_seed).now()
    done = await post_totp(auth_env.client, code)
    assert done.status_code == 303
    assert done.headers["location"] == "/"
    assert (await auth_env.client.get("/account")).status_code == 200
    async with client_for(auth_env) as other:
        assert (await post_login(other, user.username, user.password)).status_code == 303
        replay = await post_totp(other, code)
        assert replay.status_code == 401
        assert (await other.get("/account")).status_code == 303
    actions = [log.action for log in await audit_actions(session_factory)]
    assert AuditAction.LOGIN_TOTP_FAILURE in actions


async def test_totp_page_offers_numeric_and_recovery_inputs(auth_env: AuthEnv, make_user) -> None:
    """验证码弹数字键盘；恢复码里有字母，另给一个普通键盘的输入框，没有脚本也能用。"""
    user = await make_user(role=Role.USER, totp=True)
    await post_login(auth_env.client, user.username, user.password)
    page = (await auth_env.client.get("/login/totp")).text
    assert page.count('action="/login/totp"') == 2
    assert re.findall(r'name="code"[^>]*inputmode="(\w+)"', page) == ["numeric", "text"]


async def test_totp_page_requires_pending_marker(auth_env: AuthEnv) -> None:
    response = await auth_env.client.get("/login/totp")
    assert response.status_code == 303
    assert response.headers["location"] == "/login"


async def test_pending_totp_is_bound_to_the_account(
    auth_env: AuthEnv, make_user, session_factory: SessionFactory
) -> None:
    """口令通过之后，同一个 id 换成了另一个账号：正确的验证码也不能登录，要从口令重来。"""
    user = await make_user(role=Role.USER, totp=True)
    await post_login(auth_env.client, user.username, user.password)
    csrf = await page_csrf(auth_env.client, "/login/totp")
    async with session_factory() as session:
        (await session.get(AppUser, user.id)).account_key = secrets.token_urlsafe(24)
        await session.commit()
    form = {"csrf_token": csrf, "code": pyotp.TOTP(user.totp_seed).now()}
    for _ in range(2):
        response = await auth_env.client.post("/login/totp", data=form)
        assert response.headers["location"] == "/login"
    assert (await auth_env.client.get("/account")).status_code == 303


async def test_totp_failures_are_rate_limited(auth_env: AuthEnv, make_user) -> None:
    user = await make_user(role=Role.USER, totp=True)
    assert (await post_login(auth_env.client, user.username, user.password)).status_code == 303
    wrong = wrong_totp_code(user.totp_seed)
    for _ in range(TOTP_ACCOUNT_MAX_PER_HOUR):
        response = await post_totp(auth_env.client, wrong)
        assert response.status_code == 401
    limited = await post_totp(auth_env.client, pyotp.TOTP(user.totp_seed).now())
    assert limited.status_code == 429


# ---------- 登出 ----------


async def test_logout_invalidates_every_copy_of_the_cookie(
    auth_env: AuthEnv, make_user, session_factory: SessionFactory
) -> None:
    user = await make_user(role=Role.USER)
    csrf = await login_as(auth_env.client, user)
    stolen = auth_env.client.cookies.get(SESSION_COOKIE_NAME)
    response = await auth_env.client.post("/logout", data={"csrf_token": csrf})
    assert response.status_code == 303
    async with client_for(auth_env) as other:
        other.cookies.set(SESSION_COOKIE_NAME, stolen)
        assert (await other.get("/account")).status_code == 303
    actions = [log.action for log in await audit_actions(session_factory)]
    assert AuditAction.LOGOUT in actions


async def test_disabling_user_invalidates_cookie(auth_env: AuthEnv, make_user, session_factory: SessionFactory) -> None:
    user = await make_user(role=Role.USER)
    await login_as(auth_env.client, user)
    assert (await auth_env.client.get("/account")).status_code == 200
    async with session_factory() as session:
        changed = await user_dao.change_status(
            session, user.id, from_statuses=[UserStatus.ACTIVE], to_status=UserStatus.DISABLED, now=now_millis()
        )
        await session.commit()
    assert changed
    assert (await auth_env.client.get("/account")).status_code == 303


# ---------- 找回与重置 ----------


async def test_forgot_password_same_answer_whether_or_not_account_exists(auth_env: AuthEnv, make_user) -> None:
    user = await make_user(role=Role.USER)
    csrf = await page_csrf(auth_env.client, "/forgot-password")
    known = await auth_env.client.post("/forgot-password", data={"csrf_token": csrf, "identifier": user.email})
    unknown = await auth_env.client.post(
        "/forgot-password", data={"csrf_token": csrf, "identifier": f"ghost_{secrets.token_hex(4)}@example.test"}
    )
    assert known.status_code == unknown.status_code == 200
    assert FORGOT_DONE_TEXT in known.text
    assert known.text == unknown.text
    assert len(auth_env.mails) == 1
    assert auth_env.mails[0]["To"] == user.email


async def test_self_reset_flow(auth_env: AuthEnv, make_user, session_factory: SessionFactory) -> None:
    user = await make_user(role=Role.USER)
    async with client_for(auth_env) as other_device:
        await login_as(other_device, user)
        csrf = await page_csrf(auth_env.client, "/forgot-password")
        await auth_env.client.post("/forgot-password", data={"csrf_token": csrf, "identifier": user.username})
        token = mail_token(auth_env.mails[-1])
        page = await auth_env.client.get(f"/reset-password?token={token}")
        assert page.status_code == 200
        fresh = new_plain()
        csrf = await page_csrf(auth_env.client, f"/reset-password?token={token}")
        data = {"csrf_token": csrf, "token": token, "password": fresh, "password_confirm": fresh}
        done = await auth_env.client.post("/reset-password", data=data)
        assert done.status_code == 303
        assert done.headers["location"] == "/login?notice=reset"
        assert (await other_device.get("/account")).status_code == 303
    reused = await auth_env.client.post(
        "/reset-password", data={**data, "csrf_token": await page_csrf(auth_env.client)}
    )
    assert reused.status_code == 400
    assert (await post_login(auth_env.client, user.username, user.password)).status_code == 401
    async with client_for(auth_env, "203.0.113.9") as fresh_client:
        assert (await post_login(fresh_client, user.username, fresh)).status_code == 303
    resets = [log for log in await audit_actions(session_factory) if log.action == AuditAction.PASSWORD_RESET]
    assert resets[-1].detail == {"purpose": AuthTokenPurpose.PASSWORD_RESET.value}


async def test_admin_reset_token_clears_must_change(
    auth_env: AuthEnv, make_user, session_factory: SessionFactory
) -> None:
    user = await make_user(role=Role.USER, must_change_password=True)
    plain_token = secrets.token_urlsafe(SECRET_BYTES)
    now = now_millis()
    async with session_factory() as session:
        for purpose in (AuthTokenPurpose.ADMIN_RESET, AuthTokenPurpose.PASSWORD_RESET):
            digest = token_digest(plain_token if purpose == AuthTokenPurpose.ADMIN_RESET else new_plain())
            session.add(
                AuthToken(
                    user_id=user.id,
                    purpose=purpose,
                    token_hash=digest,
                    expires_at=now + AUTH_TOKEN_TTL_MILLIS[purpose],
                    gmt_create=now,
                )
            )
        await session.commit()
    before = (await get_user(session_factory, user.id)).session_version
    fresh = new_plain()
    csrf = await page_csrf(auth_env.client, f"/reset-password?token={plain_token}")
    data = {"csrf_token": csrf, "token": plain_token, "password": fresh, "password_confirm": fresh}
    assert (await auth_env.client.post("/reset-password", data=data)).status_code == 303
    row = await get_user(session_factory, user.id)
    assert not row.must_change_password
    assert row.session_version == before + 1
    async with session_factory() as session:
        unused = await session.scalar(
            select(func.count()).select_from(AuthToken).where(AuthToken.user_id == user.id, AuthToken.used_at.is_(None))
        )
    assert unused == 0
    resets = [log for log in await audit_actions(session_factory) if log.action == AuditAction.PASSWORD_RESET]
    assert resets[-1].detail == {"purpose": AuthTokenPurpose.ADMIN_RESET.value}


async def test_reset_page_rejects_bad_token(auth_env: AuthEnv) -> None:
    bad_token = secrets.token_urlsafe(SECRET_BYTES)
    response = await auth_env.client.get(f"/reset-password?token={bad_token}")
    assert response.status_code == 400
    assert "链接无效" in response.text
    assert 'href="/forgot-password"' in response.text and "重新找回口令" in response.text
    csrf = await page_csrf(auth_env.client, "/forgot-password")
    fresh = new_plain()
    data = {"csrf_token": csrf, "token": bad_token, "password": fresh, "password_confirm": fresh}
    submitted = await auth_env.client.post("/reset-password", data=data)
    assert submitted.status_code == 400 and 'href="/forgot-password"' in submitted.text


async def test_forgot_rate_limits(auth_env: AuthEnv, make_user) -> None:
    user = await make_user(role=Role.USER)
    csrf = await page_csrf(auth_env.client, "/forgot-password")
    for _ in range(FORGOT_IP_MAX_PER_HOUR):
        response = await auth_env.client.post("/forgot-password", data={"csrf_token": csrf, "identifier": user.email})
        assert response.status_code == 200
    assert len(auth_env.mails) == FORGOT_ACCOUNT_MAX_PER_HOUR
    limited = await auth_env.client.post("/forgot-password", data={"csrf_token": csrf, "identifier": user.email})
    assert limited.status_code == 429


# ---------- 审批结果邮件（M 调用） ----------


async def test_review_result_mail(auth_env: AuthEnv, bare_env: AuthEnv, make_user) -> None:
    user = await make_user(role=Role.USER, status=UserStatus.PENDING)
    assert await auth_env.context.auth.send_review_result_mail(user.id, is_approved=True)
    assert await auth_env.context.auth.send_review_result_mail(user.id, is_approved=False)
    assert [mail["To"] for mail in auth_env.mails] == [user.email, user.email]
    assert PUBLIC_BASE_URL in auth_env.mails[0].get_content()
    assert not await bare_env.context.auth.send_review_result_mail(user.id, is_approved=True)
    assert not await auth_env.context.auth.send_review_result_mail(10_000_000, is_approved=True)


async def test_review_result_mail_swallows_send_failure(
    auth_env: AuthEnv, make_user, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = await make_user(role=Role.USER)

    async def broken(_config: mailer.SmtpConfig, _message: EmailMessage) -> None:
        raise mailer.MailError("smtp send failed: ConnectionRefusedError")

    monkeypatch.setattr(auth_env.context.auth, "_send", broken)
    assert not await auth_env.context.auth.send_review_result_mail(user.id, is_approved=True)


# ---------- 没配系统 SMTP ----------


async def test_without_system_smtp(bare_env: AuthEnv, session_factory: SessionFactory) -> None:
    invite = await make_invite(session_factory)
    form = registration_form(invite, new_plain())
    response = await post_register(bare_env.client, form)
    assert response.status_code == 200
    assert bare_env.mails == []
    async with session_factory() as session:
        user = await user_dao.get_by_username(session, form["username"])
    assert user is not None
    assert not user.is_email_verified
    forgot = await bare_env.client.get("/forgot-password")
    assert "联系管理员" in forgot.text


async def test_forgot_password_does_account_work_after_the_response(auth_env: AuthEnv, make_user) -> None:
    """R 审阅 L7：查账号、发令牌、写审计都在响应发出之后才做，响应耗时不随账号是否存在变化。"""
    user = await make_user(role=Role.USER)
    sent_flags: list[bool] = []
    response_done = [False]
    service = auth_env.context.auth
    original = service.request_password_reset

    async def recording(identifier: str, request=None):  # noqa: ANN001, ANN202 -- 测试替身，签名同被替换的方法
        sent_flags.append(response_done[0])
        return await original(identifier, request)

    async def app(scope, receive, send):  # noqa: ANN001, ANN202 -- ASGI 包装：记下响应正文何时发完
        async def tracking_send(message):  # noqa: ANN001, ANN202
            await send(message)
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                response_done[0] = True

        await auth_env.app(scope, receive, tracking_send)

    service.request_password_reset = recording
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=TEST_BASE_URL) as client:
            csrf = await page_csrf(client, "/forgot-password")
            response = await client.post("/forgot-password", data={"csrf_token": csrf, "identifier": user.email})
    finally:
        service.request_password_reset = original
    assert response.status_code == 200
    assert sent_flags == [True]
    assert len(auth_env.mails) == 1
