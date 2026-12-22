"""节点接口的 HTTP 行为：状态码、限长、频控、不看 Cookie、响应与日志里没有令牌和来源地址。"""

import asyncio
import json
import logging
import secrets
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from note_cue.api.security import WindowRateLimiter
from note_cue.model.account_orm import AuditLog
from note_cue_hub.api import node_api_routes
from note_cue_hub.api.app import create_app
from note_cue_hub.api.node_api_routes import NODE_HEARTBEAT_PATH, NODE_REGISTER_PATH
from note_cue_hub.consts.node_consts import (
    HEARTBEAT_MAX_PER_HOUR,
    HEARTBEAT_MAX_PER_SOURCE_PER_HOUR,
    INVALID_TOKEN_MAX_PER_HOUR,
    NODE_REQUEST_MAX_BYTES,
    NODE_TOKEN_BYTES,
    REGISTER_MAX_PER_HOUR,
)
from note_cue_hub.model.orm import Node, NodeInstallToken, Release
from note_cue_hub.service.heartbeat_service import HeartbeatService
from tests.fakes import TestUser
from tests.hub.conftest import HUB_BASE_URL, HubWebEnv, MakeNode
from tests.hub.node_api_helpers import StubRecommender, disable_user, enroll, report_body, report_json
from tests.validation_support import (
    PROBE_API_PATH,
    assert_api_error_has_no_input,
    assert_long_password_is_not_echoed,
    probe_api,
)

CLIENT_ADDRESS = "203.0.113.77"
JSON_HEADERS = {"Content-Type": "application/json"}
SMALL_LIMIT = 3
NODES_BEHIND_ONE_ADDRESS = 60
"""同一出口后面的正常服务器再多也到不了的台数，用来核对总上限足够宽松。"""
PATHS = (NODE_REGISTER_PATH, NODE_HEARTBEAT_PATH)


@pytest.fixture
def recommender(hub_web: HubWebEnv) -> StubRecommender:
    stub = StubRecommender()
    context = hub_web.context
    context.heartbeats = HeartbeatService(context.session_factory, stub, WindowRateLimiter(HEARTBEAT_MAX_PER_HOUR))
    return stub


@pytest.fixture
async def api(hub_web: HubWebEnv, recommender: StubRecommender) -> AsyncIterator[httpx.AsyncClient]:
    """没有任何 Cookie 的客户端，来源地址固定。"""
    transport = httpx.ASGITransport(app=create_app(hub_web.context), client=(CLIENT_ADDRESS, 40000))
    async with httpx.AsyncClient(transport=transport, base_url=HUB_BASE_URL) as client:
        yield client


@pytest.fixture
async def node(hub_web: HubWebEnv, make_node: MakeNode) -> Node:
    return await make_node(hub_web.owner, token_hash=None, registered_at=None)


def new_plain() -> str:
    return secrets.token_urlsafe(NODE_TOKEN_BYTES)


def bearer(token: str) -> dict[str, str]:
    return {**JSON_HEADERS, "Authorization": f"Bearer {token}"}


async def issue(env: HubWebEnv, node: Node) -> str:
    return (await env.context.node_enroll.issue_token(env.owner.id, node.public_id)).plain


async def beat(client: httpx.AsyncClient, token: str, **overrides: Any) -> httpx.Response:
    return await client.post(NODE_HEARTBEAT_PATH, content=report_json(**overrides), headers=bearer(token))


def assert_plain_json(response: httpx.Response) -> None:
    """节点接口的每个响应：JSON、不缓存、不种 Cookie、不跳转。"""
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["content-type"] == "application/json"
    assert "set-cookie" not in response.headers
    assert "location" not in response.headers


async def test_register_then_heartbeat(
    api: httpx.AsyncClient,
    hub_web: HubWebEnv,
    node: Node,
    recommender: StubRecommender,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    install = await issue(hub_web, node)
    registered = await api.post(NODE_REGISTER_PATH, json={"token": install, "arch": "arm64"})
    assert registered.status_code == 200
    assert_plain_json(registered)
    token = registered.json()["node_token"]
    assert set(registered.json()) == {"node_token"}

    empty = await beat(api, token)
    assert (empty.status_code, empty.json()) == (200, {"protocol": 1, "recommended": None})
    assert_plain_json(empty)
    recommender.release = Release(version="v1.4.0", sequence=8)
    offered = await beat(api, token)
    assert offered.json() == {"protocol": 1, "recommended": {"version": "v1.4.0", "sequence": 8}}

    again = await api.post(NODE_REGISTER_PATH, json={"token": install, "arch": "arm64"})
    assert (again.status_code, again.json()) == (403, {"error": "token_invalid"})
    assert (await beat(api, new_plain())).status_code == 401

    stored = await _dump_database(hub_web)
    for text in (caplog.text, stored, empty.text, offered.text, again.text):
        assert CLIENT_ADDRESS not in text
        assert install not in text
        assert token not in text


async def _dump_database(env: HubWebEnv) -> str:
    async with env.context.session_factory() as session:
        rows = [row for model in (AuditLog, Node, NodeInstallToken) for row in await session.scalars(select(model))]
    return repr([{column.key: getattr(row, column.key) for column in row.__table__.columns} for row in rows])


async def test_rejected_requests_do_not_log_their_content(
    api: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    token = new_plain()
    bad = await api.post(NODE_REGISTER_PATH, json={"token": token, "arch": "arm64", "extra": 1})
    assert (bad.status_code, bad.json()) == (422, {"error": "request_invalid"})
    refused = await api.post(NODE_REGISTER_PATH, json={"token": token, "arch": "arm64"})
    assert refused.status_code == 403
    denied = await beat(api, token)
    assert denied.status_code == 401
    for text in (caplog.text, bad.text, refused.text, denied.text):
        assert token not in text
        assert CLIENT_ADDRESS not in text


async def test_disabled_user_and_missing_header_look_the_same(
    api: httpx.AsyncClient, hub_web: HubWebEnv, make_hub_user: Any, make_node: MakeNode
) -> None:
    user: TestUser = await make_hub_user()
    token = await enroll(hub_web.context, user.id, (await make_node(user)).public_id)
    assert (await beat(api, token)).status_code == 200
    await disable_user(hub_web.context, user.id)
    responses = [
        await beat(api, token),
        await beat(api, new_plain()),
        await api.post(NODE_HEARTBEAT_PATH, content=report_json(), headers=JSON_HEADERS),
        await api.post(
            NODE_HEARTBEAT_PATH, content=report_json(), headers={**JSON_HEADERS, "Authorization": f"Basic {token}"}
        ),
        await api.post(
            NODE_HEARTBEAT_PATH,
            content=report_json(),
            headers=[*bearer(token).items(), ("Authorization", f"Bearer {token}")],
        ),
        await beat(api, token + "x"),
    ]
    for response in responses:
        assert (response.status_code, response.json()) == (401, {"error": "token_invalid"})
        assert response.headers["www-authenticate"] == "Bearer"
        assert_plain_json(response)


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"not json",
        b"[]",
        b"null",
        b"\xff\xfe",
        b"[" * (NODE_REQUEST_MAX_BYTES - 1),
        b'{"token": null}',
    ],
    ids=["empty", "text", "list", "null", "binary", "nested", "wrong-type"],
)
async def test_malformed_body_is_422(api: httpx.AsyncClient, path: str, body: bytes) -> None:
    response = await api.post(path, content=body, headers=bearer(new_plain()))
    assert (response.status_code, response.json()) == (422, {"error": "request_invalid"})
    assert_plain_json(response)


async def test_duplicate_keys_are_422(api: httpx.AsyncClient) -> None:
    token = json.dumps(new_plain())
    register = f'{{"token": {token}, "token": {token}, "arch": "arm64"}}'
    heartbeat = json.dumps(report_body())[:-1] + ', "sequence": 6}'
    for path, body in ((NODE_REGISTER_PATH, register), (NODE_HEARTBEAT_PATH, heartbeat)):
        response = await api.post(path, content=body, headers=bearer(new_plain()))
        assert response.status_code == 422


@pytest.mark.parametrize("path", PATHS)
async def test_oversized_body_is_413(api: httpx.AsyncClient, path: str) -> None:
    async def chunks() -> AsyncIterator[bytes]:
        for _ in range(3):
            yield b" " * (NODE_REQUEST_MAX_BYTES // 2)

    for content in (b" " * (NODE_REQUEST_MAX_BYTES + 1), chunks()):
        response = await api.post(path, content=content, headers=bearer(new_plain()))
        assert (response.status_code, response.json()) == (413, {"error": "request_too_large"})
        assert_plain_json(response)


async def test_body_at_the_limit_is_accepted(api: httpx.AsyncClient, hub_web: HubWebEnv, node: Node) -> None:
    token = await enroll(hub_web.context, hub_web.owner.id, node.public_id)
    body = report_json().ljust(NODE_REQUEST_MAX_BYTES)
    assert (await api.post(NODE_HEARTBEAT_PATH, content=body, headers=bearer(token))).status_code == 200


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("content_type", [None, "text/plain", "application/x-www-form-urlencoded", "application/jsonp"])
async def test_wrong_content_type_is_415(api: httpx.AsyncClient, path: str, content_type: str | None) -> None:
    headers = {"Authorization": f"Bearer {new_plain()}"}
    if content_type is not None:
        headers["Content-Type"] = content_type
    response = await api.post(path, content=report_json(), headers=headers)
    assert (response.status_code, response.json()) == (415, {"error": "content_type_unsupported"})
    assert_plain_json(response)


async def test_charset_parameter_is_accepted(api: httpx.AsyncClient, hub_web: HubWebEnv, node: Node) -> None:
    token = await enroll(hub_web.context, hub_web.owner.id, node.public_id)
    headers = {**bearer(token), "Content-Type": "Application/JSON; charset=utf-8"}
    assert (await api.post(NODE_HEARTBEAT_PATH, content=report_json(), headers=headers)).status_code == 200


async def test_cookie_is_neither_needed_nor_trusted(hub_web: HubWebEnv, recommender: StubRecommender) -> None:
    """已登录的浏览器会话换不来节点身份，也不会被 CSRF 检查或登录跳转拦下。"""
    response = await hub_web.client.post(NODE_HEARTBEAT_PATH, content=report_json(), headers=JSON_HEADERS)
    assert (response.status_code, response.json()) == (401, {"error": "token_invalid"})


@pytest.mark.parametrize("path", PATHS)
async def test_only_post_is_allowed(api: httpx.AsyncClient, path: str) -> None:
    assert (await api.get(path)).status_code == 405


async def test_register_is_limited_per_source(api: httpx.AsyncClient, hub_web: HubWebEnv, node: Node) -> None:
    install = await issue(hub_web, node)
    for _ in range(REGISTER_MAX_PER_HOUR):
        response = await api.post(NODE_REGISTER_PATH, json={"token": new_plain(), "arch": "amd64"})
        assert response.status_code == 403
    limited = await api.post(NODE_REGISTER_PATH, json={"token": install, "arch": "amd64"})
    assert (limited.status_code, limited.json()) == (429, {"error": "rate_limited"})
    assert_plain_json(limited)
    # 被挡下的请求没有用掉安装令牌，换个来源仍可登记
    transport = httpx.ASGITransport(app=api._transport.app, client=("198.51.100.9", 40000))
    async with httpx.AsyncClient(transport=transport, base_url=HUB_BASE_URL) as other:
        assert (await other.post(NODE_REGISTER_PATH, json={"token": install, "arch": "amd64"})).status_code == 200


async def test_invalid_tokens_are_limited_per_source(api: httpx.AsyncClient, hub_web: HubWebEnv, node: Node) -> None:
    token = await enroll(hub_web.context, hub_web.owner.id, node.public_id)
    assert (await beat(api, token)).status_code == 200
    for index in range(INVALID_TOKEN_MAX_PER_HOUR):
        presented = new_plain() if index % 2 else "short"
        assert (await beat(api, presented)).status_code == 401
    assert (await beat(api, new_plain())).status_code == 429
    # 同一出口地址后面的正常服务器不受连累
    assert (await beat(api, token)).status_code == 200


async def test_total_heartbeats_are_limited_before_the_database(
    api: httpx.AsyncClient, hub_web: HubWebEnv, node: Node, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同一来源的总数有宽松的上限，超过之后不再查库；换个来源不受影响。"""
    assert HEARTBEAT_MAX_PER_SOURCE_PER_HOUR >= NODES_BEHIND_ONE_ADDRESS * HEARTBEAT_MAX_PER_HOUR
    token = await enroll(hub_web.context, hub_web.owner.id, node.public_id)
    limiters = node_api_routes.NodeApiLimiters(heartbeat=WindowRateLimiter(SMALL_LIMIT))
    app = api._transport.app
    monkeypatch.setattr(app.state, "node_api_limiters", limiters)
    for _ in range(SMALL_LIMIT):
        assert (await beat(api, new_plain())).status_code == 401
    seen: list[str] = []

    async def handle(presented: str, _report: object) -> None:
        seen.append(presented)

    monkeypatch.setattr(hub_web.context.heartbeats, "handle", handle)
    limited = await beat(api, token)
    assert (limited.status_code, limited.json()) == (429, {"error": "rate_limited"})
    assert_plain_json(limited)
    assert seen == []
    transport = httpx.ASGITransport(app=app, client=("198.51.100.9", 40000))
    async with httpx.AsyncClient(transport=transport, base_url=HUB_BASE_URL) as other:
        assert (await beat(other, token)).status_code == 200
    assert seen == [token]


async def test_concurrent_invalid_tokens_do_not_exceed_the_limit(api: httpx.AsyncClient) -> None:
    replies = await asyncio.gather(*(beat(api, new_plain()) for _ in range(INVALID_TOKEN_MAX_PER_HOUR * 2)))
    refused = [reply.status_code for reply in replies]
    assert (refused.count(401), refused.count(429)) == (INVALID_TOKEN_MAX_PER_HOUR, INVALID_TOKEN_MAX_PER_HOUR)


async def test_heartbeat_is_limited_per_token(api: httpx.AsyncClient, hub_web: HubWebEnv, node: Node) -> None:
    token = await enroll(hub_web.context, hub_web.owner.id, node.public_id)
    for _ in range(HEARTBEAT_MAX_PER_HOUR):
        assert (await beat(api, token)).status_code == 200
    limited = await beat(api, token)
    assert (limited.status_code, limited.json()) == (429, {"error": "rate_limited"})


async def test_validation_errors_do_not_echo_the_input(api: httpx.AsyncClient) -> None:
    api._transport.app.add_api_route(PROBE_API_PATH, probe_api)
    await assert_long_password_is_not_echoed(api)
    await assert_api_error_has_no_input(api)


def test_limits_come_from_contract() -> None:
    limiters = node_api_routes.NodeApiLimiters()
    assert limiters.register._max_hits == REGISTER_MAX_PER_HOUR
    assert limiters.invalid_token._max_hits == INVALID_TOKEN_MAX_PER_HOUR
    assert limiters.heartbeat._max_hits == HEARTBEAT_MAX_PER_SOURCE_PER_HOUR
