"""安全 / 平台加固：密钥随地址失效、会话吊销、请求体上限、日历 token、错误页、响应头、压缩、缓存、查询收敛。

多用户后设置按用户保存：这里以 owner 的身份读写（环境变量里的模型、Bark 只作 owner 的初始值；
``SMTP_*`` 只作系统 SMTP 的初始值，个人 SMTP 从空开始）。
"""

import json
import secrets
import time
from base64 import b64encode
from decimal import Decimal
from pathlib import Path

import httpx
import itsdangerous
import pytest
from sqlalchemy import event

from note_cue.api import calendar_routes, settings_routes
from note_cue.api.app import create_app
from note_cue.api.security import CooldownLimiter, LoginRateLimiter
from note_cue.app_context import MissingConfigError, build_context
from note_cue.consts.notify_consts import NotifyChannel, SmtpSecurity
from note_cue.consts.setting_consts import MAX_MAIL_TEMPLATE_LENGTH
from note_cue.consts.web_consts import (
    CALENDAR_MAX_FAILURES,
    MAX_REQUEST_BODY_BYTES,
    MIN_SECRET_LENGTH,
    SESSION_COOKIE_NAME,
)
from note_cue.dao.errors import DAOError
from note_cue.service.mail_template_service import (
    MailTemplateError,
    MailTemplateService,
    default_template,
    render_template,
    sample_context,
)
from note_cue.service.user_settings_service import (
    BarkSettingsUpdate,
    LlmSettingsUpdate,
    SecretReentryRequiredError,
    SecretUpdate,
    SmtpSettingsUpdate,
)
from tests.fakes import ScriptedCompleter
from tests.test_notify_service import RecordingNotifier
from tests.test_web import CALENDAR_TOKEN, SECRET_BYTES, SESSION_SECRET, _csrf, _login, _settings, ensure_owner

ENV_LLM_CREDENTIAL = secrets.token_urlsafe(SECRET_BYTES)
ENV_BARK_CREDENTIAL = secrets.token_urlsafe(SECRET_BYTES)
ENV_SMTP_AUTH = secrets.token_urlsafe(SECRET_BYTES)
FRESH_VALUE = secrets.token_urlsafe(SECRET_BYTES)
REENTER_TEXT = "地址变了，请重新填写密钥"
ENV_LLM_URL = "https://llm.example.com/v1"
ENV_BARK_URL = "https://bark.example.com"
ENV_SMTP_HOST = "smtp.example.com"
ENV_SMTP_PORT = 465
SMTP_USER = "sender@example.com"
OTHER_URL = "http://127.0.0.1:18099/v1"
SAME_ORIGIN_OTHER_PATH = "https://llm.example.com/v2"
ENV_OVERRIDES = {
    "deepseek_api_key": ENV_LLM_CREDENTIAL,
    "deepseek_base_url": ENV_LLM_URL,
    "bark_key": ENV_BARK_CREDENTIAL,
    "bark_server": ENV_BARK_URL,
    "smtp_host": ENV_SMTP_HOST,
    "smtp_port": ENV_SMTP_PORT,
    "smtp_user": SMTP_USER,
    "smtp_password": ENV_SMTP_AUTH,
}
TEMPLATE_CHAR = "中"
SLOW_TEMPLATE = "{% for a in range(100000) %}{% for b in range(100000) %}{% endfor %}{% endfor %}"
HUGE_STRING_TEMPLATE = "{{ 'a' * 200000000 }}"
HUGE_WIDTH_TEMPLATE = "{{ 'a'.ljust(200000000) }}"
HUGE_FILTER_TEMPLATE = "{{ 'a' | center(200000000) }}"
HUGE_OUTPUT_TEMPLATE = "{% for a in range(100000) %}{% for b in range(1000) %}xxxxxxxxxx{% endfor %}{% endfor %}"
RENDER_BUDGET_SECONDS = 5
TOO_MANY_REQUESTS = 429
GZIP = "gzip"
OWNERLESS_USER_ID = 1
"""只测模板渲染、不读库时传给 ``MailTemplateService.render`` 的用户 id（提供者不看它）。"""


@pytest.fixture
async def board(tmp_path: Path, database_url: str, session_factory, monkeypatch: pytest.MonkeyPatch):
    """以 owner 登录的看板客户端；环境变量里预置了三个渠道的地址和密钥。未处理异常不抛给测试，返回 500 页面。"""
    for name in ("test_mail_limiter", "test_bark_limiter", "test_llm_limiter"):
        monkeypatch.setattr(settings_routes, name, CooldownLimiter(60))
    monkeypatch.setattr(calendar_routes, "calendar_limiter", LoginRateLimiter(max_failures=CALENDAR_MAX_FAILURES))
    settings = _settings(tmp_path, database_url=database_url, **ENV_OVERRIDES)
    owner_id = await ensure_owner(session_factory, settings)
    context = build_context(
        settings,
        completer=ScriptedCompleter(["{}"]),
        notifiers=[RecordingNotifier(channel=NotifyChannel.EMAIL)],
        operator_id=owner_id,
    )
    transport = httpx.ASGITransport(app=create_app(context), raise_app_exceptions=False)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            await _login(client)
            yield client, context
    finally:
        await context.close()


async def _save_personal_smtp(context) -> None:
    """给 owner 存一份个人 SMTP（环境变量里的 ``SMTP_*`` 只是系统 SMTP，个人 SMTP 从空开始）。"""
    update = SmtpSettingsUpdate(ENV_SMTP_HOST, ENV_SMTP_PORT, SmtpSecurity.SSL, SMTP_USER, SecretUpdate(ENV_SMTP_AUTH))
    await context.user_settings.update_smtp_settings(context.operator_id, update)


# ---------- S-1：只改地址不能带走已保存的密钥 ----------


async def test_llm_url_change_requires_secret(board) -> None:
    _, context = board
    service, owner_id = context.user_settings, context.operator_id
    with pytest.raises(SecretReentryRequiredError):
        await service.update_llm_settings(owner_id, LlmSettingsUpdate(OTHER_URL, "m", Decimal("1"), SecretUpdate()))
    assert (await service.get_llm_config(owner_id)).base_url == ENV_LLM_URL

    # 同源换路径不算换地址；回环地址配新密钥可以保存（owner 自部署场景）
    same_origin = LlmSettingsUpdate(SAME_ORIGIN_OTHER_PATH, "m", Decimal("1"), SecretUpdate())
    await service.update_llm_settings(owner_id, same_origin)
    fresh = LlmSettingsUpdate(OTHER_URL, "m", Decimal("1"), SecretUpdate(FRESH_VALUE))
    await service.update_llm_settings(owner_id, fresh)
    config = await service.get_llm_config(owner_id)
    assert (config.base_url, config.api_key) == (OTHER_URL, FRESH_VALUE)
    # 清除密钥的同时换地址也可以
    await service.update_llm_settings(
        owner_id, LlmSettingsUpdate(ENV_LLM_URL, "m", Decimal("1"), SecretUpdate(should_clear=True))
    )
    assert (await service.get_llm_config(owner_id)).api_key == ""


async def test_bark_server_change_requires_key(board) -> None:
    _, context = board
    service, owner_id = context.user_settings, context.operator_id
    with pytest.raises(SecretReentryRequiredError):
        await service.update_bark_settings(owner_id, BarkSettingsUpdate(OTHER_URL, SecretUpdate()))
    assert (await service.get_bark_config(owner_id)).server == ENV_BARK_URL
    await service.update_bark_settings(owner_id, BarkSettingsUpdate(OTHER_URL, SecretUpdate(FRESH_VALUE)))
    assert (await service.get_bark_config(owner_id)).device_key == FRESH_VALUE


@pytest.mark.parametrize(
    ("host", "port", "security"),
    [
        ("127.0.0.1", ENV_SMTP_PORT, SmtpSecurity.SSL),
        (ENV_SMTP_HOST, ENV_SMTP_PORT + 1, SmtpSecurity.SSL),
        (ENV_SMTP_HOST, ENV_SMTP_PORT, SmtpSecurity.PLAIN),
    ],
)
async def test_smtp_endpoint_change_requires_password(board, host: str, port: int, security: SmtpSecurity) -> None:
    _, context = board
    service, owner_id = context.user_settings, context.operator_id
    await _save_personal_smtp(context)
    with pytest.raises(SecretReentryRequiredError):
        await service.update_smtp_settings(
            owner_id, SmtpSettingsUpdate(host, port, security, SMTP_USER, SecretUpdate())
        )
    assert (await service.get_smtp_config(owner_id)).host == ENV_SMTP_HOST
    await service.update_smtp_settings(
        owner_id, SmtpSettingsUpdate(host, port, security, SMTP_USER, SecretUpdate(FRESH_VALUE))
    )
    assert (await service.get_smtp_config(owner_id)).password == FRESH_VALUE


async def test_smtp_user_change_keeps_password(board) -> None:
    _, context = board
    await _save_personal_smtp(context)
    update = SmtpSettingsUpdate(ENV_SMTP_HOST, ENV_SMTP_PORT, SmtpSecurity.SSL, "other@example.com", SecretUpdate())
    await context.user_settings.update_smtp_settings(context.operator_id, update)
    assert (await context.user_settings.get_smtp_config(context.operator_id)).password == ENV_SMTP_AUTH


async def test_settings_page_asks_to_reenter_secret(board) -> None:
    client, context = board
    await _save_personal_smtp(context)
    token = await _csrf(client, "/settings?tab=llm")
    response = await client.post(
        "/settings/llm",
        data={"csrf_token": token, "base_url": OTHER_URL, "model": "m", "daily_budget_usd": "1"},
    )
    assert response.status_code == 400
    assert REENTER_TEXT in response.text
    bark = await client.post("/settings/bark", data={"csrf_token": token, "bark_server": OTHER_URL})
    assert bark.status_code == 400 and REENTER_TEXT in bark.text
    smtp = await client.post(
        "/settings/smtp",
        data={"csrf_token": token, "smtp_host": "127.0.0.1", "smtp_port": "465", "smtp_security": "ssl"},
    )
    assert smtp.status_code == 400 and REENTER_TEXT in smtp.text
    assert (await context.user_settings.get_llm_config(context.operator_id)).base_url == ENV_LLM_URL


# ---------- S-2：登出后旧 Cookie 失效 ----------


async def test_logout_revokes_old_cookie(board) -> None:
    client, _ = board
    old_cookie = client.cookies[SESSION_COOKIE_NAME]
    token = await _csrf(client, "/settings")
    assert (await client.post("/logout", data={"csrf_token": token})).headers["location"] == "/login"
    client.cookies.clear()
    client.cookies.set(SESSION_COOKIE_NAME, old_cookie)
    response = await client.get("/today")
    assert response.status_code == 303 and response.headers["location"] == "/login"
    # 重新登录后照常可用
    client.cookies.clear()
    await _login(client)
    assert (await client.get("/today")).status_code == 200


async def test_cookie_from_before_upgrade_goes_to_login(board) -> None:
    client, _ = board
    payload = {"logged_in": True, "csrf_token": secrets.token_urlsafe(SECRET_BYTES)}
    legacy = itsdangerous.TimestampSigner(SESSION_SECRET).sign(b64encode(json.dumps(payload).encode("utf-8")))
    client.cookies.clear()
    client.cookies.set(SESSION_COOKIE_NAME, legacy.decode("utf-8"))
    response = await client.get("/today")
    assert response.status_code == 303 and response.headers["location"] == "/login"
    assert (await client.get("/login")).status_code == 200


# ---------- S-3：请求体上限 ----------


async def test_oversized_body_is_rejected(board) -> None:
    client, _ = board
    client.cookies.clear()
    body = b"password=" + b"a" * (MAX_REQUEST_BODY_BYTES + 1)
    response = await client.post("/login", content=body, headers={"Content-Type": "application/x-www-form-urlencoded"})
    assert response.status_code == 413
    assert "Content-Security-Policy" in response.headers


async def test_chunked_oversized_body_is_rejected(board) -> None:
    client, _ = board
    chunk = b"a" * MIN_SECRET_LENGTH

    async def chunks():
        yield b"password="
        for _ in range(MAX_REQUEST_BODY_BYTES // len(chunk) + 1):
            yield chunk

    response = await client.post(
        "/login", content=chunks(), headers={"Content-Type": "application/x-www-form-urlencoded"}
    )
    assert response.status_code == 413


async def test_longest_mail_template_still_fits(board) -> None:
    client, _ = board
    token = await _csrf(client, "/settings?tab=mail")
    template = TEMPLATE_CHAR * MAX_MAIL_TEMPLATE_LENGTH
    response = await client.post("/settings/mail/template", data={"csrf_token": token, "template": template})
    assert response.status_code == 303


# ---------- S-4：日历 token ----------


def test_short_calendar_token_rejected(tmp_path: Path) -> None:
    short = secrets.token_urlsafe(SECRET_BYTES)[: MIN_SECRET_LENGTH - 1]
    context = build_context(_settings(tmp_path, calendar_token=short), completer=ScriptedCompleter([]), notifiers=[])
    with pytest.raises(MissingConfigError):
        create_app(context)
    empty = build_context(_settings(tmp_path, calendar_token=""), completer=ScriptedCompleter([]), notifiers=[])
    create_app(empty)


async def test_calendar_feed_locks_after_failures(board) -> None:
    client, _ = board
    client.cookies.clear()
    assert (await client.get(f"/calendar/{CALENDAR_TOKEN}.ics")).status_code == 200
    for _ in range(CALENDAR_MAX_FAILURES):
        wrong = secrets.token_urlsafe(SECRET_BYTES)
        assert (await client.get(f"/calendar/{wrong}.ics")).status_code == 404
    assert (await client.get(f"/calendar/{CALENDAR_TOKEN}.ics")).status_code == TOO_MANY_REQUESTS


# ---------- S-5 / C-15：未处理异常 ----------


async def test_unhandled_error_renders_friendly_page(board, monkeypatch: pytest.MonkeyPatch, caplog) -> None:
    client, context = board

    async def broken(*_args: object) -> None:
        raise DAOError(f"boom {CALENDAR_TOKEN}")

    monkeypatch.setattr(context.dashboard, "list_groups", broken)
    response = await client.get("/groups")
    assert response.status_code == 500
    assert "出错了" in response.text
    assert "Content-Security-Policy" in response.headers
    assert response.headers["X-Frame-Options"] == "DENY"
    assert response.headers["Cache-Control"] == "no-store"
    assert "Permissions-Policy" in response.headers
    assert "DAOError" in caplog.text and CALENDAR_TOKEN not in caplog.text


# ---------- S-7 / S-10：响应头 ----------


async def test_html_is_not_cached_and_has_permissions_policy(board) -> None:
    client, _ = board
    page = await client.get("/today")
    assert page.headers["Cache-Control"] == "no-store"
    assert "camera=()" in page.headers["Permissions-Policy"]
    assert "Strict-Transport-Security" not in page.headers
    static = await client.get("/static/app.js")
    assert static.headers["Cache-Control"] != "no-store"


async def test_hsts_only_when_https_only(tmp_path: Path, database_url: str, session_factory) -> None:
    settings = _settings(tmp_path, database_url=database_url, web_https_only=True)
    context = build_context(settings, completer=ScriptedCompleter([]), notifiers=[])
    transport = httpx.ASGITransport(app=create_app(context))
    async with httpx.AsyncClient(transport=transport, base_url="https://testserver") as client:
        response = await client.get("/login")
    await context.close()
    assert response.headers["Strict-Transport-Security"].startswith("max-age=")


# ---------- P-1 / P-5：压缩与静态缓存 ----------


async def test_responses_are_gzipped(board) -> None:
    client, _ = board
    for path in ("/today", "/static/css/components.css", f"/calendar/{CALENDAR_TOKEN}.ics"):
        response = await client.get(path, headers={"Accept-Encoding": GZIP})
        assert response.status_code == 200, path
        assert response.headers.get("Content-Encoding") == GZIP, path
        assert "Content-Security-Policy" in response.headers, path


async def test_static_assets_are_cacheable_and_revalidate(board) -> None:
    client, _ = board
    response = await client.get("/static/app.js")
    assert "max-age=" in response.headers["Cache-Control"]
    etag = response.headers["ETag"]
    again = await client.get("/static/app.js", headers={"If-None-Match": etag})
    assert again.status_code == 304
    assert "max-age=" in again.headers["Cache-Control"]


# ---------- P-4：设置读取收敛 ----------


def _record_setting_queries(context) -> list[str]:
    """记录读个人设置表的语句（看板页面读的都是当前用户的个人设置）。"""
    statements: list[str] = []

    def on_execute(_conn, _cursor, statement, _params, _context, _many) -> None:
        if "FROM user_setting" in statement:
            statements.append(statement)

    event.listen(context.engine.sync_engine, "before_cursor_execute", on_execute)
    return statements


@pytest.mark.parametrize(
    ("path", "expected_queries"),
    # 群分级页另有一次：管理员给的配额覆盖值由 QuotaService 单独读，不混进用户自己能改的设置
    [("/groups", 2), ("/settings?tab=mail", 1), ("/today", 1)],
)
async def test_settings_read_once_and_only_needed_keys(board, path: str, expected_queries: int) -> None:
    client, context = board
    statements = _record_setting_queries(context)
    assert (await client.get(path)).status_code == 200
    assert len(statements) == expected_queries, statements
    assert all(" IN " in statement.upper() for statement in statements)


# ---------- S-8 / P-8：邮件模板沙箱 ----------


@pytest.mark.parametrize(
    "source", [HUGE_STRING_TEMPLATE, HUGE_WIDTH_TEMPLATE, HUGE_FILTER_TEMPLATE, HUGE_OUTPUT_TEMPLATE]
)
def test_template_output_is_bounded(source: str) -> None:
    started = time.monotonic()
    with pytest.raises(MailTemplateError):
        render_template(source, {})
    assert time.monotonic() - started < RENDER_BUDGET_SECONDS


async def test_slow_template_times_out_and_falls_back(tmp_path: Path) -> None:
    started = time.monotonic()
    with pytest.raises(MailTemplateError):
        await MailTemplateService().render_source(OWNERLESS_USER_ID, SLOW_TEMPLATE, {})

    async def provider(_user_id: int) -> str:
        return SLOW_TEMPLATE

    context = sample_context(_settings(tmp_path).tz)
    html = await MailTemplateService(provider).render(OWNERLESS_USER_ID, context)
    assert html == render_template(default_template(), context)
    assert time.monotonic() - started < 2 * RENDER_BUDGET_SECONDS
