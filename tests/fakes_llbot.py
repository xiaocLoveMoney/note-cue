"""假 LLBot：按 9.0.13 模拟管理器网关与实例接口（``docs/design/multi-user/llbot-instances.md`` §1、§2、§11）。

- ``FakeLlbotSlot``：一个槽位（容器）。口令、锁定、实例增删启停、Auth Token、插件配置、快速登录都在内存里；
  给了 ``data_dir`` 时，提交 Auth Token、登录会在里面写文件，便于断言回收删干净。
- ``FakeLlbotFleet``：按请求的主机名分发到各槽位，用作 ``httpx.MockTransport`` 的处理函数。
"""

import copy
import hashlib
import json
import math
import re
import secrets
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from note_cue.app_context import AppContext
from note_cue.clock import now_millis
from note_cue.consts.llbot_consts import (
    PLUGIN_NOT_READY_MESSAGE,
    WEBUI_PASSWORD_FILE_NAME,
    LlbotInstancePhase,
    WebuiAuthReason,
)
from note_cue.consts.slot_consts import LEGACY_SLOT_ID, MIN_SLOT_ORDINAL, SlotState
from note_cue.consts.time_consts import MILLIS_PER_MINUTE
from note_cue.dao import qq_slot_dao
from note_cue.manager.slot_manifest import legacy_slot_spec
from note_cue.model.orm import QqSlot
from note_cue.service.tenant_runtime import TenantRuntime

FAILURES_BEFORE_LOCK = 4
LOCK_MINUTES = 60
FAKE_QRCODE = (
    "data:image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)
ONEBOT_PLUGIN = "@luckylillia-dev/plugin-onebot11"
PROTOCOL_PLUGIN = "@luckylillia-dev/plugin-nt-protocol"
PROXY_PLUGIN = "builtin:proxy"
PROTOCOL_DATA_DIR = "plugin-data/@luckylillia-dev+plugin-nt-protocol"
INSTANCE_NAME_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
INSTANCE_PATH_PATTERN = re.compile(r"/i/([^/]+)/api(/.*)")
MANAGER_PATH_PATTERN = re.compile(r"/api/manager/instances/([^/]+)(?:/(start|stop|restart|logs))?")
PROXY_AGENT_PREFIXES = ("http://", "https://", "socks5://", "socks://")
MASKED_TOKEN = "********#masked"
PHASE_TEXT = {
    LlbotInstancePhase.STOPPED: "已停止",
    LlbotInstancePhase.STARTING: "正在启动",
    LlbotInstancePhase.STOPPING: "正在停止",
    LlbotInstancePhase.FAILED: "启动失败",
}


@dataclass
class FakePlugin:
    """一个插件的状态与配置；``rev`` 随每次写入变化。"""

    id: str
    name: str
    config: dict[str, Any] = field(default_factory=dict)
    state: str = "active"
    rev: str = field(default_factory=lambda: secrets.token_hex(6))

    def bump(self) -> None:
        self.rev = secrets.token_hex(6)


def _fresh_plugins() -> dict[str, FakePlugin]:
    plugins = (
        FakePlugin(secrets.token_hex(4), ONEBOT_PLUGIN, {"connect": []}, state="pending"),
        FakePlugin(secrets.token_hex(4), PROTOCOL_PLUGIN, {"mode": "direct"}),
        FakePlugin(secrets.token_hex(4), PROXY_PLUGIN, {"proxyAgent": ""}),
    )
    return {plugin.id: plugin for plugin in plugins}


@dataclass
class FakeInstance:
    """一个实例；``not_ready_calls`` 大于 0 时，接下来这么多次实例请求按「插件未就绪」回 404。"""

    name: str
    phase: LlbotInstancePhase = LlbotInstancePhase.RUNNING
    autostart: bool = True
    not_ready_calls: int = 0
    plugins: dict[str, FakePlugin] = field(default_factory=_fresh_plugins)
    logs: list[str] = field(default_factory=list)

    def info(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "phase": self.phase.value,
            "autostart": self.autostart,
            "isDefault": self.name == "default",
            "startedAt": now_millis(),
        }

    def plugin(self, name: str) -> FakePlugin:
        """按包名取插件（断言写进去的配置用）。"""
        return next(plugin for plugin in self.plugins.values() if plugin.name == name)


Failure = tuple[int, str]


class FakeLlbotSlot:
    """一个槽位的假 LLBot 容器。

    Attributes:
        plain: 当前 WebUI 口令；None 表示还没设置。
        requests: 收到的请求，形如 ``GET /i/default/api/plugins``。
        failures: ``(方法, 路径)`` 到 ``(状态码, 提示)``，命中就按失败回应，用来模拟某一步出错。
        is_down: 为真时一律「连不上」。
        startup_not_ready_calls: 每次启动后，头几次实例请求按「插件未就绪」回应。
        token_survives_wipe: 为真时回收后 ``hasToken`` 仍为真，用来测「校验不通过」。
    """

    def __init__(
        self,
        *,
        plain: str | None = None,
        data_dir: Path | None = None,
        clock: Callable[[], int] = now_millis,
        known_accounts: list[dict[str, str]] | None = None,
    ) -> None:
        self.plain = plain
        self.data_dir = data_dir
        self.clock = clock
        self.wrong_count = 0
        self.total_wrong = 0
        self.locked_until = 0
        self.auth_token = ""
        self.validation = "idle"
        self.online_uin = ""
        self.known_accounts = list(known_accounts or [])
        self.instances: dict[str, FakeInstance] = {"default": FakeInstance("default")}
        self.requests: list[str] = []
        self.failures: dict[tuple[str, str], Failure] = {}
        self.is_down = False
        self.startup_not_ready_calls = 0
        self.token_survives_wipe = False

    @property
    def default(self) -> FakeInstance:
        """``default`` 实例。"""
        return self.instances["default"]

    def reboot(self) -> None:
        """模拟容器重启（宿主机重启、重新部署、看门狗）：只有 ``autostart`` 为真的实例会自己起来。"""
        for instance in self.instances.values():
            instance.phase = LlbotInstancePhase.RUNNING if instance.autostart else LlbotInstancePhase.STOPPED

    def lock_now(self) -> None:
        """立即进入锁定。"""
        self.locked_until = self.clock() + LOCK_MINUTES * MILLIS_PER_MINUTE

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.requests.append(f"{request.method} {path}")
        if self.is_down:
            raise httpx.ConnectError("fake llbot is down", request=request)
        if path == "/api/set-token":
            refusal = self._check(request) if self.plain else None
            if refusal is None:
                self.plain = _body(request)["token"]
                self._write(WEBUI_PASSWORD_FILE_NAME, self.plain)
                return _ok()
            return refusal
        refusal = self._check(request)
        if refusal is not None:
            return refusal
        failure = self.failures.get((request.method, path))
        if failure is not None:
            return _refuse(*failure)
        if path == "/api/manager/instances":
            return self._instances(request)
        if match := MANAGER_PATH_PATTERN.fullmatch(path):
            return self._manage(request.method, match[1], match[2], _body(request) if request.content else {})
        if match := INSTANCE_PATH_PATTERN.fullmatch(path):
            return self._instance_api(request, match[1], match[2])
        return _refuse(404, "接口不存在")

    # ---------- 鉴权 ----------

    def _check(self, request: httpx.Request) -> httpx.Response | None:
        """按 ``GatewayAuth.check``：没带口令不计错误，连续 4 次错锁 1 小时。"""
        if not self.plain:
            return _auth_refusal(401, WebuiAuthReason.UNSET)
        now = self.clock()
        if now < self.locked_until:
            minutes = math.ceil((self.locked_until - now) / MILLIS_PER_MINUTE)
            return _auth_refusal(403, WebuiAuthReason.LOCKED, locked=True, remainingMinutes=minutes)
        if self.locked_until:
            self.locked_until = self.wrong_count = 0
        presented = request.headers.get("x-webui-token", "")
        if not presented:
            return _auth_refusal(403, WebuiAuthReason.REQUIRED)
        if presented == hashlib.sha256(self.plain.encode()).hexdigest():
            self.wrong_count = 0
            return None
        self.wrong_count += 1
        self.total_wrong += 1
        if self.wrong_count < FAILURES_BEFORE_LOCK:
            return _auth_refusal(403, WebuiAuthReason.WRONG, remainingAttempts=FAILURES_BEFORE_LOCK - self.wrong_count)
        self.lock_now()
        return _auth_refusal(403, WebuiAuthReason.LOCKED, locked=True, remainingMinutes=LOCK_MINUTES)

    # ---------- 管理器 ----------

    def _instances(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return _ok({"selected": "default", "instances": [item.info() for item in self.instances.values()]})
        body = _body(request)
        name = body.get("name", "")
        if INSTANCE_NAME_PATTERN.fullmatch(name) is None:
            return _refuse(400, "实例名只能用字母、数字、_ 和 -，以字母或数字开头，最长 64 个字符")
        if name in self.instances:
            return _refuse(409, f"实例 {name} 已存在")
        instance = FakeInstance(name, LlbotInstancePhase.STOPPED, autostart=body.get("autostart") is True)
        self.instances[name] = instance
        self._reload_user_data()
        if body.get("start") is True:
            self._start(instance)
        return _ok(instance.info())

    def _manage(self, method: str, name: str, action: str | None, body: dict[str, Any]) -> httpx.Response:
        instance = self.instances.get(name)
        if instance is None:
            return _refuse(404, f"没有实例 {name}")
        if method == "DELETE" and action is None:
            del self.instances[name]
            self.online_uin = ""
            return _ok()
        if method == "PATCH" and action is None:
            instance.autostart = body["autostart"]
        if method == "GET" and action == "logs":
            return _ok({"name": name, "lines": list(instance.logs)})
        if method == "POST" and action in ("stop", "restart"):
            instance.phase = LlbotInstancePhase.STOPPED
            self.online_uin = ""
        if method == "POST" and action in ("start", "restart"):
            self._start(instance)
        return _ok(instance.info())

    def _start(self, instance: FakeInstance) -> None:
        instance.phase = LlbotInstancePhase.RUNNING
        instance.not_ready_calls = self.startup_not_ready_calls

    def _reload_user_data(self) -> None:
        """重建实例时按磁盘上还剩什么决定登录状态：文件删干净了才是全新的。"""
        if self.data_dir is None:
            is_wiped = True
        else:
            is_wiped = not (self.data_dir / PROTOCOL_DATA_DIR / "auth_token.txt").exists()
        if is_wiped and not self.token_survives_wipe:
            self.auth_token = ""
            self.validation = "idle"
        if self.data_dir is None or not list((self.data_dir / PROTOCOL_DATA_DIR).glob("qq-session-*.json")):
            self.known_accounts = []

    # ---------- 实例接口 ----------

    def _instance_api(self, request: httpx.Request, name: str, path: str) -> httpx.Response:
        instance = self.instances.get(name)
        if instance is None:
            return _refuse(404, f"没有实例 {name}")
        if instance.phase != LlbotInstancePhase.RUNNING:
            data = {"instance": name, "phase": instance.phase.value}
            return _refuse(503, f"实例 {name} {PHASE_TEXT[instance.phase]}", data=data)
        if instance.not_ready_calls > 0:
            instance.not_ready_calls -= 1
            return _refuse(404, PLUGIN_NOT_READY_MESSAGE)
        if path.startswith("/plugins"):
            return self._plugin_api(request, instance, path)
        if request.method == "GET":
            return self._read(path)
        return self._write_action(request, path)

    def _read(self, path: str) -> httpx.Response:
        is_online = bool(self.online_uin)
        views: dict[str, dict[str, Any]] = {
            "/auth-token/status": {
                "online": is_online,
                "hasToken": bool(self.auth_token),
                "validation": self.validation,
                "message": "",
                "loginError": "",
            },
            "/login-info": {"uin": self.online_uin, "nick": "测试小号", "online": is_online},
            "/login-qrcode": {"pngBase64QrcodeData": FAKE_QRCODE, "expireTime": 120, "pollTimeInterval": 3},
            "/quick-login-list": {"ready": True, "LocalLoginInfoList": list(self.known_accounts)},
        }
        return _ok(views[path]) if path in views else _refuse(404, "接口不存在")

    def _write_action(self, request: httpx.Request, path: str) -> httpx.Response:
        if path == "/auth-token":
            self.auth_token = _body(request)["token"]
            self.validation = "valid"
            self._write(f"{PROTOCOL_DATA_DIR}/auth_token.txt", self.auth_token)
            return _ok()
        if path == "/quick-login":
            self.sign_in(_body(request)["uin"])
            return _ok()
        if path == "/logout":
            self.online_uin = ""
            return _ok()
        return _refuse(404, "接口不存在")

    def sign_in(self, uin: str) -> None:
        """模拟扫码或快速登录成功：标为在线，并留下会话、设备、消息库、临时文件与日志。"""
        self.online_uin = uin
        if all(account["uin"] != uin for account in self.known_accounts):
            self.known_accounts.append({"uin": uin, "nickName": f"号{uin[-2:]}"})
        for name in (f"qq-session-{uin}.json", "machine_guid.bin", "linux_device.json", f"database/{uin}.v3.db"):
            self._write(f"{PROTOCOL_DATA_DIR}/{name}", "x")
        self._write("temp/image.png", "x")
        self._write("logs/llbot-1.log", uin)

    def _plugin_api(self, request: httpx.Request, instance: FakeInstance, path: str) -> httpx.Response:
        parts = path.strip("/").split("/")
        if len(parts) == 1:
            return _ok([{"id": item.id, "name": item.name, "state": item.state} for item in instance.plugins.values()])
        plugin = instance.plugins.get(parts[1])
        if plugin is None:
            return _refuse(404, "没有这个插件")
        action = parts[2] if len(parts) > 2 else ""
        if request.method == "GET" and action == "schema":
            config = _mask_tokens(plugin.config)
            return _ok({"schema": {}, "defaults": {}, "config": config, "effective": config, "rev": plugin.rev})
        if request.method == "PUT" and action == "config":
            body = _body(request)
            if body.get("ifRev") != plugin.rev:
                return _refuse(409, "the config changed since it was loaded", data={"rev": plugin.rev})
            proxy = body["config"].get("proxyAgent", "")
            if proxy and not proxy.startswith(PROXY_AGENT_PREFIXES):
                return _refuse(400, "要以 http://、https:// 或 socks5:// 开头 (at proxyAgent)")
            plugin.config = body["config"]
            plugin.bump()
        elif request.method == "POST" and action == "enable":
            plugin.state = "active"
        else:
            return _refuse(404, "接口不存在")
        return _ok({"id": plugin.id, "name": plugin.name, "state": plugin.state})

    def _write(self, relative: str, text: str) -> None:
        if self.data_dir is None:
            return
        target = self.data_dir / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")


class FakeLlbotFleet:
    """多个槽位的假 LLBot，按请求的主机名分发；没登记的主机一律「连不上」。"""

    def __init__(self) -> None:
        self.slots: dict[int, FakeLlbotSlot] = {}
        self._hosts: dict[str, FakeLlbotSlot] = {}

    def add(self, slot_id: int, webui_url: str, fake: FakeLlbotSlot) -> FakeLlbotSlot:
        """登记一个槽位。"""
        self.slots[slot_id] = fake
        self._hosts[httpx.URL(webui_url).host] = fake
        return fake

    def __getitem__(self, slot_id: int) -> FakeLlbotSlot:
        return self.slots[slot_id]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        fake = self._hosts.get(request.url.host)
        if fake is None:
            raise httpx.ConnectError(f"no fake llbot for {request.url.host}", request=request)
        return fake(request)

    def http_client(self) -> httpx.AsyncClient:
        """``build_context(llbot_http_client=...)`` 用的客户端。"""
        return httpx.AsyncClient(transport=httpx.MockTransport(self))


def _body(request: httpx.Request) -> dict[str, Any]:
    return json.loads(request.content)


def _ok(data: Any = None) -> httpx.Response:
    return httpx.Response(200, json={"success": True} if data is None else {"success": True, "data": data})


def _refuse(status: int, message: str, **extra: Any) -> httpx.Response:
    return httpx.Response(status, json={"success": False, "message": message, **extra})


def _auth_refusal(status: int, reason: WebuiAuthReason, **extra: Any) -> httpx.Response:
    response = _refuse(status, reason.value, **extra)
    response.headers["x-webui-auth"] = reason.value
    return response


def _mask_tokens(config: dict[str, Any]) -> dict[str, Any]:
    """LLBot 读配置时不回明文 token。"""
    masked = copy.deepcopy(config)
    connects = masked.get("connect")
    for connect in connects if isinstance(connects, list) else []:
        if connect.get("token"):
            connect["token"] = MASKED_TOKEN
    return masked


async def bind_legacy_slot(context: AppContext, user_id: int) -> TenantRuntime:
    """把 0 号槽位绑给用户并启动他的运行时，等同迁移加 ``main.run`` 的启动步骤。

    用在测试自己 ``build_context`` 的场合；没有放行的端口 OneBot 客户端不会真的去连，见 conftest 的 ``offline_onebot``。
    """
    now = now_millis()
    async with context.session_factory() as session:
        await qq_slot_dao.insert_legacy_slot(session, legacy_slot_spec(context.settings), None, now)
        slot = await session.get(QqSlot, LEGACY_SLOT_ID)
        slot.user_id = user_id
        slot.ordinal = MIN_SLOT_ORDINAL
        slot.state = SlotState.ASSIGNED
        slot.assigned_at = now
        await session.commit()
    runtime = await context.tenants.start(LEGACY_SLOT_ID)
    if runtime is None:
        raise AssertionError("slot 0 is not runnable")
    return runtime


def runtime_of(context: AppContext, user_id: int) -> TenantRuntime | None:
    """用户位置最小的运行时；没有返回 None。"""
    return next(iter(context.tenants.for_user(user_id)), None)


async def start_runtime_of(context: AppContext, user_id: int) -> TenantRuntime | None:
    """（重新）启动用户位置最小的槽位的运行时；用户没有槽位时返回 None。"""
    async with context.session_factory() as session:
        slots = await qq_slot_dao.list_by_user(session, user_id)
    return await context.tenants.start(slots[0].id) if slots else None
