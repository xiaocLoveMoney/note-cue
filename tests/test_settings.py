"""按用户的设置：密钥按用户加密、环境变量只对 owner 生效、个人 SMTP 覆盖系统 SMTP、出站地址校验、
出口代理脱敏、日历订阅 token 重置、设置页不回显密钥、输入校验与 CSRF。"""

import html
import logging
import re
import secrets
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from note_cue import app_context
from note_cue.api import settings_routes
from note_cue.api.app import create_app
from note_cue.api.security import CooldownLimiter
from note_cue.app_context import AppContext, build_context
from note_cue.config import Settings
from note_cue.consts.auth_consts import Role
from note_cue.consts.egress_consts import EGRESS_DENY_MESSAGES, INVALID_PROXY_MESSAGE, EgressDenyReason
from note_cue.consts.llm_consts import DEFAULT_LLM_BASE_URL
from note_cue.consts.notify_consts import DEFAULT_BARK_SERVER, NotifyChannel, SmtpSecurity
from note_cue.consts.setting_consts import SecretSource, UserSettingKey
from note_cue.consts.web_consts import SettingsTab
from note_cue.dao import user_dao
from note_cue.dao.database import SessionFactory
from note_cue.manager.egress import EgressDeniedError, EgressPolicy, InvalidProxyError, UserHttpClients
from note_cue.manager.llm_client import LlmConfig
from note_cue.manager.password_hasher import token_digest
from note_cue.manager.secret_box import SecretBox, SecretDecryptError
from note_cue.model.orm import UserSetting
from note_cue.service.system_settings_service import SystemSettingsService
from note_cue.service.user_settings_service import (
    BarkSettingsUpdate,
    LlmSettingsUpdate,
    SecretUpdate,
    SmtpSettingsUpdate,
    UserSettingsService,
)
from tests.fakes import TEST_SECRET_BYTES, ScriptedCompleter, TestUser, login_as, make_settings
from tests.test_notify_service import RecordingNotifier

ENV_KEY = secrets.token_urlsafe(TEST_SECRET_BYTES)
ENV_BARK_KEY = secrets.token_urlsafe(TEST_SECRET_BYTES)
DASHBOARD_KEY = secrets.token_urlsafe(TEST_SECRET_BYTES)
SMTP_CODE = secrets.token_urlsafe(TEST_SECRET_BYTES)
SYSTEM_SMTP_CODE = secrets.token_urlsafe(TEST_SECRET_BYTES)
PROXY_WORD = secrets.token_hex(TEST_SECRET_BYTES)
"""代理口令只用十六进制字符，拼进 URL 不需要转义。"""
MASTER_MATERIAL = secrets.token_urlsafe(TEST_SECRET_BYTES)
OTHER_MASTER_MATERIAL = secrets.token_urlsafe(TEST_SECRET_BYTES)

PUBLIC_IP = "93.184.216.34"
INTERNAL_HOST = "intranet.example.com"
"""假解析器把它解析到内网地址：测试「域名解析到内网被拒」。"""
INTERNAL_IP = "10.20.30.40"
PUBLIC_LLM_URL = "https://llm.example.com/v1"
PUBLIC_BARK_URL = "https://bark.example.com"
PUBLIC_SMTP_HOST = "smtp.example.com"
SYSTEM_SMTP_HOST = "smtp.system.example.com"
PROXY_HOST = "proxy.example.com"
PROXY_PORT = 1080
PROXY_MASKED = f"socks5://{PROXY_HOST}:{PROXY_PORT}"
SMTP_SSL_PORT = 465
COOLDOWN_SECONDS = 60
HTTP_OK = 200
HTTP_NO_CONTENT = 204
HTTP_SEE_OTHER = 303
HTTP_BAD_REQUEST = 400
TOKEN_IN_URL_PATTERN = re.compile(r"/calendar/([A-Za-z0-9_-]+)\.ics")


async def fake_resolver(host: str, port: int) -> list[str]:
    """``INTERNAL_HOST`` 解析到内网，其他域名解析到公网地址；不发真实 DNS 请求。"""
    return [INTERNAL_IP] if host == INTERNAL_HOST else [PUBLIC_IP]


def _proxy_url(host: str = PROXY_HOST) -> str:
    return f"socks5://member:{PROXY_WORD}@{host}:{PROXY_PORT}"


def _env(**overrides: Any) -> Settings:
    values: dict[str, Any] = {"deepseek_api_key": ENV_KEY, "bark_key": ENV_BARK_KEY, "mail_to": "owner@example.com"}
    return Settings(_env_file=None, **{**values, **overrides})


def _service(
    session_factory: SessionFactory, master: str = MASTER_MATERIAL, **env_overrides: Any
) -> UserSettingsService:
    env = _env(**env_overrides)
    box = SecretBox(master)
    system = SystemSettingsService(session_factory, env, box)
    return UserSettingsService(session_factory, env, box, system, EgressPolicy(resolver=fake_resolver))


def _llm(base_url: str = PUBLIC_LLM_URL, key: SecretUpdate | None = None) -> LlmSettingsUpdate:
    return LlmSettingsUpdate(base_url, "model-x", Decimal("2.5"), key or SecretUpdate())


def _smtp(host: str = PUBLIC_SMTP_HOST, code: SecretUpdate | None = None) -> SmtpSettingsUpdate:
    return SmtpSettingsUpdate(host, SMTP_SSL_PORT, SmtpSecurity.SSL, "me@example.com", code or SecretUpdate())


async def _stored_value(session_factory: SessionFactory, user_id: int, key: UserSettingKey) -> str | None:
    async with session_factory() as session:
        statement = select(UserSetting.value).where(UserSetting.user_id == user_id, UserSetting.key == key)
        return await session.scalar(statement)


# ---------------- 服务层 ----------------


def test_secret_box_round_trip_and_key_change() -> None:
    token = SecretBox(MASTER_MATERIAL).encrypt(DASHBOARD_KEY)
    assert DASHBOARD_KEY not in token
    assert SecretBox(MASTER_MATERIAL).decrypt(token) == DASHBOARD_KEY
    with pytest.raises(SecretDecryptError):
        SecretBox(OTHER_MASTER_MATERIAL).decrypt(token)


async def test_owner_secrets_encrypted_per_user_and_override_env(session_factory, owner_user: TestUser) -> None:
    service = _service(session_factory)
    owner_id = owner_user.id
    assert (await service.get_llm_config(owner_id)).api_key == ENV_KEY
    assert (await service.overview(owner_id)).llm_api_key_source == SecretSource.ENV

    await service.update_llm_settings(owner_id, _llm(key=SecretUpdate(DASHBOARD_KEY)))
    config = await service.get_llm_config(owner_id)
    assert config == LlmConfig(DASHBOARD_KEY, PUBLIC_LLM_URL, "model-x")
    assert DASHBOARD_KEY not in repr(config)
    assert await service.get_daily_budget(owner_id) == Decimal("2.5")
    stored = await _stored_value(session_factory, owner_id, UserSettingKey.LLM_KEY)
    assert stored and DASHBOARD_KEY not in stored
    assert SecretBox(MASTER_MATERIAL).for_user(owner_id).decrypt(stored) == DASHBOARD_KEY

    # 留空保持不变；勾选清除后不再回退到环境变量
    await service.update_llm_settings(owner_id, _llm())
    assert (await service.get_llm_config(owner_id)).api_key == DASHBOARD_KEY
    await service.update_llm_settings(owner_id, _llm(key=SecretUpdate(should_clear=True)))
    assert (await service.get_llm_config(owner_id)).api_key == ""
    assert (await service.overview(owner_id)).llm_api_key_source == SecretSource.UNSET


async def test_secret_of_user_a_cannot_be_decrypted_with_user_b_box(session_factory, make_user) -> None:
    service = _service(session_factory)
    alice, bob = await make_user(), await make_user()
    await service.update_llm_settings(alice.id, _llm(key=SecretUpdate(DASHBOARD_KEY)))
    stored = await _stored_value(session_factory, alice.id, UserSettingKey.LLM_KEY)
    assert stored is not None
    box = SecretBox(MASTER_MATERIAL)
    assert box.for_user(alice.id).decrypt(stored) == DASHBOARD_KEY
    with pytest.raises(SecretDecryptError):
        box.for_user(bob.id).decrypt(stored)
    with pytest.raises(SecretDecryptError):
        box.decrypt(stored)
    # Bob 自己的设置不受 Alice 影响
    assert (await service.get_llm_config(bob.id)).api_key == ""


async def test_non_owner_never_sees_env_personal_settings(session_factory, owner_user: TestUser, make_user) -> None:
    service = _service(session_factory)
    member = await make_user(role=Role.ADMIN)
    llm = await service.get_llm_config(member.id)
    assert llm.api_key == "" and llm.base_url == DEFAULT_LLM_BASE_URL
    assert await service.get_bark_config(member.id) is None
    assert (await service.get_mail_settings(member.id)).mail_to == ""
    assert await service.current_recipient(member.id) is None
    overview = await service.overview(member.id)
    assert overview.llm_api_key_source == SecretSource.UNSET and overview.bark_key_source == SecretSource.UNSET
    assert overview.bark_server == DEFAULT_BARK_SERVER and overview.is_trusted is False
    # owner 照旧拿到环境变量里的初始值
    assert (await service.get_llm_config(owner_user.id)).api_key == ENV_KEY
    assert (await service.get_bark_config(owner_user.id)).device_key == ENV_BARK_KEY
    assert (await service.overview(owner_user.id)).is_trusted is True


async def test_unreadable_secret_after_master_key_change(session_factory, make_user) -> None:
    member = await make_user()
    await _service(session_factory).update_smtp_settings(member.id, _smtp(code=SecretUpdate(SMTP_CODE)))
    config = await _service(session_factory).get_smtp_config(member.id)
    assert config is not None and config.password == SMTP_CODE and config.host == PUBLIC_SMTP_HOST
    rotated = _service(session_factory, master=OTHER_MASTER_MATERIAL)
    assert (await rotated.overview(member.id)).smtp_auth_code_origin == SecretSource.UNREADABLE
    # 解不开的授权码等于个人 SMTP 不完整，不会拿空口令去连
    assert await rotated.get_smtp_config(member.id) is None


async def test_personal_smtp_overrides_system_smtp(session_factory, make_user) -> None:
    system_env = {"smtp_host": SYSTEM_SMTP_HOST, "smtp_user": "noreply@example.com", "smtp_password": SYSTEM_SMTP_CODE}
    service = _service(session_factory, **system_env)
    member = await make_user()
    fallback = await service.get_smtp_config(member.id)
    assert fallback is not None and fallback.host == SYSTEM_SMTP_HOST
    assert (await service.overview(member.id)).is_system_smtp_ready is True

    # 个人 SMTP 不完整（缺授权码）时仍用系统的
    await service.update_smtp_settings(member.id, _smtp())
    assert (await service.get_smtp_config(member.id)).host == SYSTEM_SMTP_HOST
    assert (await service.overview(member.id)).is_smtp_ready is False

    await service.update_smtp_settings(member.id, _smtp(code=SecretUpdate(SMTP_CODE)))
    personal = await service.get_smtp_config(member.id)
    assert personal.host == PUBLIC_SMTP_HOST and personal.password == SMTP_CODE
    assert (await service.overview(member.id)).is_smtp_ready is True

    # 主机留空 = 改用系统 SMTP（主机变了，授权码要么重填要么清除）
    await service.update_smtp_settings(member.id, _smtp(host="", code=SecretUpdate(should_clear=True)))
    assert (await service.get_smtp_config(member.id)).host == SYSTEM_SMTP_HOST


async def test_smtp_and_bark_unconfigured(session_factory, make_user) -> None:
    service = _service(session_factory)
    member = await make_user()
    assert await service.get_smtp_config(member.id) is None and await service.get_bark_config(member.id) is None
    overview = await service.overview(member.id)
    assert overview.is_smtp_ready is False and overview.is_system_smtp_ready is False
    assert overview.bark_key_source == SecretSource.UNSET


@pytest.mark.parametrize("role", [Role.USER, Role.ADMIN])
async def test_service_addresses_pointing_inside_are_denied_for_non_owner(session_factory, make_user, role) -> None:
    service = _service(session_factory)
    member = await make_user(role=role)
    denied: list[Callable[[], Any]] = [
        lambda: service.update_llm_settings(member.id, _llm("http://10.0.0.5/v1")),
        lambda: service.update_llm_settings(member.id, _llm(f"https://{INTERNAL_HOST}/v1")),
        lambda: service.update_llm_settings(member.id, _llm("http://169.254.169.254/latest")),
        lambda: service.update_bark_settings(member.id, BarkSettingsUpdate("http://127.0.0.1:8080", SecretUpdate())),
        lambda: service.update_smtp_settings(member.id, _smtp("192.168.1.10")),
        lambda: service.update_smtp_settings(member.id, _smtp(INTERNAL_HOST)),
        lambda: service.update_proxy(member.id, _proxy_url("10.0.0.1")),
        lambda: service.update_proxy(member.id, _proxy_url(INTERNAL_HOST)),
    ]
    for attempt in denied:
        with pytest.raises(EgressDeniedError):
            await attempt()
    overview = await service.overview(member.id)
    assert overview.llm_base_url == DEFAULT_LLM_BASE_URL and overview.bark_server == DEFAULT_BARK_SERVER
    assert overview.smtp_host == "" and overview.proxy_masked == ""


async def test_owner_may_use_internal_addresses(session_factory, owner_user: TestUser) -> None:
    service = _service(session_factory)
    owner_id = owner_user.id
    await service.update_llm_settings(owner_id, _llm("http://10.0.0.5/v1", SecretUpdate(DASHBOARD_KEY)))
    bark = BarkSettingsUpdate("http://127.0.0.1:8080", SecretUpdate(DASHBOARD_KEY))
    await service.update_bark_settings(owner_id, bark)
    await service.update_smtp_settings(owner_id, _smtp("192.168.1.10", SecretUpdate(SMTP_CODE)))
    assert await service.update_proxy(owner_id, _proxy_url("10.0.0.1")) == f"socks5://10.0.0.1:{PROXY_PORT}"
    overview = await service.overview(owner_id)
    assert overview.llm_base_url == "http://10.0.0.5/v1" and overview.bark_server == "http://127.0.0.1:8080"
    assert overview.smtp_host == "192.168.1.10"


async def test_proxy_is_encrypted_and_masked(session_factory, make_user, caplog) -> None:
    service = _service(session_factory)
    member = await make_user()
    caplog.set_level(logging.DEBUG)
    assert await service.update_proxy(member.id, _proxy_url()) == PROXY_MASKED
    stored = await _stored_value(session_factory, member.id, UserSettingKey.PROXY_URL)
    assert stored and PROXY_WORD not in stored
    assert await service.get_proxy_masked(member.id) == PROXY_MASKED
    assert (await service.overview(member.id)).proxy_masked == PROXY_MASKED
    profile = await service.get_egress_profile(member.id)
    assert profile.proxy_url == _proxy_url() and profile.is_trusted is False
    assert PROXY_WORD not in repr(profile)
    assert PROXY_WORD not in caplog.text

    await service.clear_proxy(member.id)
    assert await service.get_proxy_masked(member.id) == ""
    assert (await service.get_egress_profile(member.id)).proxy_url == ""


@pytest.mark.parametrize(
    "raw",
    [
        "ftp://proxy.example.com:21",
        "https://proxy.example.com:443",
        "socks5://proxy.example.com",
        "socks5://proxy.example.com:1080/path",
        "not a proxy",
    ],
)
async def test_invalid_proxy_is_rejected(session_factory, make_user, raw: str) -> None:
    service = _service(session_factory)
    member = await make_user()
    with pytest.raises(InvalidProxyError):
        await service.update_proxy(member.id, raw)
    assert await service.get_proxy_masked(member.id) == ""


async def test_calendar_token_reset_stores_digest_only(session_factory, make_user) -> None:
    service = _service(session_factory)
    member = await make_user()
    assert (await service.overview(member.id)).has_calendar_token is False
    first = await service.reset_calendar_token(member.id)
    async with session_factory() as session:
        row = await user_dao.get_user(session, member.id)
    assert row.calendar_token_hash == token_digest(first) and first not in row.calendar_token_hash
    assert (await service.overview(member.id)).has_calendar_token is True
    second = await service.reset_calendar_token(member.id)
    assert second != first
    async with session_factory() as session:
        assert await user_dao.get_by_calendar_token_hash(session, token_digest(first)) is None
        found = await user_dao.get_by_calendar_token_hash(session, token_digest(second))
    assert found is not None and found.id == member.id


# ---------------- 设置页 ----------------


@dataclass(slots=True)
class SettingsWeb:
    """设置页测试环境：同一个应用，owner 与普通用户各一个已登录客户端。"""

    context: AppContext
    owner: httpx.AsyncClient
    owner_csrf: str
    owner_user: TestUser
    member: httpx.AsyncClient
    member_csrf: str
    member_user: TestUser
    bark: RecordingNotifier
    completer: ScriptedCompleter


@pytest.fixture(name="settings_web")
async def settings_web_fixture(
    tmp_path: Path,
    database_url: str,
    session_factory: SessionFactory,
    owner_user: TestUser,
    make_user,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[SettingsWeb]:
    """owner 的环境变量里有模型 key 与 Bark key；出站校验用假解析器，不发真实 DNS 请求。"""
    for name in ("test_mail_limiter", "test_bark_limiter", "test_llm_limiter", "test_proxy_limiter"):
        monkeypatch.setattr(settings_routes, name, CooldownLimiter(COOLDOWN_SECONDS))
    monkeypatch.setattr(app_context, "EgressPolicy", lambda: EgressPolicy(resolver=fake_resolver))
    member_user = await make_user()
    bark = RecordingNotifier(channel=NotifyChannel.BARK)
    completer = ScriptedCompleter(['{"ok": true}'])
    env = {"bark_key": ENV_BARK_KEY, "deepseek_api_key": ENV_KEY}
    settings = make_settings(tmp_path, database_url=database_url, **env)
    context = build_context(settings, completer=completer, notifiers=[bark], operator_id=owner_user.id)
    app = create_app(context)
    try:
        async with (
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as owner,
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as member,
        ):
            owner_csrf = await login_as(owner, owner_user)
            member_csrf = await login_as(member, member_user)
            yield SettingsWeb(context, owner, owner_csrf, owner_user, member, member_csrf, member_user, bark, completer)
    finally:
        await context.close()


async def test_settings_page_never_echoes_secrets(settings_web: SettingsWeb) -> None:
    web = settings_web
    response = await web.owner.post(
        "/settings/llm",
        data={
            "csrf_token": web.owner_csrf,
            "base_url": "https://api.deepseek.com",
            "model": "deepseek-flash",
            "daily_budget_usd": "0.5",
            "api_key": DASHBOARD_KEY,
        },
    )
    assert response.headers["location"] == "/settings?tab=llm&notice=saved"
    smtp = await web.owner.post(
        "/settings/smtp",
        data={
            "csrf_token": web.owner_csrf,
            "smtp_host": PUBLIC_SMTP_HOST,
            "smtp_port": str(SMTP_SSL_PORT),
            "smtp_security": "ssl",
            "smtp_user": "me@example.com",
            "smtp_password": SMTP_CODE,
        },
    )
    assert smtp.headers["location"] == "/settings?tab=mail&notice=saved"
    proxy = await web.owner.post("/settings/proxy", data={"csrf_token": web.owner_csrf, "proxy_url": _proxy_url()})
    assert proxy.headers["location"] == "/settings?tab=network&notice=saved"
    pages = {tab: (await web.owner.get(f"/settings?tab={tab.value}")).text for tab in SettingsTab}
    for page in pages.values():
        for plain in (DASHBOARD_KEY, SMTP_CODE, ENV_BARK_KEY, ENV_KEY, PROXY_WORD, web.owner_user.password):
            assert plain not in page
    assert "已在看板设置" in pages[SettingsTab.LLM] and 'value="0.5"' in pages[SettingsTab.LLM]
    assert "已在看板设置" in pages[SettingsTab.MAIL] and "来自 .env" in pages[SettingsTab.BARK]
    assert PROXY_MASKED in pages[SettingsTab.NETWORK]
    owner_id = web.owner_user.id
    assert (await web.context.user_settings.get_llm_config(owner_id)).api_key == DASHBOARD_KEY
    assert await web.context.user_settings.get_daily_budget(owner_id) == Decimal("0.5")
    assert (await web.context.user_settings.get_smtp_config(owner_id)).password == SMTP_CODE


async def test_member_settings_start_empty_and_stay_separate(settings_web: SettingsWeb) -> None:
    web = settings_web
    llm_page = (await web.member.get("/settings?tab=llm")).text
    assert "来自 .env" not in llm_page and "尚未设置" in llm_page and ".env 里的值" not in llm_page
    bark_page = (await web.member.get("/settings?tab=bark")).text
    assert "来自 .env" not in bark_page and "尚未设置" in bark_page
    data = {
        "csrf_token": web.member_csrf,
        "base_url": PUBLIC_LLM_URL,
        "model": "member-model",
        "daily_budget_usd": "0.3",
        "api_key": DASHBOARD_KEY,
    }
    assert (await web.member.post("/settings/llm", data=data)).status_code == HTTP_SEE_OTHER
    member_config = await web.context.user_settings.get_llm_config(web.member_user.id)
    owner_config = await web.context.user_settings.get_llm_config(web.owner_user.id)
    assert member_config == LlmConfig(DASHBOARD_KEY, PUBLIC_LLM_URL, "member-model")
    assert owner_config.api_key == ENV_KEY and owner_config.model != "member-model"
    assert "member-model" not in (await web.owner.get("/settings?tab=llm")).text


@pytest.mark.parametrize(
    ("path", "tab", "fields"),
    [
        ("/settings/llm", SettingsTab.LLM, {"base_url": "javascript:alert(1)", "model": "m", "daily_budget_usd": "1"}),
        ("/settings/llm", SettingsTab.LLM, {"base_url": PUBLIC_LLM_URL, "model": "bad model", "daily_budget_usd": "1"}),
        ("/settings/llm", SettingsTab.LLM, {"base_url": PUBLIC_LLM_URL, "model": "m", "daily_budget_usd": "-1"}),
        ("/settings/llm", SettingsTab.LLM, {"base_url": PUBLIC_LLM_URL, "model": "m", "daily_budget_usd": "1e9"}),
        (
            "/settings/llm",
            SettingsTab.LLM,
            {"base_url": PUBLIC_LLM_URL, "model": "m", "daily_budget_usd": "1", "api_key": "a b"},
        ),
        (
            "/settings/smtp",
            SettingsTab.MAIL,
            {"smtp_host": "smtp.example.com\r\nX", "smtp_port": "465", "smtp_security": "ssl"},
        ),
        (
            "/settings/smtp",
            SettingsTab.MAIL,
            {"smtp_host": PUBLIC_SMTP_HOST, "smtp_port": "70000", "smtp_security": "ssl"},
        ),
        (
            "/settings/smtp",
            SettingsTab.MAIL,
            {"smtp_host": PUBLIC_SMTP_HOST, "smtp_port": "465", "smtp_security": "tls13"},
        ),
        ("/settings/bark", SettingsTab.BARK, {"bark_server": "ftp://bark.example.com"}),
    ],
)
async def test_settings_validation(
    settings_web: SettingsWeb, path: str, tab: SettingsTab, fields: dict[str, str]
) -> None:
    web = settings_web
    response = await web.member.post(path, data={"csrf_token": web.member_csrf, **fields})
    assert response.status_code == 400
    # 说明写在出错的那一栏旁边，其余已填内容留着
    (invalid,) = re.findall(r'aria-invalid="true" aria-describedby="([a-z_]+)-error"', response.text)
    assert invalid in fields and f'id="{invalid}-error"' in response.text
    assert f'href="/settings?tab={tab.value}" aria-current="page"' in response.text
    shown = dict(re.findall(r'<input [^>]*?name="([a-z_]+)"[^>]*? value="([^"]*)"', response.text))
    for name, value in fields.items():
        if name == "api_key":
            assert name not in shown and f'"{value}"' not in response.text
        elif name != "smtp_security":
            assert html.unescape(shown[name]) == value
    assert (await web.context.user_settings.get_llm_config(web.member_user.id)).base_url == DEFAULT_LLM_BASE_URL


DENIED_FORMS = [
    ("/settings/llm", {"base_url": "http://10.0.0.5/v1", "model": "m", "daily_budget_usd": "1"}),
    ("/settings/llm", {"base_url": f"https://{INTERNAL_HOST}/v1", "model": "m", "daily_budget_usd": "1"}),
    ("/settings/bark", {"bark_server": "http://127.0.0.1:8080"}),
    (
        "/settings/smtp",
        {"smtp_host": "192.168.1.10", "smtp_port": "465", "smtp_security": "ssl", "smtp_user": "me@example.com"},
    ),
    ("/settings/proxy", {"proxy_url": "socks5://10.0.0.1:1080"}),
    ("/settings/proxy", {"proxy_url": f"http://{INTERNAL_HOST}:3128"}),
]


@pytest.mark.parametrize(("path", "fields"), DENIED_FORMS)
async def test_member_internal_addresses_are_rejected(settings_web: SettingsWeb, path: str, fields: dict) -> None:
    web = settings_web
    before = await web.context.user_settings.overview(web.member_user.id)
    response = await web.member.post(path, data={"csrf_token": web.member_csrf, **fields})
    assert response.status_code == HTTP_BAD_REQUEST
    assert EGRESS_DENY_MESSAGES[EgressDenyReason.ADDRESS] in response.text
    assert INTERNAL_IP not in response.text
    assert await web.context.user_settings.overview(web.member_user.id) == before


@pytest.mark.parametrize(("path", "fields"), DENIED_FORMS)
async def test_owner_internal_addresses_are_accepted(settings_web: SettingsWeb, path: str, fields: dict) -> None:
    web = settings_web
    # owner 的 Bark key 来自 .env：换服务地址时要重新填，这里一并填上
    response = await web.owner.post(
        path, data={"csrf_token": web.owner_csrf, "bark_key": DASHBOARD_KEY, "api_key": DASHBOARD_KEY, **fields}
    )
    assert response.status_code == HTTP_SEE_OTHER
    assert "notice=saved" in response.headers["location"]


async def test_proxy_saved_masked_in_page_and_logs(settings_web: SettingsWeb, caplog) -> None:
    web = settings_web
    caplog.set_level(logging.DEBUG)
    data = {"csrf_token": web.member_csrf, "proxy_url": _proxy_url()}
    response = await web.member.post("/settings/proxy", data=data)
    assert response.headers["location"] == "/settings?tab=network&notice=saved"
    page = (await web.member.get("/settings?tab=network")).text
    assert PROXY_MASKED in page and PROXY_WORD not in page and "member:" not in page
    assert "模型接口" in page and "Bark" in page
    assert PROXY_WORD not in caplog.text
    # 别人看不到
    assert PROXY_MASKED not in (await web.owner.get("/settings?tab=network")).text

    cleared = await web.member.post("/settings/proxy/clear", data={"csrf_token": web.member_csrf})
    assert cleared.headers["location"] == "/settings?tab=network&notice=proxy_cleared"
    assert PROXY_MASKED not in (await web.member.get("/settings?tab=network")).text


async def test_invalid_proxy_shows_error_without_echo(settings_web: SettingsWeb) -> None:
    web = settings_web
    raw = f"ftp://member:{PROXY_WORD}@{PROXY_HOST}:21"
    response = await web.member.post("/settings/proxy", data={"csrf_token": web.member_csrf, "proxy_url": raw})
    assert response.status_code == HTTP_BAD_REQUEST
    assert INVALID_PROXY_MESSAGE in response.text and PROXY_WORD not in response.text
    assert await web.context.user_settings.get_proxy_masked(web.member_user.id) == ""


async def test_proxy_test_goes_through_proxy_only(settings_web: SettingsWeb) -> None:
    web = settings_web
    used: list[str | None] = []
    is_failing = [False]

    def handler(request: httpx.Request) -> httpx.Response:
        if is_failing[0]:
            raise httpx.ConnectError("proxy unreachable", request=request)
        return httpx.Response(HTTP_NO_CONTENT)

    def transport_factory(proxy: httpx.Proxy | None) -> httpx.AsyncBaseTransport:
        used.append(str(proxy.url) if proxy else None)
        return httpx.MockTransport(handler)

    clients = UserHttpClients(
        web.context.user_settings.get_egress_profile, web.context.egress, transport_factory=transport_factory
    )
    web.context.http_clients = clients
    try:
        data = {"csrf_token": web.member_csrf, "proxy_url": _proxy_url()}
        await web.member.post("/settings/proxy", data=data)
        ok = await web.member.post("/settings/proxy/test", data={"csrf_token": web.member_csrf})
        assert ok.headers["location"] == "/settings?tab=network&notice=proxy_test_ok"
        assert used == [PROXY_MASKED]
        # 冷却按用户：owner 不受 member 的冷却影响，且 owner 没配代理时直连
        again = await web.member.post("/settings/proxy/test", data={"csrf_token": web.member_csrf})
        assert again.headers["location"] == "/settings?tab=network&notice=cooldown"
        owner_test = await web.owner.post("/settings/proxy/test", data={"csrf_token": web.owner_csrf})
        assert owner_test.headers["location"] == "/settings?tab=network&notice=proxy_test_ok"
        assert used[-1] is None

        settings_routes.test_proxy_limiter = CooldownLimiter(0)
        is_failing[0] = True
        failed = await web.member.post("/settings/proxy/test", data={"csrf_token": web.member_csrf})
        assert failed.headers["location"] == "/settings?tab=network&notice=proxy_test_failed"
    finally:
        await clients.aclose()


async def test_calendar_reset_shows_url_once(settings_web: SettingsWeb) -> None:
    web = settings_web
    before = (await web.member.get("/settings?tab=calendar")).text
    assert "生成订阅地址" in before and TOKEN_IN_URL_PATTERN.search(before) is None
    response = await web.member.post("/settings/calendar/reset", data={"csrf_token": web.member_csrf})
    assert response.status_code == HTTP_OK
    assert response.headers["cache-control"] == "no-store"
    match = TOKEN_IN_URL_PATTERN.search(response.text)
    assert match is not None and "http://testserver/calendar/" in response.text
    token = match.group(1)
    async with web.context.session_factory() as session:
        row = await user_dao.get_user(session, web.member_user.id)
    assert row.calendar_token_hash == token_digest(token)
    after = (await web.member.get("/settings?tab=calendar")).text
    assert token not in after and "已启用" in after and "重新生成订阅地址" in after


async def test_settings_require_csrf_and_login(settings_web: SettingsWeb) -> None:
    web = settings_web
    for path in (
        "/settings/appearance",
        "/settings/llm",
        "/settings/smtp",
        "/settings/bark",
        "/settings/llm/test",
        "/settings/bark/test",
        "/settings/profile",
        "/settings/calendar/reset",
        "/settings/proxy",
        "/settings/proxy/clear",
        "/settings/proxy/test",
    ):
        assert (await web.member.post(path, data={"csrf_token": "x"})).status_code in (403, 422), path
    web.member.cookies.clear()
    assert (await web.member.get("/settings")).headers["location"] == "/login"
    assert (await web.member.post("/settings/proxy/clear", data={"csrf_token": "x"})).headers["location"] == "/login"


async def test_llm_and_bark_test_buttons(settings_web: SettingsWeb) -> None:
    web = settings_web
    llm = await web.owner.post("/settings/llm/test", data={"csrf_token": web.owner_csrf})
    assert llm.headers["location"] == "/settings?tab=llm&notice=llm_test_ok" and len(web.completer.calls) == 1
    again = await web.owner.post("/settings/llm/test", data={"csrf_token": web.owner_csrf})
    assert again.headers["location"] == "/settings?tab=llm&notice=cooldown" and len(web.completer.calls) == 1

    sent = await web.owner.post("/settings/bark/test", data={"csrf_token": web.owner_csrf})
    assert sent.headers["location"] == "/settings?tab=bark&notice=bark_test_sent" and len(web.bark.messages) == 1
    assert "来自 .env" in (await web.owner.get("/settings?tab=bark")).text
    # member 没有 Bark key：不发送，也不受 owner 的冷却影响
    skipped = await web.member.post("/settings/bark/test", data={"csrf_token": web.member_csrf})
    assert skipped.headers["location"] == "/settings?tab=bark&notice=bark_test_skipped"
    assert len(web.bark.messages) == 1
    # 清除后连 .env 里的 key 也不再使用，Bark 停用
    await web.owner.post(
        "/settings/bark",
        data={"csrf_token": web.owner_csrf, "bark_server": DEFAULT_BARK_SERVER, "clear_bark_key": "on"},
    )
    assert (await web.context.user_settings.overview(web.owner_user.id)).bark_key_source == SecretSource.UNSET
    settings_routes.test_bark_limiter = CooldownLimiter(0)
    skipped = await web.owner.post("/settings/bark/test", data={"csrf_token": web.owner_csrf})
    assert skipped.headers["location"] == "/settings?tab=bark&notice=bark_test_skipped"
    assert len(web.bark.messages) == 1


async def test_bark_server_change_requires_reentering_key(settings_web: SettingsWeb) -> None:
    web = settings_web
    data = {"csrf_token": web.owner_csrf, "bark_server": PUBLIC_BARK_URL}
    response = await web.owner.post("/settings/bark", data=data)
    assert response.status_code == HTTP_BAD_REQUEST and "请重新填写密钥" in response.text
    assert ENV_BARK_KEY not in response.text
    assert (await web.context.user_settings.overview(web.owner_user.id)).bark_server == DEFAULT_BARK_SERVER


async def test_calendar_url_uses_public_base_url_not_host_header(
    tmp_path: Path, database_url: str, session_factory: SessionFactory, make_user
) -> None:
    """R 审阅 L4：配了站点对外地址时订阅地址用它拼，不用请求的 Host 头。"""
    base = "https://note.example.com"
    settings = make_settings(tmp_path, database_url=database_url, public_base_url=base)
    context = build_context(settings, completer=ScriptedCompleter(["{}"]), notifiers=[])
    member = await make_user(role=Role.USER)
    try:
        transport = httpx.ASGITransport(app=create_app(context))
        async with httpx.AsyncClient(transport=transport, base_url="http://evil.example.net") as client:
            csrf = await login_as(client, member)
            response = await client.post("/settings/calendar/reset", data={"csrf_token": csrf})
    finally:
        await context.close()
    assert f"{base}/calendar/" in response.text
    assert "evil.example.net" not in response.text
