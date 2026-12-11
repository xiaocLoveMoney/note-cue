"""看板运行设置：密钥加密入库、环境变量兜底、即时生效、页面不回显、输入校验。"""

import re
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select

from note_cue.api import dashboard_routes
from note_cue.api.app import create_app
from note_cue.api.security import CooldownLimiter
from note_cue.app_context import build_context
from note_cue.config import Settings
from note_cue.consts.notify_consts import NotifyChannel, SmtpSecurity
from note_cue.consts.setting_consts import SecretSource, SettingKey
from note_cue.manager.llm_client import LlmConfig, LlmNotConfiguredError, ReloadingLlmClient
from note_cue.manager.secret_box import SecretBox, SecretDecryptError
from note_cue.model.orm import AppSetting, Base
from note_cue.model.schemas import Candidate
from note_cue.service.classify_service import FAILURE_NOT_CONFIGURED, ClassifyService, LlmCheckResult
from note_cue.service.settings_service import (
    LlmSettingsUpdate,
    SecretUpdate,
    SettingsService,
    SmtpSettingsUpdate,
)
from tests.fakes import ScriptedCompleter
from tests.test_notify_service import RecordingNotifier
from tests.test_web import PASSWORD, _csrf, _login, _settings

ENV_KEY = "sk-env-0000000000000000"
DASHBOARD_KEY = "sk-dashboard-1111111111111111"
SMTP_PASSWORD = "smtp-auth-code-2222"
BARK_KEY = "bark-device-3333"
MASTER_SECRET = "m" * 32


def _service(session_factory, **env_overrides) -> SettingsService:
    env = Settings(_env_file=None, deepseek_api_key=ENV_KEY, **env_overrides)
    return SettingsService(session_factory, env, SecretBox(MASTER_SECRET))


def test_secret_box_round_trip_and_key_change() -> None:
    token = SecretBox(MASTER_SECRET).encrypt(DASHBOARD_KEY)
    assert DASHBOARD_KEY not in token
    assert SecretBox(MASTER_SECRET).decrypt(token) == DASHBOARD_KEY
    with pytest.raises(SecretDecryptError):
        SecretBox("x" * 32).decrypt(token)


async def test_secrets_are_encrypted_and_override_env(session_factory) -> None:
    service = _service(session_factory)
    assert (await service.get_llm_config()).api_key == ENV_KEY
    assert (await service.overview()).llm_api_key_source == SecretSource.ENV

    update = LlmSettingsUpdate("https://llm.example.com/v1", "model-x", Decimal("2.5"), SecretUpdate(DASHBOARD_KEY))
    await service.update_llm_settings(update)
    config = await service.get_llm_config()
    assert config == LlmConfig(DASHBOARD_KEY, "https://llm.example.com/v1", "model-x")
    assert DASHBOARD_KEY not in repr(config)
    assert await service.get_daily_budget() == Decimal("2.5")
    async with session_factory() as session:
        stored = await session.scalar(select(AppSetting.value).where(AppSetting.key == SettingKey.LLM_API_KEY))
    assert stored and DASHBOARD_KEY not in stored

    # 留空保持不变；勾选清除后不再回退到环境变量
    await service.update_llm_settings(LlmSettingsUpdate(config.base_url, "model-y", Decimal("1"), SecretUpdate()))
    assert (await service.get_llm_config()).api_key == DASHBOARD_KEY
    await service.update_llm_settings(
        LlmSettingsUpdate(config.base_url, "model-y", Decimal("1"), SecretUpdate(should_clear=True))
    )
    assert (await service.get_llm_config()).api_key == ""
    assert (await service.overview()).llm_api_key_source == SecretSource.UNSET


async def test_unreadable_secret_after_master_key_change(session_factory) -> None:
    await _service(session_factory).update_smtp_settings(
        SmtpSettingsUpdate(
            "smtp.example.com", 587, SmtpSecurity.STARTTLS, "me@example.com", SecretUpdate(SMTP_PASSWORD)
        )
    )
    config = await _service(session_factory).get_smtp_config()
    assert config.password == SMTP_PASSWORD and config.port == 587 and config.security == SmtpSecurity.STARTTLS
    rotated = SettingsService(session_factory, Settings(_env_file=None), SecretBox("r" * 32))
    assert (await rotated.overview()).smtp_auth_code_origin == SecretSource.UNREADABLE
    assert (await rotated.get_smtp_config()).password == ""


async def test_smtp_and_bark_unconfigured(session_factory) -> None:
    service = _service(session_factory)
    assert await service.get_smtp_config() is None and await service.get_bark_config() is None
    overview = await service.overview()
    assert overview.is_smtp_ready is False and overview.bark_key_source == SecretSource.UNSET


async def test_reloading_client_follows_settings(session_factory) -> None:
    configs = [LlmConfig("", "https://a.example.com", "m1")]

    async def provider() -> LlmConfig:
        return configs[-1]

    client = ReloadingLlmClient(provider)
    with pytest.raises(LlmNotConfiguredError):
        await client.complete_json("s", "u")
    configs.append(LlmConfig("k1", "https://a.example.com", "m1"))
    first = await client._current_client()
    assert await client._current_client() is first and client.model == "m1"
    configs.append(LlmConfig("k2", "https://a.example.com", "m2"))
    second = await client._current_client()
    assert second is not first and client.model == "m2"
    await client.close()


async def test_classify_without_key_degrades_without_retry(session_factory, profile) -> None:
    async def provider() -> LlmConfig:
        return LlmConfig("", "https://a.example.com", "m")

    budget_calls: list[int] = []

    async def budget() -> Decimal:
        budget_calls.append(1)
        return Decimal("1")

    service = ClassifyService(session_factory, ReloadingLlmClient(provider), profile, Decimal("0"), _tz(), budget)
    candidate = Candidate(1, 2, [], "明天下午三点开会", 0, 0, False, False, "班级群")
    outcome = await service.classify(candidate)
    assert outcome.judgement is None and outcome.failure_reason == FAILURE_NOT_CONFIGURED
    assert budget_calls == [1]
    assert await service.check_connection() == LlmCheckResult.NOT_CONFIGURED


def _tz():
    from zoneinfo import ZoneInfo

    return ZoneInfo("Asia/Shanghai")


@pytest.fixture
async def web(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    for name in ("test_mail_limiter", "test_bark_limiter", "test_llm_limiter"):
        monkeypatch.setattr(dashboard_routes, name, CooldownLimiter(60))
    bark = RecordingNotifier(channel=NotifyChannel.BARK)
    completer = ScriptedCompleter(['{"ok": true}'])
    context = build_context(_settings(tmp_path, bark_key=BARK_KEY), completer=completer, notifiers=[bark])
    async with context.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    transport = httpx.ASGITransport(app=create_app(context))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)
        yield client, context, bark, completer
    await context.close()


async def test_settings_page_never_echoes_secrets(web) -> None:
    client, context, _, _ = web
    token = await _csrf(client, "/settings")
    response = await client.post(
        "/settings/llm",
        data={
            "csrf_token": token,
            "base_url": "https://api.deepseek.com",
            "model": "deepseek-flash",
            "daily_budget_usd": "0.5",
            "api_key": DASHBOARD_KEY,
        },
    )
    assert response.headers["location"] == "/settings?notice=saved"
    smtp = await client.post(
        "/settings/smtp",
        data={
            "csrf_token": token,
            "smtp_host": "smtp.example.com",
            "smtp_port": "465",
            "smtp_security": "ssl",
            "smtp_user": "me@example.com",
            "smtp_password": SMTP_PASSWORD,
        },
    )
    assert smtp.headers["location"] == "/settings?notice=saved"
    page = (await client.get("/settings")).text
    for secret in (DASHBOARD_KEY, SMTP_PASSWORD, BARK_KEY, PASSWORD):
        assert secret not in page
    assert "已在看板设置" in page and "来自 .env" in page and 'value="0.5"' in page
    assert (await context.app_settings.get_llm_config()).api_key == DASHBOARD_KEY
    assert await context.app_settings.get_daily_budget() == Decimal("0.5")
    assert (await context.app_settings.get_smtp_config()).password == SMTP_PASSWORD


@pytest.mark.parametrize(
    ("path", "fields"),
    [
        ("/settings/llm", {"base_url": "javascript:alert(1)", "model": "m", "daily_budget_usd": "1"}),
        ("/settings/llm", {"base_url": "https://a.example.com", "model": "bad model", "daily_budget_usd": "1"}),
        ("/settings/llm", {"base_url": "https://a.example.com", "model": "m", "daily_budget_usd": "-1"}),
        ("/settings/llm", {"base_url": "https://a.example.com", "model": "m", "daily_budget_usd": "1e9"}),
        (
            "/settings/llm",
            {"base_url": "https://a.example.com", "model": "m", "daily_budget_usd": "1", "api_key": "a b"},
        ),
        ("/settings/smtp", {"smtp_host": "smtp.example.com\r\nX", "smtp_port": "465", "smtp_security": "ssl"}),
        ("/settings/smtp", {"smtp_host": "smtp.example.com", "smtp_port": "70000", "smtp_security": "ssl"}),
        ("/settings/smtp", {"smtp_host": "smtp.example.com", "smtp_port": "465", "smtp_security": "tls13"}),
        ("/settings/bark", {"bark_server": "ftp://bark.example.com"}),
    ],
)
async def test_settings_validation(web, path: str, fields: dict[str, str]) -> None:
    client, context, _, _ = web
    token = await _csrf(client, "/settings")
    response = await client.post(path, data={"csrf_token": token, **fields})
    assert response.headers["location"] == "/settings?notice=invalid"
    assert (await context.app_settings.get_llm_config()).base_url == "https://api.deepseek.com"


async def test_settings_require_csrf_and_login(web) -> None:
    client, _, _, _ = web
    for path in ("/settings/llm", "/settings/smtp", "/settings/bark", "/settings/llm/test", "/settings/bark/test"):
        assert (await client.post(path, data={"csrf_token": "x"})).status_code in (403, 422), path
    client.cookies.clear()
    assert (await client.get("/settings")).headers["location"] == "/login"


async def test_llm_and_bark_test_buttons(web) -> None:
    client, context, bark, completer = web
    token = await _csrf(client, "/settings")
    llm = await client.post("/settings/llm/test", data={"csrf_token": token})
    assert llm.headers["location"] == "/settings?notice=llm_test_ok" and len(completer.calls) == 1
    again = await client.post("/settings/llm/test", data={"csrf_token": token})
    assert again.headers["location"] == "/settings?notice=cooldown" and len(completer.calls) == 1

    sent = await client.post("/settings/bark/test", data={"csrf_token": token})
    assert sent.headers["location"] == "/settings?notice=bark_test_sent" and len(bark.messages) == 1
    assert re.search(r"来自 \.env", (await client.get("/settings")).text)
    # 清除后连 .env 里的 key 也不再使用，Bark 停用
    await client.post(
        "/settings/bark", data={"csrf_token": token, "bark_server": "https://api.day.app", "clear_bark_key": "on"}
    )
    assert (await context.app_settings.overview()).bark_key_source == SecretSource.UNSET
    dashboard_routes.test_bark_limiter = CooldownLimiter(0)
    skipped = await client.post("/settings/bark/test", data={"csrf_token": token})
    assert skipped.headers["location"] == "/settings?notice=bark_test_skipped" and len(bark.messages) == 1
