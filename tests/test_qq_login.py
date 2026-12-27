"""QQ 接入：LLBot 管理口令（来源、被拒不重试、锁定）、Auth Token 保存与更换、扫码与换号，以及看板页面。"""

import hashlib
import json
import logging
import math
import secrets
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select

from note_cue.api.app import create_app
from note_cue.app_context import AppContext, build_context
from note_cue.consts.llbot_consts import QqLoginStage, WebuiPasswordSource
from note_cue.consts.slot_consts import LEGACY_SLOT_ID
from note_cue.consts.time_consts import MILLIS_PER_MINUTE
from note_cue.manager.llbot_client import (
    LlbotClient,
    LlbotGateway,
    LlbotLockedError,
    LlbotPasswordRejectedError,
    LlbotPasswordRequiredError,
    WebuiPasswordFile,
)
from note_cue.manager.secret_box import SecretBox
from note_cue.model.orm import Base, QqSlot
from note_cue.service.qq_login_service import QqLoginService
from note_cue.service.slot_password_store import SlotPasswordStore
from tests.test_notify_service import RecordingNotifier
from tests.test_web import _csrf, _login, _settings, ensure_owner

UIN = "1234567890"
OTHER_UIN = "987654321"
QRCODE = (
    "data:image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)
BASE_URL = "http://llbot.test"
INSTANCE_PREFIX = "/i/default/api"
# 测试用的 Auth Token、WebUI 口令与会话密钥在运行时随机生成，仓库里不出现凭据字面量
AUTH_TOKEN = secrets.token_hex(16)
NEW_AUTH_TOKEN = secrets.token_hex(16)
OWNED_PLAIN = secrets.token_hex(8)
OTHER_PLAIN = secrets.token_hex(8)
BOX_MATERIAL = secrets.token_hex(16)
OTHER_BOX_MATERIAL = secrets.token_hex(16)
SECRET_FIELD = "session_secret"
FAILURES_BEFORE_LOCK = 4
LOCK_MINUTES = 60
START_MILLIS = 1_800_000_000_000
MISSING_FILE = Path("/nonexistent/webui_token.txt")


class FakeClock:
    """可拨动的毫秒时钟，LLBot 假实现与客户端共用。"""

    def __init__(self) -> None:
        self.now = START_MILLIS

    def __call__(self) -> int:
        return self.now

    def advance_minutes(self, minutes: int) -> None:
        self.now += minutes * MILLIS_PER_MINUTE


class FakeLlbot:
    """按 LLBot 9.0.13 的 ``GatewayAuth.check`` 模拟 WebUI 鉴权。

    - 没设过口令：401 unset；``/api/set-token`` 在没有口令时直接设置，有口令时先过同样的检查。
    - 锁定中：403 locked，响应体带 ``locked`` 与 ``remainingMinutes``；锁定期间的请求不延长锁定。
    - 没带口令：403 required，不计错误。
    - 口令错：403 wrong，响应体带 ``remainingAttempts``；连续 4 次错锁 1 小时（不分来源）。
    - 口令对：清零连续错误计数。

    ``plain`` 是 LLBot 当前的口令；``total_wrong`` 是累计的错误次数（不随锁定清零）。
    """

    def __init__(self, plain: str | None = None, clock: FakeClock | None = None) -> None:
        self.plain = plain
        self.clock = clock or FakeClock()
        self.failures = 0
        self.total_wrong = 0
        self.locked_until = 0
        self.auth_token = ""
        self.validation = "idle"
        self.online_uin = ""
        self.known_uins = [UIN, OTHER_UIN]
        self.rejects_auth_token = False
        self.requests: list[str] = []
        self.presented: list[str] = []

    def lock_now(self) -> None:
        self.failures = FAILURES_BEFORE_LOCK
        self.locked_until = self.clock() + LOCK_MINUTES * MILLIS_PER_MINUTE

    @staticmethod
    def _refuse(status: int, reason: str, **body: object) -> httpx.Response:
        return httpx.Response(
            status, json={"success": False, "message": reason, **body}, headers={"x-webui-auth": reason}
        )

    def _check(self, presented: str) -> httpx.Response | None:
        if not self.plain:
            return self._refuse(401, "unset")
        now = self.clock()
        if self.locked_until:
            if now < self.locked_until:
                minutes = math.ceil((self.locked_until - now) / MILLIS_PER_MINUTE)
                return self._refuse(403, "locked", locked=True, remainingMinutes=minutes)
            self.failures = 0
            self.locked_until = 0
        if not presented:
            return self._refuse(403, "required")
        if presented != hashlib.sha256(self.plain.encode()).hexdigest():
            self.failures += 1
            self.total_wrong += 1
            if self.failures >= FAILURES_BEFORE_LOCK:
                self.locked_until = now + LOCK_MINUTES * MILLIS_PER_MINUTE
                return self._refuse(403, "locked", locked=True, remainingMinutes=LOCK_MINUTES)
            return self._refuse(403, "wrong", remainingAttempts=FAILURES_BEFORE_LOCK - self.failures)
        self.failures = 0
        return None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.requests.append(f"{request.method} {path}")
        presented = request.headers.get("x-webui-token", "")
        self.presented.append(presented)
        if path == "/api/set-token":
            refusal = self._check(presented) if self.plain else None
            if refusal is not None:
                return refusal
            self.plain = json.loads(request.content)["token"]
            return httpx.Response(200, json={"success": True})
        refusal = self._check(presented)
        if refusal is not None:
            return refusal
        return self._route(request, path.removeprefix(INSTANCE_PREFIX))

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
            if self.rejects_auth_token:
                return httpx.Response(400, json={"success": False, "message": "Auth Token 不能为空"})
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


def _down(_request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("down")


def _password_store(session_factory, material: str = BOX_MATERIAL) -> SlotPasswordStore:
    """0 号槽位的口令仓库（那一行由 ``session_factory`` 夹具建好）。"""
    return SlotPasswordStore(session_factory, SecretBox(material), LEGACY_SLOT_ID, material)


def _client(
    fake: FakeLlbot,
    settings: SlotPasswordStore,
    source_file: Path = MISSING_FILE,
    transport: httpx.MockTransport | None = None,
) -> LlbotClient:
    """模拟一个新进程里的客户端：只共享库和口令文件，不共享内存状态。"""
    http = httpx.AsyncClient(transport=transport or httpx.MockTransport(fake))
    return LlbotClient(LlbotGateway(BASE_URL, settings, WebuiPasswordFile(source_file), http, clock=fake.clock))


async def _stored_cipher(session_factory) -> str | None:
    async with session_factory() as session:
        return await session.scalar(select(QqSlot.webui_password_cipher).where(QqSlot.id == LEGACY_SLOT_ID))


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


# ---- 客户端：口令来源、优先级与生成 ----


async def test_unset_llbot_gets_generated_password_and_stores_it(session_factory) -> None:
    fake = FakeLlbot()
    settings = _password_store(session_factory)
    assert (await _client(fake, settings).get_auth_token_status())["hasToken"] is False
    stored = await settings.load_llbot_password()
    assert fake.plain and stored.value == fake.plain and stored.source == WebuiPasswordSource.GENERATED
    cipher = await _stored_cipher(session_factory)
    assert cipher and fake.plain not in cipher
    assert fake.total_wrong == 0
    # 已存过就不再生成、不覆盖
    assert await settings.save_generated_llbot_password(OTHER_PLAIN) is False
    assert await _stored_cipher(session_factory) == cipher


async def test_fresh_db_and_password_protected_llbot_sends_no_guess(session_factory) -> None:
    fake = FakeLlbot(OWNED_PLAIN)
    for _ in range(3):
        with pytest.raises(LlbotPasswordRequiredError):
            await _client(fake, _password_store(session_factory)).get_auth_token_status()
    assert fake.total_wrong == 0 and fake.presented == ["", "", ""]
    assert await _stored_cipher(session_factory) is None


async def test_file_source_is_used_and_reread_on_change(session_factory, tmp_path: Path) -> None:
    source_file = _write(tmp_path / "webui_token.txt", f"  {OWNED_PLAIN}\n")
    fake = FakeLlbot(OWNED_PLAIN)
    client = _client(fake, _password_store(session_factory), source_file)
    await client.get_auth_token_status()
    assert (await client.password_status()).source == WebuiPasswordSource.FILE

    # LLBot 的口令改了（文件随之更新）：按 mtime/大小变化重读
    fake.plain = OTHER_PLAIN + "z"
    _write(source_file, fake.plain)
    await client.get_auth_token_status()
    assert fake.total_wrong == 0
    assert await _stored_cipher(session_factory) is None


@pytest.mark.parametrize("content", [b"", b"   \n", b"\xff\xfe", b"a" * 5000])
async def test_unusable_file_counts_as_missing(session_factory, tmp_path: Path, content: bytes) -> None:
    source_file = tmp_path / "webui_token.txt"
    source_file.write_bytes(content)
    fake = FakeLlbot(OWNED_PLAIN)
    with pytest.raises(LlbotPasswordRequiredError):
        await _client(fake, _password_store(session_factory), source_file).get_auth_token_status()
    assert fake.total_wrong == 0


async def test_dashboard_password_takes_priority_over_file(session_factory, tmp_path: Path) -> None:
    source_file = _write(tmp_path / "webui_token.txt", OTHER_PLAIN)
    fake = FakeLlbot(OWNED_PLAIN)
    settings = _password_store(session_factory)
    await settings.update_password(OWNED_PLAIN)
    client = _client(fake, settings, source_file)
    await client.get_auth_token_status()
    assert (await client.password_status()).source == WebuiPasswordSource.DASHBOARD
    assert fake.total_wrong == 0


async def test_rejected_dashboard_password_falls_back_to_file(session_factory, tmp_path: Path) -> None:
    source_file = _write(tmp_path / "webui_token.txt", OWNED_PLAIN)
    fake = FakeLlbot(OWNED_PLAIN)
    settings = _password_store(session_factory)
    await settings.update_password(OTHER_PLAIN)
    for _ in range(3):
        await _client(fake, settings, source_file).get_auth_token_status()
    # 看板口令只试过一次；之后直接用文件里的口令
    assert fake.total_wrong == 1
    status = await _client(fake, settings, source_file).password_status()
    assert status.source == WebuiPasswordSource.FILE and status.is_stored_rejected


async def test_rejected_password_is_not_retried_by_new_processes(session_factory) -> None:
    fake = FakeLlbot(OWNED_PLAIN)
    settings = _password_store(session_factory)
    await settings.update_password(OTHER_PLAIN)
    for _ in range(5):
        with pytest.raises(LlbotPasswordRejectedError):
            await _client(fake, _password_store(session_factory)).get_auth_token_status()
    assert fake.total_wrong == 1
    # 库里存的是 HMAC 指纹，不是发给 LLBot 的 SHA-256 摘要
    async with session_factory() as session:
        stored = await session.scalar(select(QqSlot.rejected_stored_fingerprint).where(QqSlot.id == LEGACY_SLOT_ID))
    assert stored and stored != hashlib.sha256(OTHER_PLAIN.encode()).hexdigest()

    # 重新填写正确的口令：被接受，被拒记录随之清掉
    await settings.update_password(OWNED_PLAIN)
    await _client(fake, settings).get_auth_token_status()
    assert (await settings.load_llbot_password()).rejected == {}
    assert fake.total_wrong == 1


async def test_rejection_cleared_when_file_password_later_accepted(session_factory, tmp_path: Path) -> None:
    source_file = _write(tmp_path / "webui_token.txt", OTHER_PLAIN)
    fake = FakeLlbot(OWNED_PLAIN)
    settings = _password_store(session_factory)
    for _ in range(3):
        with pytest.raises(LlbotPasswordRejectedError):
            await _client(fake, settings, source_file).get_auth_token_status()
    assert (await settings.load_llbot_password()).rejected and fake.total_wrong == 1
    # 文件里的口令变了（来源变化）才会再试；被接受后指纹清掉
    _write(source_file, OWNED_PLAIN + "\n")
    await _client(fake, settings, source_file).get_auth_token_status()
    assert (await settings.load_llbot_password()).rejected == {}
    assert fake.total_wrong == 1


async def test_unreadable_stored_password_is_kept_and_not_replaced(session_factory) -> None:
    fake = FakeLlbot()
    await _client(fake, _password_store(session_factory)).get_auth_token_status()
    cipher = await _stored_cipher(session_factory)

    # SESSION_SECRET 换了：解不开，不生成、不覆盖、不发送
    other = _password_store(session_factory, OTHER_BOX_MATERIAL)
    client = _client(fake, other)
    with pytest.raises(LlbotPasswordRequiredError):
        await client.get_auth_token_status()
    assert await _stored_cipher(session_factory) == cipher and fake.total_wrong == 0
    status = await client.password_status()
    assert status.is_stored_unreadable and status.has_stored and status.source == WebuiPasswordSource.UNSET

    # LLBot 恰好也没有口令时同样不生成
    fake.plain = None
    with pytest.raises(LlbotPasswordRequiredError):
        await _client(fake, other).get_auth_token_status()
    assert await _stored_cipher(session_factory) == cipher and fake.plain is None

    # 只有看板上重新填写才覆盖
    await other.update_password(OWNED_PLAIN)
    assert await _stored_cipher(session_factory) != cipher


# ---- 客户端：锁定与拒绝原因 ----


async def test_locked_llbot_gets_no_requests_until_unlock(session_factory) -> None:
    fake = FakeLlbot(OWNED_PLAIN)
    fake.lock_now()
    fake.clock.advance_minutes(20)
    settings = _password_store(session_factory)
    await settings.update_password(OWNED_PLAIN)
    client = _client(fake, settings)
    with pytest.raises(LlbotLockedError) as caught:
        await client.get_auth_token_status()
    assert caught.value.remaining_minutes == 40
    sent = len(fake.requests)
    for _ in range(5):
        fake.clock.advance_minutes(7)
        with pytest.raises(LlbotLockedError):
            await client.get_auth_token_status()
    assert len(fake.requests) == sent
    assert (await client.password_status()).locked_minutes == 5

    fake.clock.advance_minutes(5)
    assert (await client.get_auth_token_status())["hasToken"] is False
    assert len(fake.requests) == sent + 1 and fake.total_wrong == 0


async def test_lock_triggered_by_wrong_attempt_stops_further_requests(session_factory) -> None:
    fake = FakeLlbot(OWNED_PLAIN)
    fake.failures = FAILURES_BEFORE_LOCK - 1
    settings = _password_store(session_factory)
    await settings.update_password(OTHER_PLAIN)
    client = _client(fake, settings)
    with pytest.raises(LlbotLockedError) as caught:
        await client.get_auth_token_status()
    assert caught.value.remaining_minutes == LOCK_MINUTES
    sent = len(fake.requests)
    with pytest.raises(LlbotLockedError):
        await client.get_auth_token_status()
    assert len(fake.requests) == sent


@pytest.mark.parametrize("remaining", [0, 61, "5", True, None, 2.5])
async def test_invalid_remaining_minutes_fall_back_to_one_hour(session_factory, remaining: object) -> None:
    def locked(_request: httpx.Request) -> httpx.Response:
        body = {"success": False, "locked": True, "remainingMinutes": remaining}
        return httpx.Response(403, json=body, headers={"x-webui-auth": "locked"})

    settings = _password_store(session_factory)
    await settings.update_password(OWNED_PLAIN)
    client = _client(FakeLlbot(), settings, transport=httpx.MockTransport(locked))
    with pytest.raises(LlbotLockedError) as caught:
        await client.get_auth_token_status()
    assert caught.value.remaining_minutes == LOCK_MINUTES


async def test_unknown_refusal_reason_counts_as_rejection(session_factory) -> None:
    presented: list[str] = []

    def odd(request: httpx.Request) -> httpx.Response:
        presented.append(request.headers.get("x-webui-token", ""))
        return httpx.Response(403, json={"success": False}, headers={"x-webui-auth": "something-new"})

    settings = _password_store(session_factory)
    await settings.update_password(OWNED_PLAIN)
    for _ in range(3):
        with pytest.raises(LlbotPasswordRejectedError):
            await _client(FakeLlbot(), settings, transport=httpx.MockTransport(odd)).get_auth_token_status()
    # 只有第一次带了口令；之后都是不带口令的探测
    assert [bool(value) for value in presented] == [True, False, False, False]


async def test_password_material_never_logged(session_factory, tmp_path: Path, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    source_file = _write(tmp_path / "webui_token.txt", OWNED_PLAIN)
    fake = FakeLlbot(OWNED_PLAIN)
    settings = _password_store(session_factory)
    await settings.update_password(OTHER_PLAIN)
    await _client(fake, settings, source_file).get_auth_token_status()
    # 换了会话密钥：库里的口令解不开，只记一条不含内容的警告
    with pytest.raises(LlbotPasswordRequiredError):
        await _client(FakeLlbot(), _password_store(session_factory, OTHER_BOX_MATERIAL)).get_auth_token_status()
    material = [OWNED_PLAIN, OTHER_PLAIN]
    material += [hashlib.sha256(value.encode()).hexdigest() for value in material]
    assert caplog.records
    for record in caplog.records:
        assert not any(value in record.getMessage() for value in material), record.getMessage()


# ---- 服务：登录流程 ----


async def test_login_flow_token_scan_quick_login_logout(session_factory) -> None:
    fake = FakeLlbot()
    client = _client(fake, _password_store(session_factory))
    service = QqLoginService(client)
    assert (await service.view()).stage == QqLoginStage.NEED_AUTH_TOKEN

    await client.set_auth_token(AUTH_TOKEN)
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


async def test_unexpected_qrcode_payload_is_dropped(session_factory) -> None:
    fake = FakeLlbot()
    fake.auth_token, fake.validation = AUTH_TOKEN, "valid"
    original = fake._route

    def evil_route(request: httpx.Request, path: str) -> httpx.Response:
        if path == "/login-qrcode":
            return httpx.Response(200, json={"success": True, "data": {"pngBase64QrcodeData": "javascript:alert(1)"}})
        return original(request, path)

    fake._route = evil_route
    assert (await QqLoginService(_client(fake, _password_store(session_factory))).view()).qrcode == ""


async def test_unreachable_required_rejected_and_locked_stages(session_factory) -> None:
    settings = _password_store(session_factory)
    down = _client(FakeLlbot(), settings, transport=httpx.MockTransport(_down))
    assert (await QqLoginService(down).view()).stage == QqLoginStage.UNREACHABLE

    fake = FakeLlbot(OTHER_PLAIN)
    assert (await QqLoginService(_client(fake, settings)).view()).stage == QqLoginStage.WEBUI_PASSWORD_REQUIRED
    await settings.update_password(OWNED_PLAIN)
    view = await QqLoginService(_client(fake, settings)).view()
    assert view.stage == QqLoginStage.WEBUI_PASSWORD_REJECTED and view.password.is_stored_rejected
    assert fake.total_wrong == 1

    fake.lock_now()
    view = await QqLoginService(_client(fake, settings)).view()
    assert view.stage == QqLoginStage.WEBUI_LOCKED and view.locked_minutes == LOCK_MINUTES


# ---- 看板页面 ----


@dataclass
class QqWeb:
    client: httpx.AsyncClient
    fake: FakeLlbot
    context: AppContext


@pytest.fixture
def source_file(tmp_path: Path) -> Path:
    return tmp_path / "llbot" / "webui_token.txt"


async def _open_web(
    tmp_path: Path, fake: FakeLlbot, source_file: Path, material: str | None = None
) -> AsyncIterator[QqWeb]:
    """起一个看板进程（新的 context，同一个库文件）。"""
    overrides = {SECRET_FIELD: material} if material else {}
    settings = _settings(tmp_path, llbot_webui_password_file=source_file, **overrides)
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
            yield QqWeb(client, fake, context)
    finally:
        await context.close()


@pytest.fixture
async def qq_web(tmp_path: Path, source_file: Path):
    async for web in _open_web(tmp_path, FakeLlbot(), source_file):
        yield web


def _replace_transport(web: QqWeb, handler) -> None:
    """换掉看板进程里 LLBot 客户端的传输层（模拟 LLBot 换了状态或停机）。"""
    gateway = web.context.tenants.require(web.context.operator_id).llbot.gateway
    gateway._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_fresh_db_with_password_protected_llbot_never_counts_errors(tmp_path: Path, source_file: Path) -> None:
    fake = FakeLlbot(OWNED_PLAIN)
    for _ in range(3):
        async for web in _open_web(tmp_path, fake, source_file):
            for _ in range(3):
                page = (await web.client.get("/qq")).text
                assert (await web.client.get("/qq/status")).json() == {"stage": "webui_password_required"}
            assert "需要填写 LLBot 的管理口令" in page and 'action="/qq/password"' in page
    assert fake.total_wrong == 0


async def test_rejected_password_not_retried_across_restarts(tmp_path: Path, source_file: Path) -> None:
    fake = FakeLlbot(OWNED_PLAIN)
    async for web in _open_web(tmp_path, fake, source_file):
        token = await _csrf(web.client, "/qq")
        await web.client.post("/qq/password", data={"csrf_token": token, "password": OTHER_PLAIN})
        await web.client.get("/qq")
    for _ in range(3):
        async for web in _open_web(tmp_path, fake, source_file):
            for _ in range(3):
                assert (await web.client.get("/qq/status")).json() == {"stage": "webui_password_rejected"}
    assert fake.total_wrong == 1


async def test_locked_llbot_page_stops_requests(tmp_path: Path, source_file: Path) -> None:
    _write(source_file, OWNED_PLAIN)
    fake = FakeLlbot(OWNED_PLAIN)
    fake.lock_now()
    async for web in _open_web(tmp_path, fake, source_file):
        await web.client.get("/qq")
        sent = len(fake.requests)
        for _ in range(3):
            assert (await web.client.get("/qq/status")).json() == {"stage": "webui_locked"}
            page = (await web.client.get("/qq")).text
        assert len(fake.requests) == sent
        assert "剩余约 60 分钟" in page and "docker compose --profile llbot restart llbot" in page
        assert "重启后 QQ 可能需要重新登录" in page and "data-qq-poll" in page
        # 锁定期间表单照常可用：只存库，不发请求
        token = await _csrf(web.client, "/qq")
        response = await web.client.post("/qq/password", data={"csrf_token": token, "password": OWNED_PLAIN})
        assert response.headers["location"] == "/qq?notice=password_saved" and len(fake.requests) == sent
    assert fake.total_wrong == 0


async def test_unreadable_secret_page_keeps_cipher(tmp_path: Path, source_file: Path) -> None:
    fake = FakeLlbot()
    async for web in _open_web(tmp_path, fake, source_file):
        await web.client.get("/qq")
        cipher = await _stored_cipher(web.context.session_factory)
    assert cipher and fake.plain
    async for web in _open_web(tmp_path, fake, source_file, OTHER_BOX_MATERIAL * 2):
        page = (await web.client.get("/qq")).text
        assert "保存的口令无法解密（SESSION_SECRET 变过），请重新填写，或改回原来的 SESSION_SECRET" in page
        assert 'action="/qq/password/clear"' in page
        assert await _stored_cipher(web.context.session_factory) == cipher
    assert fake.total_wrong == 0


async def test_password_card_sources_and_clear(tmp_path: Path, source_file: Path) -> None:
    _write(source_file, OWNED_PLAIN)
    fake = FakeLlbot(OWNED_PLAIN)
    async for web in _open_web(tmp_path, fake, source_file):
        client = web.client
        page = (await client.get("/qq")).text
        # 连得上时第 1 步折叠成摘要，回看才展开管理口令
        assert 'id="qq-step-connect" data-status="done"' in page and "管理口令：自动读取文件" in page
        assert 'action="/qq/password"' not in page
        page = (await client.get("/qq?step=connect")).text
        assert "LLBot 管理口令" in page and "自动读取文件" in page and 'action="/qq/password/clear"' not in page

        token = await _csrf(client, "/qq")
        await client.post("/qq/password", data={"csrf_token": token, "password": OTHER_PLAIN})
        assert "管理口令有需要处理的提示" in (await client.get("/qq")).text
        page = (await client.get("/qq?step=connect")).text
        assert "看板保存的口令已被 LLBot 拒绝，当前使用自动读取的口令" in page
        assert 'action="/qq/password/clear"' in page

        response = await client.post("/qq/password/clear", data={"csrf_token": token})
        assert response.headers["location"] == "/qq?notice=password_cleared"
        assert (await web.context.gateways.password_store(LEGACY_SLOT_ID).load_llbot_password()).value == ""
        page = (await client.get("/qq?step=connect")).text
        assert "自动读取文件" in page and "已被 LLBot 拒绝" not in page

        await client.post("/qq/password", data={"csrf_token": token, "password": OWNED_PLAIN})
        page = (await client.get("/qq?step=connect")).text
        assert "看板填写" in page
        for value in (OWNED_PLAIN, OTHER_PLAIN, hashlib.sha256(OWNED_PLAIN.encode()).hexdigest()):
            assert value not in page
    assert fake.total_wrong == 1


async def test_password_card_generated_and_unset(qq_web) -> None:
    page = (await qq_web.client.get("/qq")).text
    assert "notice·cue 生成" in page and qq_web.fake.plain not in page

    _replace_transport(qq_web, FakeLlbot(OWNED_PLAIN))
    token = await _csrf(qq_web.client, "/qq")
    await qq_web.client.post("/qq/password/clear", data={"csrf_token": token})
    page = (await qq_web.client.get("/qq")).text
    assert "未配置" in page and "notice·cue 不会去猜" in page and "需要填写 LLBot 的管理口令" in page


async def test_qq_page_flow(qq_web) -> None:
    client, fake = qq_web.client, qq_web.fake
    page = (await client.get("/qq")).text
    assert "Auth Token" in page and page.count('action="/qq/token"') == 1
    assert "还没有填写" in page and "auth.luckylillia.com" in page and 'data-current-step="token"' in page
    assert (await client.get("/qq/status")).json() == {"stage": "need_auth_token"}

    token = await _csrf(client, "/qq")
    response = await client.post("/qq/token", data={"csrf_token": token, "auth_token": AUTH_TOKEN})
    assert response.headers["location"] == "/qq?notice=token_submitted" and fake.auth_token == AUTH_TOKEN

    page = (await client.get("/qq")).text
    assert AUTH_TOKEN not in page and fake.plain not in page
    assert f'src="{QRCODE}"' in page and "data-qq-poll" in page
    assert UIN not in page and OTHER_UIN not in page and f"*{UIN[-4:]}" in page
    # Token 有效：第 2 步折叠为摘要，回看时才出现更换表单
    assert 'action="/qq/token"' not in page and "Auth Token 有效" in page
    page = (await client.get("/qq?step=token")).text
    assert page.count('action="/qq/token"') == 1 and "更换 Token" in page

    response = await client.post("/qq/quick-login", data={"csrf_token": token, "index": "0"})
    assert response.headers["location"] == "/qq?notice=quick_login_started" and fake.online_uin == UIN
    page = (await client.get("/qq")).text
    assert "已登录" in page and UIN not in page and "data-qq-poll" not in page
    assert 'data-current-step="done"' in page and 'action="/qq/logout"' in page and 'href="/groups"' in page
    assert 'name="confirm_replace"' in page and "不会断开当前登录" in page and page.count('action="/qq/token"') == 1

    response = await client.post("/qq/logout", data={"csrf_token": token})
    assert response.headers["location"] == "/qq?notice=logged_out" and fake.online_uin == ""


async def test_auth_token_replace_while_online_needs_confirmation(qq_web) -> None:
    client, fake = qq_web.client, qq_web.fake
    fake.auth_token, fake.validation, fake.online_uin = AUTH_TOKEN, "valid", UIN
    token = await _csrf(client, "/qq")
    response = await client.post("/qq/token", data={"csrf_token": token, "auth_token": NEW_AUTH_TOKEN})
    assert response.headers["location"] == "/qq?notice=confirm_required" and fake.auth_token == AUTH_TOKEN

    data = {"csrf_token": token, "auth_token": NEW_AUTH_TOKEN, "confirm_replace": "on"}
    response = await client.post("/qq/token", data=data)
    assert response.headers["location"] == "/qq?notice=token_submitted" and fake.auth_token == NEW_AUTH_TOKEN
    assert fake.online_uin == UIN


async def test_auth_token_rejected_by_llbot_is_kept_for_retry(qq_web) -> None:
    client, fake = qq_web.client, qq_web.fake
    fake.auth_token, fake.validation = AUTH_TOKEN, "valid"
    fake.rejects_auth_token = True
    token = await _csrf(client, "/qq")
    response = await client.post("/qq/token", data={"csrf_token": token, "auth_token": NEW_AUTH_TOKEN})
    # note-cue 已经存下，只是这个 LLBot 还没换上：页面写明会自动重试
    assert response.headers["location"] == "/qq?account_notice=token_pending" and fake.auth_token == AUTH_TOKEN
    page = (await client.get("/qq?account_notice=token_pending&step=token")).text
    assert "notice·cue 会自动重试" in page and NEW_AUTH_TOKEN not in page
    fake.rejects_auth_token = False
    assert await qq_web.context.qq_tokens.retry_pending() == 1 and fake.auth_token == NEW_AUTH_TOKEN


async def test_auth_token_card_shows_invalid_state_and_escapes_message(qq_web) -> None:
    client, fake = qq_web.client, qq_web.fake
    fake.auth_token = AUTH_TOKEN
    original = fake._route

    def with_message(request: httpx.Request, path: str) -> httpx.Response:
        if path == "/auth-token/status":
            data = {"online": False, "hasToken": True, "validation": "invalid", "message": "<b>坏</b>" + "x" * 500}
            return httpx.Response(200, json={"success": True, "data": data})
        return original(request, path)

    fake._route = with_message
    page = (await client.get("/qq")).text
    assert (
        "无效" in page
        and 'data-current-step="token"' in page
        and "&lt;b&gt;坏&lt;/b&gt;" in page
        and "<b>坏</b>" not in page
    )
    assert "x" * 300 not in page and page.count('action="/qq/token"') == 1


async def test_login_error_is_shown_masked_on_the_login_step(qq_web) -> None:
    """Token 有效而登录被拒（例如绑定的 QQ 数已满）：原因显示在「登录」这一步，里面的 QQ 号打码。"""
    client, fake = qq_web.client, qq_web.fake
    fake.auth_token = AUTH_TOKEN
    original = fake._route

    def with_error(request: httpx.Request, path: str) -> httpx.Response:
        if path == "/auth-token/status":
            data = {
                "online": False,
                "hasToken": True,
                "validation": "valid",
                "loginError": f"{UIN} 可用 QQ 数量已达上限",
            }
            return httpx.Response(200, json={"success": True, "data": data})
        return original(request, path)

    fake._route = with_error
    page = (await client.get("/qq")).text
    assert 'data-current-step="login"' in page and "可用 QQ 数量已达上限" in page and UIN not in page


async def test_clear_saved_auth_token(qq_web) -> None:
    client, fake = qq_web.client, qq_web.fake
    token = await _csrf(client, "/qq")
    await client.post("/qq/token", data={"csrf_token": token, "auth_token": AUTH_TOKEN})
    page = (await client.get("/qq?step=token")).text
    assert 'action="/qq/token/clear"' in page and "已保存" in page and AUTH_TOKEN not in page
    response = await client.post("/qq/token/clear", data={"csrf_token": token})
    assert response.headers["location"] == "/qq?account_notice=token_cleared" and fake.auth_token == AUTH_TOKEN
    page = (await client.get("/qq?step=token")).text
    assert 'action="/qq/token/clear"' not in page and "notice·cue 没有保存过它" in page


async def test_token_card_hidden_when_llbot_unreachable(qq_web) -> None:
    _replace_transport(qq_web, _down)
    page = (await qq_web.client.get("/qq")).text
    assert "还没连上 LLBot" in page and 'action="/qq/token"' not in page and "LLBot 管理口令" in page
    assert "docker compose --profile llbot up -d llbot" in page and 'data-current-step="connect"' in page


@pytest.mark.parametrize(
    ("path", "fields", "notice"),
    [
        ("/qq/token", {"auth_token": "has space"}, "invalid"),
        ("/qq/token", {"auth_token": ""}, "invalid"),
        ("/qq/token", {"auth_token": "含中文"}, "invalid"),
        ("/qq/password", {"password": "has space"}, "invalid"),
        ("/qq/password", {"password": ""}, "invalid"),
        ("/qq/quick-login", {"index": "5"}, "invalid"),
    ],
)
async def test_qq_input_validation(qq_web, path: str, fields: dict[str, str], notice: str) -> None:
    client, fake = qq_web.client, qq_web.fake
    token = await _csrf(client, "/qq")
    fake.auth_token, fake.validation = AUTH_TOKEN, "valid"
    response = await client.post(path, data={"csrf_token": token, **fields})
    assert response.headers["location"] == f"/qq?notice={notice}"


async def test_qq_password_length_limit(qq_web) -> None:
    token = await _csrf(qq_web.client, "/qq")
    response = await qq_web.client.post("/qq/password", data={"csrf_token": token, "password": "a" * 513})
    assert response.status_code == 422


async def test_qq_requires_login_and_csrf(qq_web) -> None:
    client = qq_web.client
    paths = (
        "/qq/token",
        "/qq/token/clear",
        "/qq/label",
        "/qq/ownership",
        "/qq/password",
        "/qq/password/clear",
        "/qq/qrcode/refresh",
        "/qq/quick-login",
        "/qq/logout",
    )
    for path in paths:
        assert (await client.post(path, data={"csrf_token": "x"})).status_code in (403, 422), path
    client.cookies.clear()
    assert (await client.get("/qq")).headers["location"] == "/login"
    assert (await client.get("/qq/status")).headers["location"] == "/login"


async def test_rejected_password_can_be_replaced(qq_web) -> None:
    client, fake = qq_web.client, qq_web.fake
    await client.get("/qq")
    fake.plain = OTHER_PLAIN
    page = (await client.get("/qq")).text
    assert "LLBot 拒绝了当前的管理口令" in page and 'action="/qq/password"' in page
    token = await _csrf(client, "/qq")
    response = await client.post("/qq/password", data={"csrf_token": token, "password": OTHER_PLAIN})
    assert response.headers["location"] == "/qq?notice=password_saved"
    assert (await client.get("/qq/status")).json() == {"stage": "need_auth_token"}
    assert fake.total_wrong == 1
