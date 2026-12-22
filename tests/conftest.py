"""测试公共夹具：测试数据库（默认临时 SQLite，可用 ``TEST_DATABASE_URL`` 换成 PostgreSQL）、合成样例、配置、
多用户账号与已登录的看板客户端。
"""

import errno
import json
import os
import socket
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import make_url

from note_cue.api.app import create_app
from note_cue.app_context import AppContext, build_context
from note_cue.consts.auth_consts import Role, UserStatus
from note_cue.consts.group_consts import GroupTier
from note_cue.dao.database import SessionFactory, create_engine, create_session_factory
from note_cue.manager import llbot_client
from note_cue.model.orm import Base
from note_cue.model.schemas import GroupRule, GroupsConfig, ProfileConfig
from tests.fakes import (
    TEST_DATABASE_URL_ENV,
    ScriptedCompleter,
    TestUser,
    create_user,
    make_settings,
    test_database_url,
)
from tests.fakes import login_as as login_as_user

FIXTURE_DIR = Path(__file__).parent / "fixtures"
SELF_ID = 800000001
CLASS_GROUP = 900000001
NOTICE_GROUP = 900000002
IGNORED_GROUP = 900000003


TEST_BASE_URL = "http://testserver"


@pytest.fixture
def database_url(tmp_path: Path) -> str:
    """本测试用的数据库地址：默认临时 SQLite；设了 ``TEST_DATABASE_URL`` 时用它（每个测试前清空重建）。"""
    return test_database_url(tmp_path)


@pytest.fixture
async def session_factory(database_url: str) -> AsyncIterator[SessionFactory]:
    """建好全部表的会话工厂。用外部数据库时先删表再建，保证每个测试从空库开始。"""
    engine = create_engine(database_url)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.drop_all)
        await connection.run_sync(Base.metadata.create_all)
    yield create_session_factory(engine)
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
    """建好应用（假模型客户端、无推送渠道、LLBot 连不上）与已登录 owner 的客户端。

    想换配置的测试自己用 ``make_settings`` + ``build_context`` + ``login_as`` 组装，写法同这里。
    """
    settings = make_settings(tmp_path, database_url=database_url)
    context = build_context(settings, completer=ScriptedCompleter(["{}"]), notifiers=[], operator_id=owner_user.id)
    transport = httpx.ASGITransport(app=create_app(context))
    try:
        async with httpx.AsyncClient(transport=transport, base_url=TEST_BASE_URL) as client:
            csrf = await login_as_user(client, owner_user)
            yield WebEnv(client, context, owner_user, csrf)
    finally:
        await context.close()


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

    def check(self, address: object) -> bool:
        """放行返回 True；拦下时记录地址并返回 False。"""
        if not isinstance(address, tuple) or len(address) < 2:
            # AF_UNIX 等非 IP 地址：不涉及网络
            return True
        host, port = str(address[0]), int(address[1])
        if host in LOOPBACK_HOSTS and port in self.bound_ports:
            return True
        if (host, port) in self.allowed:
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
