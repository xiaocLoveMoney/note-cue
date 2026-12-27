"""安全原语：口令哈希、令牌摘要、按用户加密、频控器、权限判断，以及会话的两道门与吊销。"""

import asyncio
import secrets
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

import httpx
import pytest
from fastapi import Depends, FastAPI, Request
from pydantic import ValidationError

from note_cue.api.app import create_app
from note_cue.api.security import (
    CooldownLimiter,
    CurrentUser,
    CurrentUserDep,
    LoginRateLimiter,
    ReauthLockedError,
    WindowRateLimiter,
    require_permission,
    run_with_reauth,
    secret_equals,
)
from note_cue.app_context import AppContext, build_context
from note_cue.clock import now_millis
from note_cue.config import Settings
from note_cue.consts.auth_consts import TOKEN_HASH_LENGTH, Permission, Role, UserStatus
from note_cue.consts.web_consts import ACCOUNT_PASSWORD_PATH, ACCOUNT_TOTP_PATH, LOGIN_PATH
from note_cue.dao import user_dao
from note_cue.dao.database import SessionFactory
from note_cue.manager.password_hasher import PasswordHasher, new_token, token_digest
from note_cue.manager.secret_box import SecretBox, SecretDecryptError
from note_cue.service.user_admin_service import ReauthFailedError
from tests.conftest import TEST_BASE_URL, MakeUser
from tests.fakes import FAST_ARGON2, SESSION_SECRET, TEST_SECRET_BYTES, ScriptedCompleter, login_as, make_settings
from tests.validation_support import (
    PROBE_API_PATH,
    assert_api_error_has_no_input,
    assert_long_password_is_not_echoed,
    probe_api,
)

HTTP_OK = 200
HTTP_SEE_OTHER = 303
HTTP_FORBIDDEN = 403
PROBE_PATH = "/__probe/me"
PROBE_ADMIN_PATH = "/__probe/admin"
PROBE_TOTP_SUBPATH = ACCOUNT_TOTP_PATH + "/enable"
FIRST_USER_ID = 1
SECOND_USER_ID = 2
SHORT_WINDOW_SECONDS = 3600
MAX_HITS = 2
SMALL_CAPACITY = 2


def _random_text() -> str:
    return secrets.token_urlsafe(TEST_SECRET_BYTES)


# ---------- 口令哈希与令牌 ----------


def test_password_hasher_roundtrip() -> None:
    hasher = PasswordHasher(FAST_ARGON2)
    plain = _random_text()
    stored = hasher.hash(plain)
    assert stored.startswith("$argon2id$") and plain not in stored
    assert hasher.verify(stored, plain)
    assert not hasher.verify(stored, _random_text())
    assert hasher.hash(plain) != stored


def test_password_hasher_rejects_empty_and_garbage_hashes() -> None:
    hasher = PasswordHasher(FAST_ARGON2)
    plain = _random_text()
    assert not hasher.verify("", plain)
    assert not hasher.verify("not-a-hash", plain)
    assert not hasher.needs_rehash("")
    assert not hasher.needs_rehash("not-a-hash")
    hasher.burn(plain)


def test_needs_rehash_when_parameters_change() -> None:
    weak = PasswordHasher(FAST_ARGON2).hash(_random_text())
    assert PasswordHasher().needs_rehash(weak)


async def test_async_variants() -> None:
    hasher = PasswordHasher(FAST_ARGON2)
    plain = _random_text()
    stored = await hasher.hash_async(plain)
    assert await hasher.verify_async(stored, plain)
    await hasher.burn_async(plain)


def test_token_digest_and_new_token() -> None:
    token = new_token(TEST_SECRET_BYTES)
    assert token != new_token(TEST_SECRET_BYTES)
    digest = token_digest(token)
    assert len(digest) == TOKEN_HASH_LENGTH and digest == token_digest(token)
    assert token not in digest


def test_secret_equals() -> None:
    value = _random_text()
    assert secret_equals(value, value)
    assert not secret_equals(value, _random_text())
    assert not secret_equals("", "")
    assert not secret_equals(value, "")


# ---------- 按用户加密 ----------


def test_secret_box_for_user_isolates_users() -> None:
    box = SecretBox(SESSION_SECRET)
    plain = _random_text()
    first = box.for_user(FIRST_USER_ID)
    cipher = first.encrypt(plain)
    assert plain not in cipher
    assert first.decrypt(cipher) == plain
    assert box.for_user(FIRST_USER_ID).decrypt(cipher) == plain
    with pytest.raises(SecretDecryptError):
        box.for_user(SECOND_USER_ID).decrypt(cipher)
    with pytest.raises(SecretDecryptError):
        box.decrypt(cipher)
    with pytest.raises(SecretDecryptError):
        SecretBox(_random_text()).for_user(FIRST_USER_ID).decrypt(cipher)
    assert SESSION_SECRET not in repr(first)


# ---------- 频控器 ----------


def test_login_rate_limiter_locks_and_resets() -> None:
    limiter = LoginRateLimiter(max_failures=MAX_HITS, lock_seconds=SHORT_WINDOW_SECONDS)
    for _ in range(MAX_HITS):
        assert not limiter.is_locked("ip")
        limiter.record_failure("ip")
    assert limiter.is_locked("ip")
    assert not limiter.is_locked("other")
    limiter.reset("ip")
    assert not limiter.is_locked("ip")


def test_window_rate_limiter() -> None:
    limiter = WindowRateLimiter(MAX_HITS, window_seconds=SHORT_WINDOW_SECONDS)
    assert limiter.try_acquire("k") and limiter.try_acquire("k")
    assert limiter.is_limited("k")
    assert not limiter.try_acquire("k")
    assert limiter.try_acquire("other")
    limiter.reset("k")
    assert limiter.try_acquire("k")


def test_window_rate_limiter_capacity_is_bounded() -> None:
    limiter = WindowRateLimiter(1, window_seconds=SHORT_WINDOW_SECONDS, capacity=SMALL_CAPACITY)
    for key in ("a", "b", "c"):
        assert limiter.try_acquire(key)
    # 最早的键被淘汰，重新计数
    assert limiter.try_acquire("a")


def test_cooldown_limiter_global_and_per_key() -> None:
    limiter = CooldownLimiter(SHORT_WINDOW_SECONDS)
    assert limiter.try_acquire()
    assert not limiter.try_acquire()
    assert limiter.try_acquire(str(FIRST_USER_ID))
    assert not limiter.try_acquire(str(FIRST_USER_ID))
    assert limiter.try_acquire(str(SECOND_USER_ID))


# ---------- CurrentUser ----------


def test_current_user_permissions_and_display_name() -> None:
    staff = CurrentUser(FIRST_USER_ID, "staff_a", "", Role.STAFF, True, False)
    assert staff.display_name == "staff_a"
    assert staff.can(Permission.USER_APPROVE) and staff.can("user.approve")
    assert not staff.can(Permission.AUDIT_VIEW)
    assert not staff.can("no.such.permission")
    assert not staff.is_owner
    owner = CurrentUser(SECOND_USER_ID, "boss", "老板", Role.OWNER, True, False)
    assert owner.display_name == "老板" and owner.is_owner
    assert all(owner.can(permission) for permission in Permission)


# ---------- 会话：两道门、吊销、权限依赖 ----------


@dataclass(slots=True)
class ProbeEnv:
    client: httpx.AsyncClient
    context: AppContext
    session_factory: SessionFactory


def _add_probe_routes(app: FastAPI) -> None:
    async def me(user: CurrentUserDep) -> dict[str, int]:
        return {"id": user.id}

    async def admin(user: Annotated[CurrentUser, Depends(require_permission(Permission.AUDIT_VIEW))]) -> dict:
        return {"id": user.id}

    app.add_api_route(PROBE_PATH, me)
    app.add_api_route(PROBE_TOTP_SUBPATH, me)
    app.add_api_route(PROBE_ADMIN_PATH, admin)
    app.add_api_route(PROBE_API_PATH, probe_api)


@pytest.fixture
async def probe(
    tmp_path: Path, database_url: str, session_factory: SessionFactory, owner_user
) -> AsyncIterator[ProbeEnv]:
    settings = make_settings(tmp_path, database_url=database_url)
    context = build_context(settings, completer=ScriptedCompleter(["{}"]), notifiers=[], operator_id=owner_user.id)
    app = create_app(context)
    _add_probe_routes(app)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=TEST_BASE_URL) as client:
            yield ProbeEnv(client, context, session_factory)
    finally:
        await context.close()


async def test_validation_errors_do_not_echo_the_input(probe: ProbeEnv) -> None:
    await assert_long_password_is_not_echoed(probe.client)
    await assert_api_error_has_no_input(probe.client)


async def test_anonymous_is_sent_to_login(probe: ProbeEnv) -> None:
    response = await probe.client.get(PROBE_PATH)
    assert response.status_code == HTTP_SEE_OTHER
    assert response.headers["location"] == LOGIN_PATH


async def test_active_user_passes(probe: ProbeEnv, make_user: MakeUser) -> None:
    user = await make_user()
    await login_as(probe.client, user)
    response = await probe.client.get(PROBE_PATH)
    assert response.status_code == HTTP_OK and response.json() == {"id": user.id}


async def test_must_change_password_gate(probe: ProbeEnv, make_user: MakeUser) -> None:
    user = await make_user(must_change_password=True)
    await login_as(probe.client, user)
    response = await probe.client.get(PROBE_PATH)
    assert response.status_code == HTTP_SEE_OTHER
    assert response.headers["location"] == ACCOUNT_PASSWORD_PATH


async def test_management_role_without_totp_gate(probe: ProbeEnv, make_user: MakeUser) -> None:
    staff = await make_user(role=Role.STAFF, totp=False)
    await login_as(probe.client, staff)
    response = await probe.client.get(PROBE_PATH)
    assert response.status_code == HTTP_SEE_OTHER
    assert response.headers["location"] == ACCOUNT_TOTP_PATH
    # 开 TOTP 的子路径放行
    allowed = await probe.client.get(PROBE_TOTP_SUBPATH)
    assert allowed.status_code == HTTP_OK


async def test_bumped_session_version_revokes_session(probe: ProbeEnv, make_user: MakeUser) -> None:
    user = await make_user()
    await login_as(probe.client, user)
    async with probe.session_factory() as session:
        assert await user_dao.bump_session_version(session, user.id, now_millis())
        await session.commit()
    response = await probe.client.get(PROBE_PATH)
    assert response.status_code == HTTP_SEE_OTHER
    assert response.headers["location"] == LOGIN_PATH


async def test_disabled_user_is_logged_out(probe: ProbeEnv, make_user: MakeUser) -> None:
    user = await make_user()
    await login_as(probe.client, user)
    async with probe.session_factory() as session:
        changed = await user_dao.change_status(
            session, user.id, from_statuses=(UserStatus.ACTIVE,), to_status=UserStatus.DISABLED, now=now_millis()
        )
        assert changed
        await session.commit()
    # 状态变更同时 bump 了会话版本；即使用新版本号种 Cookie，disabled 也进不来
    await login_as(probe.client, user)
    response = await probe.client.get(PROBE_PATH)
    assert response.status_code == HTTP_SEE_OTHER
    assert response.headers["location"] == LOGIN_PATH


async def test_require_permission(probe: ProbeEnv, make_user: MakeUser) -> None:
    staff = await make_user(role=Role.STAFF)
    await login_as(probe.client, staff)
    assert (await probe.client.get(PROBE_ADMIN_PATH)).status_code == HTTP_FORBIDDEN
    admin = await make_user(role=Role.ADMIN)
    await login_as(probe.client, admin)
    response = await probe.client.get(PROBE_ADMIN_PATH)
    assert response.status_code == HTTP_OK and response.json() == {"id": admin.id}


# ---------- 邮件链接用的对外根地址 ----------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("", ""),
        (" https://note.example.com/ ", "https://note.example.com"),
        ("http://a.example.com:8080/x/", "http://a.example.com:8080/x"),
    ],
)
def test_public_base_url_is_normalized(raw: str, expected: str) -> None:
    assert Settings(_env_file=None, public_base_url=raw).public_base_url == expected


@pytest.mark.parametrize(
    "raw",
    [
        "note.example.com",
        "ftp://note.example.com",
        "https://",
        "https://x.example.com/?a=1",
        "https://x.example.com:99999",
    ],
)
def test_public_base_url_rejects_invalid(raw: str) -> None:
    with pytest.raises(ValidationError, match="PUBLIC_BASE_URL"):
        Settings(_env_file=None, public_base_url=raw)


async def test_login_rate_limiter_checks_one_attempt_at_a_time() -> None:
    """验证期间要等数据库；同时提交很多次，也只能猜 ``MAX_HITS`` 次。"""
    limiter = LoginRateLimiter(max_failures=MAX_HITS)
    guesses: list[str] = []

    async def guess(client: str) -> None:
        async with limiter.exclusive(client):
            if limiter.is_locked(client):
                return
            await asyncio.sleep(0)
            guesses.append(client)
            limiter.record_failure(client)

    await asyncio.gather(*(guess(client) for client in ["a", "b"] * MAX_HITS * 2))
    assert (guesses.count("a"), guesses.count("b")) == (MAX_HITS, MAX_HITS)
    assert len(limiter._locks) == 0, "没人用的锁要回收"


# ---------- 二次验证的守卫 ----------


GUARD_USER = CurrentUser(FIRST_USER_ID, "someone", "", Role.OWNER, is_totp_enabled=False, must_change_password=False)


def _guard_request() -> Request:
    return Request({"type": "http", "client": ("192.0.2.1", 1), "headers": []})


async def _reject() -> None:
    raise ReauthFailedError("password")


async def _approve() -> str:
    return "done"


@pytest.fixture
def plain_client_ip(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("note_cue.api.security.client_ip", lambda _request: "192.0.2.1")


@pytest.mark.usefixtures("plain_client_ip")
async def test_reauth_guard_locks_and_resets() -> None:
    limiter = LoginRateLimiter(max_failures=MAX_HITS)
    request = _guard_request()
    with pytest.raises(ReauthFailedError):
        await run_with_reauth(limiter, request, GUARD_USER, _reject)
    assert await run_with_reauth(limiter, request, GUARD_USER, _approve) == "done"
    # 成功后从头计数
    for _ in range(MAX_HITS):
        with pytest.raises(ReauthFailedError):
            await run_with_reauth(limiter, request, GUARD_USER, _reject)
    calls: list[str] = []

    async def record() -> None:
        calls.append("ran")

    with pytest.raises(ReauthLockedError):
        await run_with_reauth(limiter, request, GUARD_USER, record)
    assert calls == []


@pytest.mark.usefixtures("plain_client_ip")
async def test_reauth_guard_resets_only_on_success() -> None:
    limiter = LoginRateLimiter(max_failures=MAX_HITS)
    request = _guard_request()
    key = str(GUARD_USER.id)

    async def crash() -> None:
        raise LookupError("not found")

    limiter.record_failure(key)
    assert await run_with_reauth(limiter, request, GUARD_USER, _approve, is_success=lambda _: False) == "done"
    with pytest.raises(LookupError):
        await run_with_reauth(limiter, request, GUARD_USER, crash)
    limiter.record_failure(key)
    assert limiter.is_locked(key)


@pytest.mark.usefixtures("plain_client_ip")
async def test_reauth_guard_is_serial() -> None:
    """同时提交很多次，也只能猜到上限那么多次。"""
    limiter = LoginRateLimiter(max_failures=MAX_HITS)
    request = _guard_request()
    attempts: list[int] = []

    async def slow_reject() -> None:
        attempts.append(1)
        await asyncio.sleep(0)
        raise ReauthFailedError("password")

    guesses = (run_with_reauth(limiter, request, GUARD_USER, slow_reject) for _ in range(MAX_HITS * 3))
    results = await asyncio.gather(*guesses, return_exceptions=True)
    assert len(attempts) == MAX_HITS
    assert sum(isinstance(item, ReauthLockedError) for item in results) == MAX_HITS * 2
