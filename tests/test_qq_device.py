"""QQ 登录设备类型、账号密码登录与取码失败提示：服务层与「QQ 接入」页。全部用假 LLBot，不碰真实服务。"""

import json
import logging
import re
import secrets
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from note_cue.api.app import create_app
from note_cue.app_context import build_context
from note_cue.consts.qq_device_consts import (
    CAPTCHA_RELAY_ORIGIN,
    PASSWORD_LOGIN_MAX_ATTEMPTS,
    PASSWORD_LOGIN_WINDOW_SECONDS,
    QRCODE_RETRY_BASE_SECONDS,
    DeviceLoginMethod,
    DeviceUnavailableReason,
    NtqqProtocol,
    PasswordLoginPhase,
)
from note_cue.consts.web_consts import CSP_HEADER, SECURITY_HEADERS
from note_cue.manager.llbot_client import LlbotRequestError
from note_cue.model.orm import Base
from note_cue.service.errors import InvalidInputError
from note_cue.service.qq_device_service import (
    DeviceChangeRefusal,
    DeviceChangeRefusedError,
    DeviceConfigConflictError,
    QqDeviceService,
)
from note_cue.service.qq_login_service import QqLoginService
from note_cue.service.qq_password_login_service import (
    PasswordLoginNotAllowedError,
    PasswordLoginRateLimitedError,
    QqPasswordLoginService,
    SlidingWindowLimiter,
)
from tests.test_notify_service import RecordingNotifier
from tests.test_qq_login import AUTH_TOKEN, QRCODE, UIN, FakeLlbot, _client, _settings_service
from tests.test_web import _csrf, _login, _settings, ensure_owner

PLUGIN_ID = "a1b2c3d4"
NT_PACKAGE = "@luckylillia-dev/plugin-nt-protocol"
ALL_BUT_WATCH = [p.value for p in NtqqProtocol if p != NtqqProtocol.WATCH]
CAPTCHA_URL = "https://ti.qq.com/safe/tools/captcha/sms-verify-login?uin=0&sid=1"
NEW_DEVICE_URL = "https://accounts.qq.com/safe/verify?k=1"
# QQ 密码、ticket 等在运行时生成，仓库里不出现像凭据的字面量
QQ_LOGIN_PHRASE = secrets.token_urlsafe(12)
EXPANDED_STEP_PATTERN = re.compile(r'id="qq-step-([a-z]+)" data-status="[a-z]+" data-expanded')


class DeviceLlbot(FakeLlbot):
    """在 QQ 接入的假 LLBot 上加设备类型、插件配置、账号密码登录与取码失败的行为。"""

    def __init__(self) -> None:
        # 不预设 WebUI 口令：由 note-cue 生成、保存并设给假 LLBot，与真实首次接入一致
        super().__init__()
        self.auth_token, self.validation = AUTH_TOKEN, "valid"
        self.mode = "direct"
        self.protocol = "linux"
        self.supported: dict = {"protocols": ALL_BUT_WATCH, "quas": [], "source": "sign-server"}
        self.config = {"mode": "direct", "protocol": "linux", "signCDN": "cf", "nativeQQ": {"qqPath": ""}}
        self.rev = "rev-1"
        self.put_bodies: list[dict] = []
        self.login_bodies: list[dict] = []
        self.login_state: object = {"supported": True, "phase": "idle"}
        self.qrcode_failure: str | None = None
        self.qrcode_expire = 120
        self.overrides: dict[str, httpx.Response] = {}

    def _data(self, data: object) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "data": data})

    def _route(self, request: httpx.Request, path: str) -> httpx.Response:
        if path in self.overrides:
            return self.overrides[path]
        method = request.method
        body = json.loads(request.content) if request.content else {}
        if path == "/login-info":
            online = bool(self.online_uin)
            info = {"uin": self.online_uin, "nick": "测试小号", "online": online}
            return self._data({**info, "mode": self.mode, "protocol": self.protocol})
        if path == "/login-qrcode" and self.qrcode_failure is not None:
            return httpx.Response(500, json={"success": False, "message": self.qrcode_failure, "error": {}})
        if path == "/login-qrcode":
            return self._data({"pngBase64QrcodeData": QRCODE, "expireTime": self.qrcode_expire})
        if path == "/direct/supported-protocols":
            return self._data(self.supported)
        if path == "/plugins":
            return self._data([{"id": "x0", "name": "builtin:satori"}, {"id": PLUGIN_ID, "name": NT_PACKAGE}])
        if path == f"/plugins/{PLUGIN_ID}/schema":
            return self._data({"config": {}, "effective": self.config, "rev": self.rev})
        if path == f"/plugins/{PLUGIN_ID}/config" and method == "PUT":
            self.put_bodies.append(body)
            if body.get("ifRev") != self.rev:
                return httpx.Response(409, json={"success": False, "message": "conflict"})
            self.config = body["config"]
            self.protocol = self.config["protocol"]
            return self._data({})
        if path == "/login-state":
            return self._data(self.login_state)
        if path == "/password-login":
            self.login_bodies.append(body)
            captcha = {"url": CAPTCHA_URL}
            self.login_state = {"supported": True, "phase": "captcha", "uin": body["uin"], "captcha": captcha}
            return self._data(self.login_state)
        if path == "/login-captcha":
            self.login_state = {"supported": True, "phase": "new_device_qr", "newDevice": {"qrPng": QRCODE}}
            return self._data(self.login_state)
        if path == "/login-new-device":
            self.online_uin = UIN
            return self._data({"supported": True, "phase": "online"})
        if path == "/login-cancel":
            self.login_state = {"supported": True, "phase": "idle"}
            return httpx.Response(200, json={"success": True})
        return super()._route(request, path)

    def count(self, path: str) -> int:
        return sum(1 for line in self.requests if line.endswith("/i/default/api" + path))


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _device(fake: DeviceLlbot, session_factory) -> QqDeviceService:
    return QqDeviceService(_client(fake, _settings_service(session_factory)))


# ---------------- 设备类型：服务层 ----------------


async def test_view_lists_types_with_login_method_and_token_scope(session_factory) -> None:
    fake = DeviceLlbot()
    view = await _device(fake, session_factory).view()
    assert view.is_available and view.is_direct and view.is_token_scope_known and view.can_change
    assert view.current == NtqqProtocol.LINUX and view.current_login_method == DeviceLoginMethod.QR
    options = {option.protocol: option for option in view.options}
    assert options[NtqqProtocol.LINUX].is_current and not options[NtqqProtocol.LINUX].is_selectable
    assert options[NtqqProtocol.WINDOWS].is_selectable
    ipad = options[NtqqProtocol.IPAD]
    assert ipad.is_selectable and ipad.login_method == DeviceLoginMethod.PASSWORD
    watch = options[NtqqProtocol.WATCH]
    assert not watch.is_selectable and watch.unavailable_reason == DeviceUnavailableReason.TOKEN_UNSUPPORTED


@pytest.mark.parametrize("source", ["no-token", "unauthorized", "error", "something-else"])
async def test_unconfirmed_token_scope_does_not_filter(source: str, session_factory) -> None:
    fake = DeviceLlbot()
    fake.supported = {"protocols": ["linux"], "source": source}
    view = await _device(fake, session_factory).view()
    assert not view.is_token_scope_known
    assert all(o.unavailable_reason is None for o in view.options)
    assert sum(o.is_selectable for o in view.options) == len(NtqqProtocol) - 1


async def test_online_and_native_mode_cannot_change(session_factory) -> None:
    fake = DeviceLlbot()
    fake.online_uin = UIN
    view = await _device(fake, session_factory).view()
    assert view.is_online and not view.can_change and not any(o.is_selectable for o in view.options)
    with pytest.raises(DeviceChangeRefusedError) as error:
        await _device(fake, session_factory).change(NtqqProtocol.WINDOWS)
    assert error.value.refusal == DeviceChangeRefusal.ONLINE and fake.put_bodies == []

    fake.online_uin, fake.mode = "", "native"
    view = await _device(fake, session_factory).view()
    assert view.is_available and not view.is_direct and not view.can_change and view.options == ()
    with pytest.raises(DeviceChangeRefusedError) as error:
        await _device(fake, session_factory).change(NtqqProtocol.WINDOWS)
    assert error.value.refusal == DeviceChangeRefusal.NOT_DIRECT


async def test_change_only_touches_protocol_and_sends_rev(session_factory) -> None:
    fake = DeviceLlbot()
    original = dict(fake.config)
    assert await _device(fake, session_factory).change(NtqqProtocol.IPAD) is True
    [body] = fake.put_bodies
    assert body["ifRev"] == "rev-1"
    assert body["config"] == {**original, "protocol": "ipad"}
    assert fake.protocol == "ipad"


async def test_change_to_current_type_is_noop_and_token_scope_enforced(session_factory) -> None:
    fake = DeviceLlbot()
    assert await _device(fake, session_factory).change(NtqqProtocol.LINUX) is False
    with pytest.raises(DeviceChangeRefusedError) as error:
        await _device(fake, session_factory).change(NtqqProtocol.WATCH)
    assert error.value.refusal == DeviceChangeRefusal.TOKEN_UNSUPPORTED
    assert fake.put_bodies == []


async def test_conflict_maps_to_dedicated_error(session_factory) -> None:
    fake = DeviceLlbot()
    fake.overrides[f"/plugins/{PLUGIN_ID}/config"] = httpx.Response(409, json={"success": False, "message": "rev"})
    with pytest.raises(DeviceConfigConflictError):
        await _device(fake, session_factory).change(NtqqProtocol.MACOS)


@pytest.mark.parametrize(
    ("path", "payload"),
    [
        ("/plugins", [{"id": "../etc", "name": NT_PACKAGE}]),
        ("/plugins", {"not": "a list"}),
        (f"/plugins/{PLUGIN_ID}/schema", {"effective": ["x"], "rev": "r"}),
        (f"/plugins/{PLUGIN_ID}/schema", {"effective": {"protocol": "linux"}, "rev": None}),
        (f"/plugins/{PLUGIN_ID}/schema", {"effective": {"blob": "x" * 20_000}, "rev": "r"}),
    ],
)
async def test_untrusted_plugin_data_is_refused(path: str, payload: object, session_factory) -> None:
    fake = DeviceLlbot()
    fake.overrides[path] = httpx.Response(200, json={"success": True, "data": payload})
    with pytest.raises(DeviceChangeRefusedError) as error:
        await _device(fake, session_factory).change(NtqqProtocol.MACOS)
    assert error.value.refusal == DeviceChangeRefusal.PLUGIN_UNAVAILABLE and fake.put_bodies == []


@pytest.mark.parametrize(
    "info",
    [[1, 2], {"mode": "direct", "online": "no"}, {"mode": 3, "online": False}, {"mode": "weird", "online": False}],
)
async def test_malformed_login_info_means_unavailable(info: object, session_factory) -> None:
    fake = DeviceLlbot()
    fake.overrides["/login-info"] = httpx.Response(200, json={"success": True, "data": info})
    assert (await _device(fake, session_factory).view()).is_available is False
    with pytest.raises(DeviceChangeRefusedError) as error:
        await _device(fake, session_factory).change(NtqqProtocol.MACOS)
    assert error.value.refusal == DeviceChangeRefusal.STATE_UNKNOWN


async def test_unknown_current_protocol_shown_as_unknown(session_factory) -> None:
    fake = DeviceLlbot()
    fake.protocol = "<script>x</script>"
    fake.supported = {"protocols": ["linux", 5, None, "x" * 500], "source": "sign-server"}
    view = await _device(fake, session_factory).view()
    assert view.current is None and view.current_label == "未知" and view.current_login_method is None
    assert not any(o.is_current for o in view.options)
    assert [o.protocol for o in view.options if o.is_selectable] == [NtqqProtocol.LINUX]


# ---------------- 账号密码登录：服务层 ----------------


def _password_service(fake: DeviceLlbot, session_factory, clock: FakeClock | None = None) -> QqPasswordLoginService:
    limiter = SlidingWindowLimiter(PASSWORD_LOGIN_MAX_ATTEMPTS, PASSWORD_LOGIN_WINDOW_SECONDS, 8, clock or FakeClock())
    return QqPasswordLoginService(_client(fake, _settings_service(session_factory)), limiter)


async def test_password_login_full_flow_without_leaking_password(caplog, session_factory) -> None:
    caplog.set_level(logging.DEBUG)
    fake = DeviceLlbot()
    fake.protocol = "ipad"
    service = _password_service(fake, session_factory)
    view = await service.start(UIN, QQ_LOGIN_PHRASE)
    assert fake.login_bodies == [{"uin": UIN, "password": QQ_LOGIN_PHRASE}]
    assert view.phase == PasswordLoginPhase.CAPTCHA
    relay = urlsplit(view.captcha_relay_url)
    assert f"{relay.scheme}://{relay.netloc}" == CAPTCHA_RELAY_ORIGIN
    assert parse_qs(relay.query)["verify_url"] == [CAPTCHA_URL]

    view = await service.submit_captcha(secrets.token_hex(8), secrets.token_hex(4))
    assert view.phase == PasswordLoginPhase.NEW_DEVICE_QR and view.new_device_qrcode == QRCODE
    view = await service.submit_new_device(secrets.token_hex(8))
    assert view.phase == PasswordLoginPhase.ONLINE
    assert QQ_LOGIN_PHRASE not in caplog.text and UIN not in caplog.text


async def test_password_login_rate_limited_per_account_and_globally(session_factory) -> None:
    fake = DeviceLlbot()
    fake.protocol = "iphone"
    clock = FakeClock()
    service = _password_service(fake, session_factory, clock)
    for _ in range(PASSWORD_LOGIN_MAX_ATTEMPTS):
        await service.start(UIN, QQ_LOGIN_PHRASE)
    with pytest.raises(PasswordLoginRateLimitedError) as error:
        await service.start(UIN, QQ_LOGIN_PHRASE)
    assert 0 < error.value.retry_after_seconds <= PASSWORD_LOGIN_WINDOW_SECONDS
    # 全局上限：换一个号也不行
    with pytest.raises(PasswordLoginRateLimitedError):
        await service.start("123456789", QQ_LOGIN_PHRASE)
    assert len(fake.login_bodies) == PASSWORD_LOGIN_MAX_ATTEMPTS
    clock.now += PASSWORD_LOGIN_WINDOW_SECONDS
    await service.start(UIN, QQ_LOGIN_PHRASE)


async def test_password_login_refused_for_qr_types_or_when_online(session_factory) -> None:
    fake = DeviceLlbot()
    with pytest.raises(PasswordLoginNotAllowedError):
        await _password_service(fake, session_factory).start(UIN, QQ_LOGIN_PHRASE)
    fake.protocol, fake.online_uin = "harmony", UIN
    with pytest.raises(PasswordLoginNotAllowedError):
        await _password_service(fake, session_factory).start(UIN, QQ_LOGIN_PHRASE)
    assert fake.login_bodies == []


@pytest.mark.parametrize(("uin", "phrase"), [("12", "x"), ("abc12345", "x"), (UIN, ""), (UIN, "x" * 65)])
async def test_password_login_validates_input(uin: str, phrase: str, session_factory) -> None:
    fake = DeviceLlbot()
    fake.protocol = "ipad"
    with pytest.raises(InvalidInputError):
        await _password_service(fake, session_factory).start(uin, phrase)
    assert fake.login_bodies == []


async def test_llbot_rejection_message_is_kept_for_display(session_factory) -> None:
    fake = DeviceLlbot()
    fake.protocol = "ipad"
    reason = "签名授权 Token 未配置或尚未验证通过" + "!" * 300
    fake.overrides["/password-login"] = httpx.Response(400, json={"success": False, "message": reason})
    service = _password_service(fake, session_factory)
    with pytest.raises(LlbotRequestError):
        await service.start(UIN, QQ_LOGIN_PHRASE)
    view = await service.view()
    assert view.error.startswith("签名授权 Token 未配置") and len(view.error) <= 200


@pytest.mark.parametrize(
    "state",
    [
        {"phase": "captcha", "captcha": {"url": "javascript:alert(1)"}},
        {"phase": "captcha", "captcha": {"url": "https://evil.example/qq.com"}},
        {"phase": "new_device_qr", "newDevice": {"qrPng": "data:text/html,x", "qrUrl": "http://accounts.qq.com/"}},
        {"phase": 7, "message": ["x"], "error": {"x": 1}},
        "not an object",
    ],
)
async def test_untrusted_login_state_is_sanitized(state: object, session_factory) -> None:
    fake = DeviceLlbot()
    fake.login_state = state
    view = await _password_service(fake, session_factory).view()
    assert view.captcha_relay_url == "" and view.new_device_qrcode == "" and view.new_device_link == ""
    assert isinstance(view.message, str) and isinstance(view.error, str)


async def test_new_device_link_must_be_https_qq(session_factory) -> None:
    fake = DeviceLlbot()
    fake.login_state = {"phase": "new_device_qr", "newDevice": {"jumpUrl": NEW_DEVICE_URL, "manualFallback": True}}
    view = await _password_service(fake, session_factory).view()
    assert view.new_device_link == NEW_DEVICE_URL and view.is_new_device_manual


@pytest.mark.parametrize(("ticket", "randstr"), [("", "a"), ("a b", "c"), ("a", "x" * 3000)])
async def test_captcha_input_validated(ticket: str, randstr: str, session_factory) -> None:
    with pytest.raises(InvalidInputError):
        await _password_service(DeviceLlbot(), session_factory).submit_captcha(ticket, randstr)


# ---------------- 取码失败：原因、退避与签名提示 ----------------


async def test_qrcode_failure_shows_reason_and_backs_off(session_factory) -> None:
    fake = DeviceLlbot()
    fake.qrcode_failure = "获取登录二维码失败"
    clock = FakeClock()
    service = QqLoginService(_client(fake, _settings_service(session_factory)), clock)
    view = await service.view()
    assert view.qrcode == "" and view.qrcode_error == "获取登录二维码失败" and not view.is_sign_rejected_suspected
    # 退避期内页面再加载不再向 LLBot 取码
    for _ in range(5):
        await service.view()
    assert fake.count("/login-qrcode") == 1
    # 手动「换一张」不受退避限制；连续失败两次后给出签名服务的排查提示
    with pytest.raises(LlbotRequestError):
        await service.refresh_qrcode()
    view = await service.view()
    assert fake.count("/login-qrcode") == 2 and view.is_sign_rejected_suspected
    clock.now += QRCODE_RETRY_BASE_SECONDS * 4
    fake.qrcode_failure = None
    view = await service.view()
    assert view.qrcode == QRCODE and view.qrcode_error == "" and not view.is_sign_rejected_suspected


async def test_nearly_expired_qrcode_is_not_shown(session_factory) -> None:
    fake = DeviceLlbot()
    fake.qrcode_expire = 1
    service = QqLoginService(_client(fake, _settings_service(session_factory)), FakeClock())
    view = await service.view()
    assert view.qrcode == "" and view.qrcode_expire_seconds == 0 and view.qrcode_error
    await service.view()
    assert fake.count("/login-qrcode") == 1


# ---------------- 页面 ----------------


@pytest.fixture
async def device_web(tmp_path: Path):
    fake = DeviceLlbot()
    settings = _settings(tmp_path)
    context = build_context(
        settings,
        notifiers=[RecordingNotifier()],
        llbot_http_client=httpx.AsyncClient(transport=httpx.MockTransport(fake)),
    )
    async with context.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    await ensure_owner(context.session_factory, settings)
    transport = httpx.ASGITransport(app=create_app(context))
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            await _login(client)
            yield client, fake
    finally:
        await context.close()


async def test_page_shows_current_type_options_and_reasons(device_web) -> None:
    client, _ = device_web
    page = (await client.get("/qq")).text
    # 当前类型可用：直接到「登录」，设备一步折叠成摘要
    assert 'data-current-step="login"' in page and "Linux 电脑 · 扫码登录" in page and 'action="/qq/device"' not in page
    page = (await client.get("/qq?step=device")).text
    assert "选择登录设备" in page and 'action="/qq/device"' in page
    assert "当前 Auth Token 不支持这个类型" in page and "断线补漏会失效" in page
    assert page.count("会与手机 QQ 互踢") == 2 and "未验证" in page
    assert 'value="watch" disabled' in page and 'value="linux" checked disabled' in page
    assert 'name="confirm"' in page and "style=" not in page and "onclick" not in page


async def test_page_online_and_not_direct_states(device_web) -> None:
    client, fake = device_web
    fake.online_uin = UIN
    page = (await client.get("/qq")).text
    assert "退出登录后才能更改" in page and 'action="/qq/device"' not in page
    fake.online_uin, fake.mode = "", "native"
    page = (await client.get("/qq?step=device")).text
    assert "当前登录方式不支持选择设备类型" in page and 'action="/qq/device"' not in page


async def test_page_survives_malformed_llbot_data(device_web) -> None:
    client, fake = device_web
    garbage = httpx.Response(200, json={"success": True, "data": [None, {"x": 1}]})
    for path in ("/login-info", "/direct/supported-protocols", "/login-state"):
        fake.overrides[path] = garbage
    response = await client.get("/qq?step=device")
    assert response.status_code == 200 and "暂时读不到 LLBot 的设备类型设置" in response.text


async def test_switch_form_requires_confirm_and_valid_type(device_web) -> None:
    client, fake = device_web
    token = await _csrf(client, "/qq")
    response = await client.post("/qq/device", data={"csrf_token": token, "protocol": "macos"})
    assert response.headers["location"] == "/qq?device_notice=confirm_required" and fake.put_bodies == []
    response = await client.post("/qq/device", data={"csrf_token": token, "protocol": "symbian", "confirm": "yes"})
    assert response.headers["location"] == "/qq?device_notice=invalid"
    response = await client.post("/qq/device", data={"csrf_token": token, "protocol": "watch", "confirm": "yes"})
    assert response.headers["location"] == "/qq?device_notice=token_unsupported"
    response = await client.post("/qq/device", data={"csrf_token": token, "protocol": "macos", "confirm": "yes"})
    assert response.headers["location"] == "/qq?device_notice=changed" and fake.protocol == "macos"
    page = (await client.get("/qq?device_notice=changed")).text
    assert "设备类型已切换" in page and 'id="qq-step-device" data-status="done" data-expanded' in page


async def test_password_type_page_flow(device_web) -> None:
    client, fake = device_web
    fake.protocol = "ipad"
    page = (await client.get("/qq")).text
    assert 'action="/qq/password-login"' in page and 'type="password"' in page and "风控" in page
    assert 'action="/qq/qrcode/refresh"' not in page and fake.count("/login-qrcode") == 0

    token = await _csrf(client, "/qq")
    form = {"csrf_token": token, "uin": UIN, "password": QQ_LOGIN_PHRASE}
    response = await client.post("/qq/password-login", data=form)
    location = response.headers["location"]
    assert location == "/qq?password_notice=submitted" and QQ_LOGIN_PHRASE not in location
    page = (await client.get(location)).text
    assert QQ_LOGIN_PHRASE not in page and UIN not in page
    assert CAPTCHA_RELAY_ORIGIN in page and 'target="_blank"' in page and "data-password-poll" in page
    assert (await client.get("/qq/password-login/status")).json() == {"phase": "captcha"}

    captcha = {"csrf_token": token, "ticket": secrets.token_hex(8), "randstr": secrets.token_hex(4)}
    response = await client.post("/qq/password-login/captcha", data=captcha)
    assert response.headers["location"] == "/qq?password_notice=captcha_submitted"
    page = (await client.get("/qq")).text
    assert f'src="{QRCODE}"' in page and 'action="/qq/password-login/new-device"' in page
    response = await client.post("/qq/password-login/cancel", data={"csrf_token": token})
    assert response.headers["location"] == "/qq?password_notice=cancelled"


async def test_password_login_rate_limit_page(device_web) -> None:
    client, fake = device_web
    fake.protocol = "iphone"
    token = await _csrf(client, "/qq")
    form = {"csrf_token": token, "uin": UIN, "password": QQ_LOGIN_PHRASE}
    for _ in range(PASSWORD_LOGIN_MAX_ATTEMPTS):
        await client.post("/qq/password-login", data=form)
    location = (await client.post("/qq/password-login", data=form)).headers["location"]
    assert location.startswith("/qq?password_notice=rate_limited&retry_after=")
    fake.login_state = {"phase": "idle"}
    assert "分钟后再试" in (await client.get(location)).text


async def test_qrcode_failure_page_shows_reason_and_log_hint(device_web) -> None:
    client, fake = device_web
    fake.qrcode_failure = "获取登录二维码失败"
    page = (await client.get("/qq")).text
    assert "获取登录二维码失败" in page and "logs --tail 50 llbot" in page
    assert "签名服务拒绝了请求" not in page
    token = await _csrf(client, "/qq")
    await client.post("/qq/qrcode/refresh", data={"csrf_token": token})
    page = (await client.get("/qq")).text
    assert "签名服务拒绝了请求" in page and 'href="/qq?step=token#qq-step-token">第 2 步</a>更换' in page


def _expanded_steps(page: str) -> list[str]:
    return EXPANDED_STEP_PATTERN.findall(page)


async def test_login_step_for_qr_and_password_types(device_web) -> None:
    client, fake = device_web
    page = (await client.get("/qq")).text
    assert _expanded_steps(page) == ["login"] and 'action="/qq/qrcode/refresh"' in page and "登录过的账号" in page
    fake.protocol = "ipad"
    page = (await client.get("/qq")).text
    assert _expanded_steps(page) == ["login"] and 'action="/qq/password-login"' in page and "登录过的账号" in page


async def test_llbot_unusable_stages_hide_device_and_login(device_web) -> None:
    client, fake = device_web
    # LLBot 已有别的口令、看板没有：需要管理口令
    fake.plain = secrets.token_hex(8)
    page = (await client.get("/qq")).text
    assert _expanded_steps(page) == ["connect"] and "需要填写 LLBot 的管理口令" in page
    assert 'action="/qq/device"' not in page and 'action="/qq/qrcode/refresh"' not in page
    # 锁定：不再向 LLBot 发请求，也不显示设备类型与登录
    fake.lock_now()
    page = (await client.get("/qq")).text
    assert "管理接口已锁定" in page and _expanded_steps(page) == ["connect"]
    assert 'id="qq-step-device" data-status="locked"' in page
    sent = len(fake.requests)
    await client.get("/qq")
    assert len(fake.requests) == sent


async def test_rejected_password_stage_hides_device_and_login(device_web) -> None:
    client, fake = device_web
    await client.get("/qq")
    fake.plain = secrets.token_hex(8)
    page = (await client.get("/qq")).text
    assert "LLBot 拒绝了当前的管理口令" in page and _expanded_steps(page) == ["connect"]
    assert 'action="/qq/device"' not in page
    assert fake.total_wrong == 1


async def test_new_routes_need_csrf_and_login_and_keep_csp(device_web) -> None:
    client, _ = device_web
    routes = (
        "/qq/device",
        "/qq/password-login",
        "/qq/password-login/captcha",
        "/qq/password-login/new-device",
        "/qq/password-login/cancel",
    )
    for path in routes:
        assert (await client.post(path, data={"csrf_token": "x"})).status_code in (403, 422), path
    assert (await client.get("/qq")).headers["content-security-policy"] == SECURITY_HEADERS[CSP_HEADER]
    assert (await client.get("/settings")).headers["content-security-policy"] == SECURITY_HEADERS[CSP_HEADER]
    client.cookies.clear()
    assert (await client.get("/qq/password-login/status")).headers["location"] == "/login"
