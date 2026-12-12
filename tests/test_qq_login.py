"""QQ 接入：LLBot WebUI 口令托管、Auth Token 透传、扫码与换号，以及看板页面。"""

import hashlib
import json
import secrets
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select

from note_cue.api.app import create_app
from note_cue.app_context import build_context
from note_cue.config import Settings
from note_cue.consts.llbot_consts import QqLoginStage
from note_cue.consts.setting_consts import SettingKey
from note_cue.manager.llbot_client import LlbotClient, LlbotPasswordRejectedError
from note_cue.manager.secret_box import SecretBox
from note_cue.model.orm import AppSetting, Base
from note_cue.service.qq_login_service import QqLoginService
from note_cue.service.settings_service import SettingsService
from tests.test_notify_service import RecordingNotifier
from tests.test_web import _csrf, _login, _settings

UIN = "1234567890"
OTHER_UIN = "987654321"
QRCODE = (
    "data:image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)
BASE_URL = "http://llbot.test"
# 测试用的 Auth Token 与 WebUI 口令在运行时随机生成，仓库里不出现凭据字面量
AUTH_TOKEN = secrets.token_hex(16)
OWNED_PASSWORD = secrets.token_hex(8)
OTHER_PASSWORD = secrets.token_hex(8)
FAILURES_BEFORE_LOCK = 4


class FakeLlbot:
    """按 LLBot 9.0.13 的鉴权规则模拟 WebUI：未设口令时只接受 set-token；口令错误计数，满 4 次锁定。"""

    def __init__(self, password: str | None = None) -> None:
        self.password = password
        self.failures = 0
        self.auth_token = ""
        self.validation = "idle"
        self.online_uin = ""
        self.known_uins = [UIN, OTHER_UIN]
        self.requests: list[str] = []

    def _refuse(self, reason: str) -> httpx.Response:
        return httpx.Response(403, json={"success": False, "message": reason}, headers={"x-webui-auth": reason})

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.requests.append(f"{request.method} {path}")
        if path == "/api/set-token":
            if self.password:
                return self._refuse("required")
            self.password = json.loads(request.content)["token"]
            return httpx.Response(200, json={"success": True})
        if not self.password:
            return httpx.Response(401, json={"success": False}, headers={"x-webui-auth": "unset"})
        if self.failures >= FAILURES_BEFORE_LOCK:
            return self._refuse("locked")
        presented = request.headers.get("x-webui-token", "")
        if presented != hashlib.sha256(self.password.encode()).hexdigest():
            self.failures += 1
            return self._refuse("invalid")
        return self._route(request, path.removeprefix("/i/default/api"))

    def _route(self, request: httpx.Request, path: str) -> httpx.Response:
        online = bool(self.online_uin)
        routes = {
            "/auth-token/status": lambda: {
                "online": online,
                "hasToken": bool(self.auth_token),
                "validation": self.validation,
                "message": "",
                "loginError": "",
            },
            "/login-info": lambda: {"uin": self.online_uin, "nick": "测试小号", "online": online},
            "/login-qrcode": lambda: {"pngBase64QrcodeData": QRCODE, "expireTime": 120, "pollTimeInterval": 3},
            "/quick-login-list": lambda: {
                "ready": True,
                "LocalLoginInfoList": [{"uin": uin, "nickName": f"号{uin[-2:]}"} for uin in self.known_uins],
            },
        }
        if request.method == "GET" and path in routes:
            return httpx.Response(200, json={"success": True, "data": routes[path]()})
        if path == "/auth-token":
            self.auth_token = json.loads(request.content)["token"]
            self.validation = "valid"
            return httpx.Response(200, json={"success": True})
        if path == "/quick-login":
            self.online_uin = json.loads(request.content)["uin"]
            return httpx.Response(200, json={"success": True})
        if path == "/logout":
            self.online_uin = ""
            return httpx.Response(200, json={"success": True})
        return httpx.Response(404, json={"success": False, "message": "接口不存在"})


def _client(fake: FakeLlbot, password: str) -> LlbotClient:
    async def provider() -> str:
        return password

    return LlbotClient(BASE_URL, "default", provider, httpx.AsyncClient(transport=httpx.MockTransport(fake)))


async def test_client_initializes_unset_password_and_stops_after_rejection() -> None:
    fake = FakeLlbot()
    client = _client(fake, OWNED_PASSWORD)
    assert (await client.get_auth_token_status())["hasToken"] is False
    assert fake.password == OWNED_PASSWORD

    wrong = _client(fake, OTHER_PASSWORD)
    for _ in range(3):
        with pytest.raises(LlbotPasswordRejectedError):
            await wrong.get_auth_token_status()
    # 同一个错误口令只尝试一次，不会把 LLBot 刷到锁定
    assert fake.failures == 1


async def test_login_flow_token_scan_quick_login_logout() -> None:
    fake = FakeLlbot()
    service = QqLoginService(_client(fake, OWNED_PASSWORD))
    assert (await service.view()).stage == QqLoginStage.NEED_AUTH_TOKEN

    await service.submit_auth_token(AUTH_TOKEN)
    assert fake.auth_token == AUTH_TOKEN
    view = await service.view()
    assert view.stage == QqLoginStage.NEED_SCAN and view.qrcode == QRCODE and view.qrcode_expire_seconds == 120
    assert [account.uin for account in view.quick_accounts] == [UIN, OTHER_UIN]
    assert await service.current_stage() == QqLoginStage.NEED_SCAN

    await service.quick_login(1)
    view = await service.view()
    assert view.stage == QqLoginStage.ONLINE and view.uin == OTHER_UIN and view.nick == "测试小号"

    await service.logout()
    assert (await service.view()).stage == QqLoginStage.NEED_SCAN


async def test_unexpected_qrcode_payload_is_dropped() -> None:
    fake = FakeLlbot(OWNED_PASSWORD)
    fake.auth_token, fake.validation = AUTH_TOKEN, "valid"
    original = fake._route

    def evil_route(request: httpx.Request, path: str) -> httpx.Response:
        if path == "/login-qrcode":
            return httpx.Response(200, json={"success": True, "data": {"pngBase64QrcodeData": "javascript:alert(1)"}})
        return original(request, path)

    fake._route = evil_route
    assert (await QqLoginService(_client(fake, OWNED_PASSWORD)).view()).qrcode == ""


async def test_unreachable_and_rejected_stages() -> None:
    def refuse(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    async def provider() -> str:
        return OWNED_PASSWORD

    down = LlbotClient(BASE_URL, "default", provider, httpx.AsyncClient(transport=httpx.MockTransport(refuse)))
    assert (await QqLoginService(down).view()).stage == QqLoginStage.UNREACHABLE

    fake = FakeLlbot(OTHER_PASSWORD)
    view = await QqLoginService(_client(fake, OWNED_PASSWORD)).view()
    assert view.stage == QqLoginStage.WEBUI_PASSWORD_REJECTED and view.is_locked is False


async def test_llbot_password_generated_once_and_encrypted(session_factory) -> None:
    service = SettingsService(session_factory, Settings(_env_file=None), SecretBox("k" * 32))
    first = await service.get_llbot_password()
    assert len(first) >= 24 and await service.get_llbot_password() == first
    async with session_factory() as session:
        stored = await session.scalar(select(AppSetting.value).where(AppSetting.key == SettingKey.LLBOT_WEBUI_PASSWORD))
    assert stored and first not in stored


@pytest.fixture
async def qq_web(tmp_path: Path):
    fake = FakeLlbot()
    context = build_context(
        _settings(tmp_path),
        notifiers=[RecordingNotifier()],
        llbot_http_client=httpx.AsyncClient(transport=httpx.MockTransport(fake)),
    )
    async with context.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    transport = httpx.ASGITransport(app=create_app(context))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)
        yield client, fake
    await context.close()


async def test_qq_page_flow(qq_web) -> None:
    client, fake = qq_web
    page = (await client.get("/qq")).text
    assert "Auth Token" in page and 'action="/qq/token"' in page
    assert (await client.get("/qq/status")).json() == {"stage": "need_auth_token"}

    token = await _csrf(client, "/qq")
    response = await client.post("/qq/token", data={"csrf_token": token, "auth_token": AUTH_TOKEN})
    assert response.headers["location"] == "/qq?notice=token_submitted" and fake.auth_token == AUTH_TOKEN

    page = (await client.get("/qq")).text
    assert AUTH_TOKEN not in page and fake.password not in page
    assert f'src="{QRCODE}"' in page and "data-qq-poll" in page
    assert UIN not in page and OTHER_UIN not in page and f"*{UIN[-4:]}" in page

    response = await client.post("/qq/quick-login", data={"csrf_token": token, "index": "0"})
    assert response.headers["location"] == "/qq?notice=quick_login_started" and fake.online_uin == UIN
    page = (await client.get("/qq")).text
    assert "已登录" in page and UIN not in page and "data-qq-poll" not in page

    response = await client.post("/qq/logout", data={"csrf_token": token})
    assert response.headers["location"] == "/qq?notice=logged_out" and fake.online_uin == ""


@pytest.mark.parametrize(
    ("path", "fields", "notice"),
    [
        ("/qq/token", {"auth_token": "has space"}, "invalid"),
        ("/qq/token", {"auth_token": ""}, "invalid"),
        ("/qq/quick-login", {"index": "5"}, "invalid"),
    ],
)
async def test_qq_input_validation(qq_web, path: str, fields: dict[str, str], notice: str) -> None:
    client, fake = qq_web
    token = await _csrf(client, "/qq")
    fake.auth_token, fake.validation = AUTH_TOKEN, "valid"
    response = await client.post(path, data={"csrf_token": token, **fields})
    assert response.headers["location"] == f"/qq?notice={notice}"


async def test_qq_requires_login_and_csrf(qq_web) -> None:
    client, _ = qq_web
    for path in ("/qq/token", "/qq/password", "/qq/qrcode/refresh", "/qq/quick-login", "/qq/logout"):
        assert (await client.post(path, data={"csrf_token": "x"})).status_code in (403, 422), path
    client.cookies.clear()
    assert (await client.get("/qq")).headers["location"] == "/login"
    assert (await client.get("/qq/status")).headers["location"] == "/login"


async def test_rejected_password_can_be_replaced(qq_web) -> None:
    client, fake = qq_web
    fake.password = OTHER_PASSWORD
    page = (await client.get("/qq")).text
    assert 'action="/qq/password"' in page
    token = await _csrf(client, "/qq")
    response = await client.post("/qq/password", data={"csrf_token": token, "password": OTHER_PASSWORD})
    assert response.headers["location"] == "/qq?notice=password_saved"
    assert (await client.get("/qq/status")).json() == {"stage": "need_auth_token"}
