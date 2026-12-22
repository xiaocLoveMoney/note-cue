"""测试公共夹具：测试数据库（默认临时 SQLite，可用 ``TEST_DATABASE_URL`` 换成 PostgreSQL）、合成样例、配置、
多用户账号与已登录的看板客户端。
"""

import asyncio
import copy
import errno
import json
import os
import secrets
import socket
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
import pytest
from sqlalchemy import make_url, text

from note_cue.api import qq_routes
from note_cue.api.app import create_app
from note_cue.api.security import CooldownLimiter, WindowRateLimiter
from note_cue.app_context import AppContext, build_context
from note_cue.clock import now_millis
from note_cue.consts.auth_consts import Role, UserStatus
from note_cue.consts.group_consts import GroupTier
from note_cue.consts.slot_consts import (
    EGRESS_DIR_MODE,
    MANIFEST_VERSION,
    MIN_SLOT_ORDINAL,
    SLOT_ONEBOT_TOKEN_BYTES,
    SlotState,
)
from note_cue.dao import qq_slot_dao
from note_cue.dao.database import SessionFactory, create_engine, create_session_factory
from note_cue.manager import llbot_client
from note_cue.manager.onebot_client import ConnectedHandler, EventHandler, OneBotClient
from note_cue.manager.slot_manifest import SlotSpec, legacy_slot_spec, load_manifest
from note_cue.model.orm import Base, QqSlot
from note_cue.model.schemas import GroupRule, GroupsConfig, ProfileConfig
from note_cue.service import tenant_runtime
from tests.fakes import (
    TEST_DATABASE_URL_ENV,
    ScriptedCompleter,
    TestUser,
    create_user,
    make_settings,
    test_database_url,
)
from tests.fakes import login_as as login_as_user
from tests.fakes_llbot import FakeLlbotFleet, FakeLlbotSlot, bind_legacy_slot
from tests.fakes_sidecar import FakeSidecar

FIXTURE_DIR = Path(__file__).parent / "fixtures"
SELF_ID = 800000001
CLASS_GROUP = 900000001
NOTICE_GROUP = 900000002
IGNORED_GROUP = 900000003
POSTGRES_DIALECT = "postgresql"


TEST_BASE_URL = "http://testserver"
UNBOUND_LEGACY_SPEC = SlotSpec(0, "llbot", "", "", Path("."), None, is_reclaimable=False)
"""刚迁移完、还没启动过时的 0 号槽位。"""


@pytest.fixture
def database_url(tmp_path: Path) -> str:
    """本测试用的数据库地址：默认临时 SQLite；设了 ``TEST_DATABASE_URL`` 时用它（每个测试前清空重建）。"""
    return test_database_url(tmp_path)


@pytest.fixture
async def session_factory(database_url: str) -> AsyncIterator[SessionFactory]:
    """建好全部表的会话工厂。用外部数据库时先删表再建，保证每个测试从空库开始。

    与迁移后的库一样带着 0 号槽位那一行，但还没有占用者（测试里的账号都是之后才建的）。
    """
    engine = create_engine(database_url)
    async with engine.begin() as connection:
        if connection.dialect.name == POSTGRES_DIALECT:
            # 迁移测试会留下模型里已经没有的表（如 sync_cursor），它们的外键会挡住 drop_all
            await connection.execute(text("DROP SCHEMA public CASCADE"))
            await connection.execute(text("CREATE SCHEMA public"))
        else:
            await connection.run_sync(Base.metadata.drop_all)
        await connection.run_sync(Base.metadata.create_all)
    factory = create_session_factory(engine)
    async with factory() as session:
        await qq_slot_dao.insert_legacy_slot(session, UNBOUND_LEGACY_SPEC, None, now_millis())
        await session.commit()
    yield factory
    await engine.dispose()


MakeUser = Callable[..., Awaitable[TestUser]]


@pytest.fixture
def make_user(session_factory: SessionFactory) -> MakeUser:
    """建账号的工厂：``await make_user(role=Role.STAFF, status=UserStatus.PENDING, totp=False, ...)``。

    参数见 ``tests.fakes.create_user``；口令、TOTP 密钥运行时随机生成，明文在返回的 ``TestUser`` 上。
    """

    async def _make(**kwargs: Any) -> TestUser:
        return await create_user(session_factory, **kwargs)

    return _make


@pytest.fixture
async def owner_user(make_user: MakeUser) -> TestUser:
    """owner 账号：active、已开 TOTP、不要求改口令。"""
    return await make_user(role=Role.OWNER, status=UserStatus.ACTIVE, username="owner_test")


@pytest.fixture
def login_as() -> Callable[[httpx.AsyncClient, TestUser], Awaitable[str]]:
    """``csrf = await login_as(client, user)``：直接种该用户的会话 Cookie，返回会话里的 CSRF token。"""
    return login_as_user


@dataclass(slots=True)
class WebEnv:
    """``web`` 夹具的产物。``client`` 已以 owner 登录，``csrf`` 是该会话的 CSRF token。"""

    client: httpx.AsyncClient
    context: AppContext
    owner: TestUser
    csrf: str


@pytest.fixture
async def web(
    tmp_path: Path, database_url: str, session_factory: SessionFactory, owner_user: TestUser
) -> AsyncIterator[WebEnv]:
    """建好应用（假模型客户端、无推送渠道、LLBot 连不上）与已登录 owner 的客户端；owner 占着 0 号槽位。

    需要能用的假 LLBot 时用 ``slot_env``。
    想换配置的测试自己用 ``make_settings`` + ``build_context`` + ``login_as`` 组装，写法同这里。
    """
    settings = make_settings(tmp_path, database_url=database_url)
    context = build_context(settings, completer=ScriptedCompleter(["{}"]), notifiers=[], operator_id=owner_user.id)
    transport = httpx.ASGITransport(app=create_app(context))
    try:
        await bind_legacy_slot(context, owner_user.id)
        async with httpx.AsyncClient(transport=transport, base_url=TEST_BASE_URL) as client:
            csrf = await login_as_user(client, owner_user)
            yield WebEnv(client, context, owner_user, csrf)
    finally:
        await context.close()


# ---- 多用户第二期：槽位 ----

LEGACY_FAKE_URL = "http://llbot:3080"
FAKE_WEBUI_PORT = 3080
FAKE_ONEBOT_PORT = 3001


@dataclass(slots=True)
class SlotEnv:
    """``slot_env(count)`` 的产物：清单、目录、假 LLBot 与假边车都已建好，1 到 ``count`` 号槽位空闲。

    Attributes:
        specs: 1 到 ``count`` 号槽位（不含 0 号），由清单文件经 ``load_manifest`` 读出。
        manifest_path: 清单文件。
        llbot: 假 LLBot，``env.llbot[1]`` 是 1 号槽位的；0 号也在里面。
        sidecars: 带边车的槽位各一个假边车，没有自动运行（用 ``step()`` 或 ``run()``）。
        settings_overrides: 传给 ``make_settings`` 的字段。
    """

    specs: list[SlotSpec]
    manifest_path: Path
    llbot: FakeLlbotFleet
    sidecars: dict[int, FakeSidecar]
    settings_overrides: dict[str, Any]
    tmp_path: Path
    contexts: list[AppContext] = field(default_factory=list)

    async def open_context(self, *, is_hosted_open: bool = True, **kwargs: Any) -> AppContext:
        """建应用上下文并同步清单（不启动运行时）；可多次调用来模拟进程重启。夹具结束时自动关闭。

        Args:
            is_hosted_open: 是否打开「允许用户申请托管槽位」。产品默认是关的；多数用例要能开通，所以这里默认打开。
            kwargs: 传给 ``build_context``，如 ``operator_id``、``notifiers``；缺省是假模型、无推送。
                ``settings_overrides`` 可再覆盖配置。
        """
        overrides = {**self.settings_overrides, **kwargs.pop("settings_overrides", {})}
        settings = make_settings(self.tmp_path, **overrides)
        options = {"completer": ScriptedCompleter(["{}"]), "notifiers": [], **kwargs}
        context = build_context(settings, llbot_http_client=self.llbot.http_client(), **options)
        self.contexts.append(context)
        await context.system_settings.set_hosted_slots_enabled(is_hosted_open)
        await context.slots.sync_manifest([legacy_slot_spec(settings), *self.specs])
        return context


@pytest.fixture
async def slot_env(
    tmp_path: Path, database_url: str, session_factory: SessionFactory
) -> AsyncIterator[Callable[..., SlotEnv]]:
    """槽位环境的工厂：``env = slot_env(2)``，再 ``context = await env.open_context()``。

    参数：``count`` 槽位个数；``has_egress`` 是否带边车（默认带）；``onebot_ws_urls`` 按编号改写 OneBot 地址，
    用来指向本机的 mock 进程（清单文件里的主机必须等于服务名，所以只改 ``specs``）。
    """
    opened: list[SlotEnv] = []

    def _make(count: int, *, has_egress: bool = True, onebot_ws_urls: Mapping[int, str] | None = None) -> SlotEnv:
        env = _build_slot_env(tmp_path, database_url, count, has_egress, onebot_ws_urls or {})
        opened.append(env)
        return env

    yield _make
    for env in opened:
        for context in env.contexts:
            await context.close()


def _build_slot_env(
    tmp_path: Path, database_url: str, count: int, has_egress: bool, onebot_ws_urls: Mapping[int, str]
) -> SlotEnv:
    data_root, egress_root = tmp_path / "llbot-slots", tmp_path / "proxy-slots"
    entries: list[dict[str, Any]] = []
    for slot_id in range(1, count + 1):
        service = f"slot{slot_id}-llbot"
        (data_root / str(slot_id)).mkdir(parents=True)
        if has_egress:
            (egress_root / str(slot_id)).mkdir(parents=True, mode=EGRESS_DIR_MODE)
        entries.append(
            {
                "id": slot_id,
                "service": service,
                "webui_url": f"http://{service}:{FAKE_WEBUI_PORT}",
                "onebot_ws_url": f"ws://{service}:{FAKE_ONEBOT_PORT}",
                "data_dir": str(data_root / str(slot_id)),
                "egress_dir": str(egress_root / str(slot_id)) if has_egress else None,
            }
        )
    manifest_path = data_root / "slots.json"
    data_root.mkdir(exist_ok=True)
    manifest_path.write_text(json.dumps({"version": MANIFEST_VERSION, "slots": entries}), encoding="utf-8")
    specs = [
        replace(spec, onebot_ws_url=onebot_ws_urls.get(spec.id, spec.onebot_ws_url))
        for spec in load_manifest(manifest_path, data_root=data_root, egress_root=egress_root)
    ]
    fleet = FakeLlbotFleet()
    legacy_dir = tmp_path / "llbot"
    fleet.add(0, LEGACY_FAKE_URL, FakeLlbotSlot(data_dir=legacy_dir))
    for spec in specs:
        fleet.add(spec.id, spec.webui_url, FakeLlbotSlot(data_dir=spec.data_dir))
    return SlotEnv(
        specs=specs,
        manifest_path=manifest_path,
        llbot=fleet,
        sidecars={spec.id: FakeSidecar(spec.egress_dir) for spec in specs if spec.egress_dir is not None},
        settings_overrides={
            "database_url": database_url,
            "llbot_webui_url": LEGACY_FAKE_URL,
            "llbot_webui_password_file": legacy_dir / "webui_token.txt",
            "slot_manifest_path": str(manifest_path),
            "slot_data_root": data_root,
            "egress_data_root": egress_root,
        },
        tmp_path=tmp_path,
    )


MakeSlotUser = Callable[..., Awaitable[TestUser]]


@pytest.fixture
def make_slot_user(make_user: MakeUser) -> MakeSlotUser:
    """建用户并直接分好槽位：``user = await make_slot_user(context, 1, username="alice")``。

    绕过分配流程，只写库：槽位置为已分配并存一个 OneBot token。``onebot_token`` 可指定（指向 mock 进程时要一致），
    ``start=True`` 时顺便启动运行时；``user`` 传已有的用户时给他再加一个槽位，放在下一个位置；其余参数同 ``make_user``。
    """

    async def _make(
        context: AppContext,
        slot_id: int,
        *,
        onebot_token: str | None = None,
        start: bool = False,
        user: TestUser | None = None,
        **kwargs: Any,
    ) -> TestUser:
        user = user or await make_user(**kwargs)
        now = now_millis()
        async with context.session_factory() as session:
            owned = await qq_slot_dao.list_by_user(session, user.id)
            slot = await session.get(QqSlot, slot_id)
            slot.user_id = user.id
            slot.ordinal = len(owned) + MIN_SLOT_ORDINAL
            slot.state = SlotState.ASSIGNED
            slot.assigned_at = now
            token = onebot_token or secrets.token_urlsafe(SLOT_ONEBOT_TOKEN_BYTES)
            slot.onebot_token_cipher = context.secret_box.encrypt(token)
            await session.commit()
        if start:
            await context.tenants.start(slot_id)
        return user

    return _make


@pytest.fixture
def sample_events() -> list[dict[str, Any]]:
    lines = (FIXTURE_DIR / "sample_events.jsonl").read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines if line.strip()]


@pytest.fixture
def sample_notices() -> dict[str, list[dict[str, Any]]]:
    return json.loads((FIXTURE_DIR / "sample_notices.json").read_text(encoding="utf-8"))


@pytest.fixture
def profile() -> ProfileConfig:
    return ProfileConfig(
        identity=["计算机学院 2023 级", "软件工程 3 班"],
        interests=["班会", "考试", "竞赛"],
        ignore_topics=["二手交易", "抽奖"],
        alert_keywords=["奖学金"],
    )


@pytest.fixture
def groups_config() -> GroupsConfig:
    return GroupsConfig(
        default_tier=GroupTier.NOTICE_ONLY,
        groups=[
            GroupRule(group_id=CLASS_GROUP, tier=GroupTier.FULL, note="班级群"),
            GroupRule(group_id=NOTICE_GROUP, tier=GroupTier.NOTICE_ONLY, note="年级通知群"),
            GroupRule(group_id=IGNORED_GROUP, tier=GroupTier.IGNORE, note="二手交易群"),
        ],
    )


@pytest.fixture
def stamp_now():
    """把样例事件的 time 改写为指定秒级时间戳。"""

    def _stamp(events: list[dict[str, Any]], seconds: int) -> list[dict[str, Any]]:
        return [{**event, "time": seconds} for event in events]

    return _stamp


# ---- 测试网络隔离：测试进程不得连到任何真实外部服务（真实 LLBot、Bark、SMTP、模型接口、OneBot） ----

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


class NetworkGuard:
    """拦截测试进程里的真实 socket 连接。

    只放行连到本进程自己监听过的回环端口（测试里起的假 SMTP、假 OneBot 服务）；其余一律按「连接被拒绝」处理并记录，
    本机上真实在跑的 LLBot（3080）、OneBot（3001）等因此也连不到。
    """

    def __init__(self, allowed: frozenset[tuple[str, int]] = frozenset()) -> None:
        self.bound_ports: set[int] = set()
        self.allowed = allowed
        """额外放行的 (host, port)：``TEST_DATABASE_URL`` 指向的外部测试库。"""
        self.blocked: list[tuple[str, int]] = []

    def is_allowed(self, host: str, port: int) -> bool:
        """是否放行；只判断，不记录。"""
        return (host in LOOPBACK_HOSTS and port in self.bound_ports) or (host, port) in self.allowed

    def check(self, address: object) -> bool:
        """放行返回 True；拦下时记录地址并返回 False。"""
        if not isinstance(address, tuple) or len(address) < 2:
            # AF_UNIX 等非 IP 地址：不涉及网络
            return True
        host, port = str(address[0]), int(address[1])
        if self.is_allowed(host, port):
            return True
        self.blocked.append((host, port))
        return False


DEFAULT_POSTGRES_PORT = 5432


def _test_database_addresses() -> frozenset[tuple[str, int]]:
    """``TEST_DATABASE_URL`` 指向的数据库地址（主机名与它解析出的全部 IP），没设时为空。"""
    raw = os.environ.get(TEST_DATABASE_URL_ENV)
    if not raw:
        return frozenset()
    url = make_url(raw)
    if not url.host:
        return frozenset()
    port = url.port or DEFAULT_POSTGRES_PORT
    infos = socket.getaddrinfo(url.host, port, proto=socket.IPPROTO_TCP)
    return frozenset({(url.host, port)} | {(str(info[4][0]), port) for info in infos})


@pytest.fixture(autouse=True)
def network_guard(monkeypatch: pytest.MonkeyPatch) -> NetworkGuard:
    guard = NetworkGuard(_test_database_addresses())
    original_bind = socket.socket.bind
    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex

    def bind(sock: socket.socket, address: Any) -> None:
        original_bind(sock, address)
        bound = sock.getsockname()
        if isinstance(bound, tuple):
            guard.bound_ports.add(int(bound[1]))

    def connect(sock: socket.socket, address: Any) -> None:
        if not guard.check(address):
            raise ConnectionRefusedError(errno.ECONNREFUSED, "network blocked in tests")
        original_connect(sock, address)

    def connect_ex(sock: socket.socket, address: Any) -> int:
        if not guard.check(address):
            return errno.ECONNREFUSED
        return original_connect_ex(sock, address)

    monkeypatch.setattr(socket.socket, "bind", bind)
    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    return guard


@pytest.fixture
def allow_loopback_port(network_guard: NetworkGuard) -> Callable[[int], None]:
    """放行一个本机端口：测试起的子进程（如 ``mock_onebot_server``）监听的端口，本进程看不到它的 bind。"""

    def _allow(port: int) -> None:
        network_guard.bound_ports.add(port)

    return _allow


class IdleOneBotClient(OneBotClient):
    """从不连接的 OneBot 客户端：``run`` 一直等到 ``stop``。"""

    def __init__(self, ws_url: str, token: str = "") -> None:
        super().__init__(ws_url, token)
        self._stopped = asyncio.Event()

    async def run(self, on_event: EventHandler, on_connected: ConnectedHandler | None = None) -> None:
        await self._stopped.wait()

    async def stop(self) -> None:
        self._stopped.set()


@pytest.fixture(autouse=True)
def fresh_qq_limiters(monkeypatch: pytest.MonkeyPatch) -> None:
    """QQ 接入页的频控器是模块级单例、按用户 id 计数，而每个测试的用户 id 都从 1 开始：各用各的副本。"""
    for name, value in list(vars(qq_routes).items()):
        if isinstance(value, CooldownLimiter | WindowRateLimiter):
            monkeypatch.setattr(qq_routes, name, copy.deepcopy(value))


@pytest.fixture(autouse=True)
def offline_onebot(monkeypatch: pytest.MonkeyPatch, network_guard: NetworkGuard) -> None:
    """运行时的 OneBot 客户端：地址是放行过的本机端口才真的连，其余一律空转，不产生重连日志与被拦记录。"""

    def create(ws_url: str, token: str) -> OneBotClient:
        parts = urlsplit(ws_url)
        is_allowed = parts.hostname is not None and network_guard.is_allowed(parts.hostname, parts.port or 0)
        return OneBotClient(ws_url, token) if is_allowed else IdleOneBotClient(ws_url, token)

    monkeypatch.setattr(tenant_runtime, "create_onebot_client", create)


UNREACHABLE_LLBOT_URL = "http://127.0.0.1:1"
EXTERNAL_ENV_VARS = ("BARK_KEY", "DEEPSEEK_API_KEY", "SMTP_HOST", "SMTP_PASSWORD", "ONEBOT_TOKEN", "QQ_PUSH_ENABLED")
"""测试进程里清掉的环境变量：本机 shell 里有真实配置时，也不让测试拿去连真实的 Bark、模型、SMTP、OneBot。"""


class UnreachableLlbot:
    """没有显式注入 ``llbot_http_client`` 时 LLBot 客户端用的传输层：一律「连不上」，并记录被挡下的请求。"""

    def __init__(self) -> None:
        self.requests: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(f"{request.method} {request.url.path}")
        raise httpx.ConnectError("llbot is unreachable in tests", request=request)


@pytest.fixture(autouse=True)
def unreachable_llbot(monkeypatch: pytest.MonkeyPatch) -> UnreachableLlbot:
    fake = UnreachableLlbot()
    monkeypatch.setattr(
        llbot_client, "create_default_http_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(fake))
    )
    monkeypatch.setenv("LLBOT_WEBUI_URL", UNREACHABLE_LLBOT_URL)
    # 不读本机真实的 LLBot 口令文件
    monkeypatch.setenv("LLBOT_WEBUI_PASSWORD_FILE", os.devnull)
    for name in EXTERNAL_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    return fake
