"""管理后台测试的公共夹具。

与事务前台的测试共用一个 PostgreSQL 测试库时，``node`` 的外键指着 ``app_user``，前台夹具删表会被挡住，
所以这里在开始与结束时都清空测试库（PostgreSQL 重建 public schema；SQLite 每个测试一个新文件，不用清）。
"""

import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import httpx
import pytest
from itsdangerous import TimestampSigner
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from note_cue.api import account_routes, auth_routes
from note_cue.api.security import CooldownLimiter, LoginRateLimiter, WindowRateLimiter
from note_cue.clock import now_millis
from note_cue.consts.auth_consts import Role
from note_cue.consts.web_consts import EXPORT_COOLDOWN_SECONDS, SESSION_COOKIE_NAME
from note_cue.dao.database import POSTGRESQL_BACKEND, SessionFactory, create_engine
from note_cue.manager import mailer
from note_cue_hub.api.app import create_app, hub_session_secret
from note_cue_hub.app_context import HubContext, build_context
from note_cue_hub.config import HUB_DATABASE_URL_ENV_VAR, HubSettings
from note_cue_hub.consts.web_consts import HUB_SESSION_COOKIE_NAME
from note_cue_hub.model.orm import Node, build_hub_metadata
from tests.fakes import SESSION_SECRET, TEST_SECRET_BYTES, TestUser, create_user, login_as, test_database_url

HUB_BASE_URL = "http://hub.testserver"
HUB_PUBLIC_BASE_URL = "https://hub.example.test"
SMTP_HOST = "smtp.example.test"
SMTP_SENDER = "noreply@example.test"
TOKEN_HASH_BYTES = 32
PERMISSIVE_LIMIT = 1000

MakeHubUser = Callable[..., Awaitable[TestUser]]
MakeNode = Callable[..., Awaitable[Node]]
OpenClient = Callable[[], httpx.AsyncClient]


def make_hub_settings(database_url: str, **overrides: Any) -> HubSettings:
    """测试配置：不读 ``.env.hub``，口令运行时生成。``overrides`` 用字段名，数据库地址除外（已由参数给出）。"""
    values: dict[str, Any] = {
        HUB_DATABASE_URL_ENV_VAR: database_url,
        "session_secret": SESSION_SECRET,
        "dashboard_password": secrets.token_urlsafe(TEST_SECRET_BYTES),
        "public_base_url": HUB_PUBLIC_BASE_URL,
        "smtp_host": SMTP_HOST,
        "smtp_user": SMTP_SENDER,
    }
    return HubSettings(_env_file=None, **{**values, **overrides})


async def reset_database(engine: AsyncEngine) -> None:
    """清空 PostgreSQL 测试库；SQLite 不用处理。"""
    if engine.url.get_backend_name() != POSTGRESQL_BACKEND:
        return
    async with engine.begin() as connection:
        await connection.execute(text("DROP SCHEMA public CASCADE"))
        await connection.execute(text("CREATE SCHEMA public"))


@pytest.fixture
async def hub_database_url(tmp_path: Path) -> AsyncIterator[str]:
    """空的测试库地址，结束时清空。"""
    url = test_database_url(tmp_path)
    engine = create_engine(url)
    await reset_database(engine)
    try:
        yield url
    finally:
        await reset_database(engine)
        await engine.dispose()


@pytest.fixture
def hub_mails(monkeypatch: pytest.MonkeyPatch) -> list[EmailMessage]:
    """截获账号邮件，不连真实 SMTP。"""
    mails: list[EmailMessage] = []

    async def capture(_config: mailer.SmtpConfig, message: EmailMessage) -> None:
        mails.append(message)

    monkeypatch.setattr(mailer, "send_email", capture)
    return mails


@pytest.fixture(autouse=True)
def relaxed_limiters(monkeypatch: pytest.MonkeyPatch) -> None:
    """频控器是两个应用共用的模块级单例：每个测试换新的，不受别的测试影响。频控本身由前台的测试覆盖。"""
    for module in (auth_routes, account_routes):
        for name, limiter in list(vars(module).items()):
            if isinstance(limiter, LoginRateLimiter):
                monkeypatch.setattr(module, name, LoginRateLimiter())
            elif isinstance(limiter, WindowRateLimiter):
                monkeypatch.setattr(module, name, WindowRateLimiter(PERMISSIVE_LIMIT))
            elif isinstance(limiter, CooldownLimiter):
                monkeypatch.setattr(module, name, CooldownLimiter(EXPORT_COOLDOWN_SECONDS))


@pytest.fixture
async def hub_context(hub_database_url: str, hub_mails: list[EmailMessage]) -> AsyncIterator[HubContext]:
    """建好全部表的管理后台容器；库里还没有任何账号。"""
    context = build_context(make_hub_settings(hub_database_url))
    async with context.engine.begin() as connection:
        await connection.run_sync(build_hub_metadata().create_all)
    try:
        yield context
    finally:
        await context.close()


@pytest.fixture
def hub_sessions(hub_context: HubContext) -> SessionFactory:
    """管理后台测试库的会话工厂。"""
    return hub_context.session_factory


@pytest.fixture
def make_hub_user(hub_context: HubContext) -> MakeHubUser:
    """建账号：``await make_hub_user(role=Role.STAFF)``，参数见 ``tests.fakes.create_user``。"""

    async def _make(**kwargs: Any) -> TestUser:
        return await create_user(hub_context.session_factory, **kwargs)

    return _make


@pytest.fixture
def make_node(hub_context: HubContext) -> MakeNode:
    """建节点：``node = await make_node(user, name="书房")``；默认已登记；``token_hash=None`` 表示没登记。"""

    async def _make(user: TestUser, **kwargs: Any) -> Node:
        now = now_millis()
        values: dict[str, Any] = {
            "name": f"node-{secrets.token_hex(2)}",
            "token_hash": secrets.token_hex(TOKEN_HASH_BYTES),
            "registered_at": now,
            "gmt_create": now,
            "gmt_modified": now,
        }
        async with hub_context.session_factory() as session:
            node = Node(user_id=user.id, **{**values, **kwargs})
            session.add(node)
            await session.commit()
        return node

    return _make


def _session_secret(client: httpx.AsyncClient) -> str:
    return client._transport.app.state.context.settings.session_secret.get_secret_value()


def sign_for_hub(front_cookie: str, master: str) -> str:
    """把前台签名的会话 Cookie 改用管理后台的密钥重新签名。"""
    payload = TimestampSigner(master).unsign(front_cookie)
    return TimestampSigner(hub_session_secret(master)).sign(payload).decode("utf-8")


async def hub_login(client: httpx.AsyncClient, user: TestUser) -> str:
    """给客户端种一个该用户在管理后台的有效会话，返回 CSRF token。

    ``tests.fakes.login_as`` 写的是事务前台的 Cookie，这里把同样的内容换成管理后台的名字与签名。
    """
    csrf = await login_as(client, user)
    value = sign_for_hub(client.cookies[SESSION_COOKIE_NAME], _session_secret(client))
    client.cookies.clear()
    client.cookies.set(HUB_SESSION_COOKIE_NAME, value)
    return csrf


@dataclass(slots=True)
class HubWebEnv:
    """``hub_web`` 的产物。``client`` 已以 owner 登录，``csrf`` 是该会话的 CSRF token。

    ``open_client()`` 建同一个应用的另一个未登录客户端，随夹具一起关闭。
    """

    client: httpx.AsyncClient
    context: HubContext
    owner: TestUser
    csrf: str
    open_client: OpenClient


@pytest.fixture
async def hub_web(hub_context: HubContext, make_hub_user: MakeHubUser) -> AsyncIterator[HubWebEnv]:
    """管理后台应用与已登录 owner 的客户端。"""
    owner = await make_hub_user(role=Role.OWNER, username="owner_test")
    app = create_app(hub_context)
    opened: list[httpx.AsyncClient] = []

    def open_client() -> httpx.AsyncClient:
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=HUB_BASE_URL)
        opened.append(client)
        return client

    client = open_client()
    csrf = await hub_login(client, owner)
    try:
        yield HubWebEnv(client, hub_context, owner, csrf, open_client)
    finally:
        for item in opened:
            await item.aclose()
