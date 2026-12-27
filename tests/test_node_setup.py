"""节点首次建管理员 ``/setup``：可用条件、开通码与频控、并发只有一个成功、CSRF；以及相关配置项的校验。"""

import asyncio
import copy
import re
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import select

from note_cue.api import node_setup_routes
from note_cue.api.app import create_app
from note_cue.api.security import LoginRateLimiter
from note_cue.app_context import AppContext, build_context
from note_cue.consts.auth_consts import OWNER_PLACEHOLDER_USERNAME, AuditAction, Role
from note_cue.consts.node_update_consts import (
    DEFAULT_NODE_REQUEST_DIR,
    DEFAULT_NODE_STATUS_DIR,
    SETUP_CODE_LOCK_MINUTES,
    SETUP_CODE_MAX_FAILURES,
)
from note_cue.dao import user_dao
from note_cue.main import bootstrap
from note_cue.manager.password_hasher import token_digest
from note_cue.model.orm import AppUser, AuditLog
from tests.conftest import TEST_BASE_URL
from tests.fakes import ScriptedCompleter, make_settings

CSRF_PATTERN = re.compile(r'name="csrf_token" value="([^"]+)"')
CODE_BYTES = 32
CONCURRENCY = 5
USERNAME = "server_owner"
EMAIL = "server.owner@example.com"


@dataclass(slots=True)
class SetupEnv:
    """节点刚装好时的应用：owner 是启动初始化留下的占位行。"""

    context: AppContext
    code: str
    new_client: Callable[[], httpx.AsyncClient]

    async def owner(self) -> AppUser:
        async with self.context.session_factory() as session:
            owner = await user_dao.get_owner(session)
        assert owner is not None
        return owner

    async def logs(self) -> list[AuditLog]:
        async with self.context.session_factory() as session:
            return list(await session.scalars(select(AuditLog).order_by(AuditLog.id)))


MakeEnv = Callable[..., Awaitable[SetupEnv]]


@pytest.fixture
async def make_env(
    tmp_path: Path, database_url: str, session_factory, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[MakeEnv]:
    """``await make_env(node_mode=False)``：覆盖配置项，走真实的启动初始化再建应用。"""
    monkeypatch.setattr(node_setup_routes, "setup_code_limiter", copy.deepcopy(node_setup_routes.setup_code_limiter))
    contexts: list[AppContext] = []
    clients: list[httpx.AsyncClient] = []

    async def make(**overrides) -> SetupEnv:
        code = secrets.token_urlsafe(CODE_BYTES)
        values = {
            "database_url": database_url,
            "node_mode": True,
            "setup_code_hash": token_digest(code),
            "dashboard_password": "",
            **overrides,
        }
        settings = make_settings(tmp_path, **values)
        operator_id = await bootstrap(settings)
        context = build_context(settings, completer=ScriptedCompleter([]), notifiers=[], operator_id=operator_id)
        contexts.append(context)
        app = create_app(context)

        def new_client() -> httpx.AsyncClient:
            client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=TEST_BASE_URL)
            clients.append(client)
            return client

        return SetupEnv(context, code, new_client)

    yield make
    for client in clients:
        await client.aclose()
    for context in contexts:
        await context.close()


async def open_form(client: httpx.AsyncClient) -> str:
    page = await client.get("/setup")
    assert page.status_code == 200, page.status_code
    match = CSRF_PATTERN.search(page.text)
    assert match is not None
    return match.group(1)


def form(env: SetupEnv, csrf: str, **overrides: str) -> dict[str, str]:
    plain = secrets.token_urlsafe(CODE_BYTES)
    values = {
        "csrf_token": csrf,
        "setup_code": env.code,
        "username": USERNAME,
        "email": EMAIL,
        "password": plain,
        "password_confirm": plain,
    }
    return {**values, **overrides}


async def test_bootstrap_leaves_passwordless_placeholder_owner(make_env: MakeEnv) -> None:
    """节点的 .env 没有 OWNER_* 与 DASHBOARD_PASSWORD：启动初始化照样有 owner 行，只是没有口令。"""
    owner = await (await make_env()).owner()
    assert (owner.username, owner.password_hash) == (OWNER_PLACEHOLDER_USERNAME, "")


async def test_creates_owner_then_disappears(make_env: MakeEnv) -> None:
    env = await make_env()
    client = env.new_client()
    data = form(env, await open_form(client), username=f" {USERNAME.upper()} ", email=EMAIL.upper())
    response = await client.post("/setup", data=data)
    assert (response.status_code, response.headers["location"]) == (303, "/account/totp")
    # 已登录；按第一期规则先开二步验证才能用别的页面
    assert (await client.get("/account/totp")).status_code == 200
    assert (await client.get("/today")).headers["location"] == "/account/totp"

    owner = await env.owner()
    assert (owner.username, owner.email, owner.must_change_password) == (USERNAME, EMAIL, False)
    assert await env.context.password_hasher.verify_async(owner.password_hash, data["password"])
    [log] = await env.logs()
    assert (log.action, log.actor_id, log.actor_name) == (AuditAction.OWNER_SETUP, owner.id, USERNAME)
    assert env.code not in str(log.detail) and data["password"] not in str(log.detail)

    visitor = env.new_client()
    for browser in (client, visitor):
        assert (await browser.get("/setup")).status_code == 404
        assert (await browser.post("/setup", data=data)).status_code == 404


@pytest.mark.parametrize(
    "overrides",
    [
        {"node_mode": False},
        {"setup_code_hash": ""},
        {"dashboard_password": secrets.token_urlsafe(CODE_BYTES)},
    ],
    ids=["not-node", "no-code", "owner-has-password"],
)
async def test_unavailable_is_404(make_env: MakeEnv, overrides: dict) -> None:
    env = await make_env(**overrides)
    before = (await env.owner()).password_hash
    client = env.new_client()
    assert (await client.get("/setup")).status_code == 404
    assert (await client.post("/setup", data=form(env, "x"))).status_code == 404
    # 表单残缺时也是 404，不用 422 透露页面存在
    assert (await client.post("/setup")).status_code == 404
    assert (await env.owner()).password_hash == before


async def test_service_refuses_when_not_in_node_mode(make_env: MakeEnv) -> None:
    env = await make_env(node_mode=False)
    assert not await env.context.node_setup.is_available()
    assert not env.context.node_setup.is_code_valid(env.code)


async def test_concurrent_submissions_have_one_winner(make_env: MakeEnv) -> None:
    env = await make_env()
    clients = [env.new_client() for _ in range(CONCURRENCY)]
    tokens = [await open_form(client) for client in clients]
    names = [f"{USERNAME}{index}" for index in range(CONCURRENCY)]
    responses = await asyncio.gather(
        *(
            client.post("/setup", data=form(env, token, username=name))
            for client, token, name in zip(clients, tokens, names, strict=True)
        )
    )
    codes = [response.status_code for response in responses]
    assert sorted(codes) == [303] + [404] * (CONCURRENCY - 1)
    assert (await env.owner()).username == names[codes.index(303)]
    assert len(await env.logs()) == 1


async def test_wrong_code_locks_the_source(make_env: MakeEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    assert (SETUP_CODE_MAX_FAILURES, SETUP_CODE_LOCK_MINUTES) == (5, 15)
    env = await make_env()
    client = env.new_client()
    csrf = await open_form(client)
    for _ in range(SETUP_CODE_MAX_FAILURES):
        wrong = form(env, csrf, setup_code=secrets.token_urlsafe(CODE_BYTES))
        response = await client.post("/setup", data=wrong)
        assert response.status_code == 401
        assert wrong["setup_code"] not in response.text and wrong["password"] not in response.text
    # 锁定之后对的开通码也不行，换个会话也不行
    assert (await client.post("/setup", data=form(env, csrf))).status_code == 429
    other = env.new_client()
    assert (await other.post("/setup", data=form(env, await open_form(other)))).status_code == 429
    assert (await env.owner()).password_hash == ""
    # 换成一个锁定期为 0 的计数器，等于锁定到期
    monkeypatch.setattr(node_setup_routes, "setup_code_limiter", LoginRateLimiter(SETUP_CODE_MAX_FAILURES, 0))
    assert (await client.post("/setup", data=form(env, csrf))).status_code == 303


async def test_concurrent_guesses_cannot_exceed_the_limit(make_env: MakeEnv) -> None:
    env = await make_env()
    client = env.new_client()
    csrf = await open_form(client)
    guesses = [form(env, csrf, setup_code=secrets.token_urlsafe(CODE_BYTES)) for _ in range(12)]
    responses = await asyncio.gather(*(client.post("/setup", data=guess) for guess in guesses))
    assert [response.status_code for response in responses].count(401) == SETUP_CODE_MAX_FAILURES


@pytest.mark.parametrize(
    "overrides",
    [
        {"username": "a"},
        {"username": "有中文"},
        {"email": "not-an-email"},
        {"password": "short", "password_confirm": "short"},
        {"password_confirm": "different"},
    ],
)
async def test_invalid_fields_keep_the_page_usable(make_env: MakeEnv, overrides: dict[str, str]) -> None:
    env = await make_env()
    client = env.new_client()
    csrf = await open_form(client)
    data = form(env, csrf, **overrides)
    response = await client.post("/setup", data=data)
    assert response.status_code == 400
    assert 'role="alert"' in response.text and env.code not in response.text
    assert (await env.owner()).password_hash == ""
    assert (await client.post("/setup", data=form(env, csrf))).status_code == 303


async def test_taken_identity_is_reported(make_env: MakeEnv, make_user) -> None:
    env = await make_env()
    await make_user(role=Role.USER, username=USERNAME)
    client = env.new_client()
    response = await client.post("/setup", data=form(env, await open_form(client)))
    assert response.status_code == 400 and "已被占用" in response.text
    assert (await env.owner()).password_hash == ""


async def test_csrf_is_required(make_env: MakeEnv) -> None:
    env = await make_env()
    client = env.new_client()
    await open_form(client)
    response = await client.post("/setup", data=form(env, secrets.token_urlsafe(CODE_BYTES)))
    assert response.status_code == 403
    assert (await env.owner()).password_hash == ""


async def test_echoed_input_is_escaped(make_env: MakeEnv) -> None:
    env = await make_env()
    client = env.new_client()
    data = form(env, await open_form(client), email='"><script>x</script>')
    response = await client.post("/setup", data=data)
    assert response.status_code == 400 and "<script>x" not in response.text


@pytest.mark.parametrize("make_value", [lambda: "abc", lambda: secrets.token_hex(32).upper() + "A"])
def test_malformed_code_hash_refuses_to_start(monkeypatch, tmp_path, make_value) -> None:
    monkeypatch.setenv("SETUP_CODE_HASH", make_value())
    with pytest.raises(ValidationError, match="SETUP_CODE_HASH"):
        make_settings(tmp_path)


def test_node_settings_from_environment(monkeypatch, tmp_path) -> None:
    for name in ("SETUP_CODE_HASH", "NODE_STATUS_DIR", "NODE_REQUEST_DIR"):
        monkeypatch.delenv(name, raising=False)
    defaults = make_settings(tmp_path)
    assert defaults.setup_code_hash.get_secret_value() == ""
    assert (defaults.node_status_dir, defaults.node_request_dir) == (DEFAULT_NODE_STATUS_DIR, DEFAULT_NODE_REQUEST_DIR)
    digest = token_digest(secrets.token_urlsafe(CODE_BYTES))
    monkeypatch.setenv("SETUP_CODE_HASH", digest)
    monkeypatch.setenv("NODE_STATUS_DIR", str(tmp_path))
    settings = make_settings(tmp_path)
    assert (settings.setup_code_hash.get_secret_value(), settings.node_status_dir) == (digest, tmp_path)
    assert digest not in repr(settings)
