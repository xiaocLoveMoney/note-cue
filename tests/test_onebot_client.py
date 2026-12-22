"""用本地假 OneBot 实现（websockets 服务端）验证客户端：鉴权头、echo 配对、事件分发、失败响应。"""

import asyncio
import json
import logging
import secrets
from typing import Any

import pytest
from websockets.asyncio.server import ServerConnection, serve

from note_cue.consts.onebot_consts import ActionName
from note_cue.manager import onebot_client as onebot_module
from note_cue.manager.onebot_client import OneBotClient, OneBotError

TOKEN_BYTES = 16
TOKEN = secrets.token_urlsafe(TOKEN_BYTES)
"""OneBot access token：运行时生成，仓库里不出现像凭据的字面量。"""
LOGIN_INFO = {"user_id": 10001, "nickname": "bot"}
GROUP_EVENT = {"post_type": "message", "message_type": "group", "group_id": 20002, "message": []}
WAIT_SECONDS = 5


async def _fake_onebot(ws: ServerConnection) -> None:
    if ws.request.headers.get("Authorization") != f"Bearer {TOKEN}":
        await ws.close(code=1008)
        return
    await ws.send(json.dumps(GROUP_EVENT))
    async for raw in ws:
        request = json.loads(raw)
        if request["action"] == ActionName.GET_LOGIN_INFO:
            response = {"status": "ok", "retcode": 0, "data": LOGIN_INFO, "echo": request["echo"]}
        else:
            response = {"status": "failed", "retcode": 1404, "wording": "unsupported", "echo": request["echo"]}
        await ws.send(json.dumps(response))


@pytest.fixture
async def onebot_url():
    async with serve(_fake_onebot, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        yield f"ws://127.0.0.1:{port}"


async def test_call_and_event_dispatch(onebot_url: str) -> None:
    client = OneBotClient(onebot_url, TOKEN)
    events: list[dict[str, Any]] = []
    results: dict[str, Any] = {}

    async def on_event(event: dict[str, Any]) -> None:
        events.append(event)

    async def on_connected(conn: OneBotClient) -> None:
        results["login"] = await conn.call(ActionName.GET_LOGIN_INFO)
        with pytest.raises(OneBotError) as exc_info:
            await conn.call(ActionName.GET_GROUP_NOTICE, {"group_id": 20002})
        results["error_retcode"] = exc_info.value.retcode
        await conn.stop()

    await asyncio.wait_for(client.run(on_event, on_connected), WAIT_SECONDS)

    assert results["login"] == LOGIN_INFO
    assert results["error_retcode"] == 1404
    assert events == [GROUP_EVENT]


async def test_handler_exception_does_not_break_connection(onebot_url: str) -> None:
    client = OneBotClient(onebot_url, TOKEN)
    results: dict[str, Any] = {}

    async def failing_handler(_event: dict[str, Any]) -> None:
        raise ValueError("boom")

    async def on_connected(conn: OneBotClient) -> None:
        results["login"] = await conn.call(ActionName.GET_LOGIN_INFO)
        await conn.stop()

    await asyncio.wait_for(client.run(failing_handler, on_connected), WAIT_SECONDS)
    assert results["login"] == LOGIN_INFO


FLOOD_EVENTS = 30
SMALL_QUEUE_SIZE = 5
SHORT_TIMEOUT_SECONDS = 2.0
FAST_RETRY_SECONDS = 0.05
FORWARD_DATA = {"messages": [{"content": "年级大会"}]}


async def test_action_response_read_while_event_queue_full(monkeypatch) -> None:
    """C-8：事件处理中调用动作时队列被塞满，响应帧仍要能读到。"""
    monkeypatch.setattr(onebot_module, "EVENT_QUEUE_SIZE", SMALL_QUEUE_SIZE)
    monkeypatch.setattr(onebot_module, "ACTION_TIMEOUT_SECONDS", SHORT_TIMEOUT_SECONDS)

    async def flooding_onebot(ws: ServerConnection) -> None:
        await ws.send(json.dumps(GROUP_EVENT))
        async for raw in ws:
            request = json.loads(raw)
            for _ in range(FLOOD_EVENTS):
                await ws.send(json.dumps(GROUP_EVENT))
            await ws.send(json.dumps({"status": "ok", "retcode": 0, "data": FORWARD_DATA, "echo": request["echo"]}))

    results: list[Any] = []
    async with serve(flooding_onebot, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        client = OneBotClient(f"ws://127.0.0.1:{port}")

        async def on_event(_event: dict[str, Any]) -> None:
            if not results:
                results.append(await client.call(ActionName.GET_FORWARD_MSG, {"id": "x"}))
                await client.stop()

        await asyncio.wait_for(client.run(on_event), WAIT_SECONDS)
    assert results == [FORWARD_DATA]
    assert client.dropped_events > 0


async def test_on_connected_failure_is_retried(monkeypatch) -> None:
    """C-7：初始化失败（含非 OneBot 异常）后在同一连接上退避重试。"""
    monkeypatch.setattr(onebot_module, "ON_CONNECTED_RETRY_INITIAL_DELAY_SECONDS", FAST_RETRY_SECONDS)
    attempts: list[int] = []

    async def plain_onebot(ws: ServerConnection) -> None:
        async for raw in ws:
            request = json.loads(raw)
            await ws.send(json.dumps({"status": "ok", "retcode": 0, "data": LOGIN_INFO, "echo": request["echo"]}))

    async with serve(plain_onebot, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        client = OneBotClient(f"ws://127.0.0.1:{port}")

        async def ignore(_event: dict[str, Any]) -> None:
            return None

        async def on_connected(conn: OneBotClient) -> None:
            attempts.append(len(attempts))
            await conn.call(ActionName.GET_LOGIN_INFO)
            if len(attempts) < 3:
                raise ValueError("user_id not ready")
            await conn.stop()

        await asyncio.wait_for(client.run(ignore, on_connected), WAIT_SECONDS)
    assert len(attempts) == 3


async def test_ws_url_query_not_logged(caplog) -> None:
    """O-11：连接失败的日志里不出现 URL 查询串。"""
    secret = secrets.token_urlsafe(TOKEN_BYTES)
    client = OneBotClient(f"ws://127.0.0.1:9/?access_token={secret}")

    async def ignore(_event: dict[str, Any]) -> None:
        return None

    with caplog.at_level(logging.INFO):
        task = asyncio.create_task(client.run(ignore))
        await asyncio.sleep(FAST_RETRY_SECONDS * 4)
        await client.stop()
        await asyncio.wait_for(task, WAIT_SECONDS)
    assert "onebot connection failed" in caplog.text
    assert secret not in caplog.text
    assert "access_token" not in caplog.text


async def test_connection_ignores_proxy_environment(onebot_url: str, monkeypatch) -> None:
    """OneBot 是内部连接：环境里配了代理也直连。代理地址不可达，走了代理就连不上。"""
    for name in ("no_proxy", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
    for name in ("ws_proxy", "http_proxy", "all_proxy", "socks_proxy"):
        monkeypatch.setenv(name, "socks5h://127.0.0.1:1")
    client = OneBotClient(onebot_url, TOKEN)
    logins: list[Any] = []

    async def ignore(_event: dict[str, Any]) -> None:
        return None

    async def on_connected(conn: OneBotClient) -> None:
        logins.append(await conn.call(ActionName.GET_LOGIN_INFO))
        await conn.stop()

    await asyncio.wait_for(client.run(ignore, on_connected), WAIT_SECONDS)
    assert logins == [LOGIN_INFO]


async def test_rejected_connection_backs_off(onebot_url: str, monkeypatch, caplog) -> None:
    """token 不对时连上就被关掉：间隔逐次加长，不是每次都从头开始。"""
    monkeypatch.setattr(onebot_module, "RECONNECT_INITIAL_DELAY_SECONDS", FAST_RETRY_SECONDS)
    delays: list[float] = []
    client = OneBotClient(onebot_url, secrets.token_urlsafe(TOKEN_BYTES))
    original_sleep = asyncio.sleep

    async def record_sleep(delay: float) -> None:
        if asyncio.current_task() is runner:
            delays.append(delay)
            if len(delays) == 3:
                await client.stop()
        await original_sleep(0)

    async def ignore(_event: dict[str, Any]) -> None:
        return None

    async def on_connected(conn: OneBotClient) -> None:
        await conn.call(ActionName.GET_LOGIN_INFO)

    monkeypatch.setattr(onebot_module.asyncio, "sleep", record_sleep)
    runner = asyncio.create_task(client.run(ignore, on_connected))
    await asyncio.wait_for(runner, WAIT_SECONDS)
    assert delays == [FAST_RETRY_SECONDS, FAST_RETRY_SECONDS * 2, FAST_RETRY_SECONDS * 4]


async def test_non_object_frame_is_skipped() -> None:
    async def odd_onebot(ws: ServerConnection) -> None:
        for payload in ([], 1, None, GROUP_EVENT):
            await ws.send(json.dumps(payload))
        await ws.wait_closed()

    events: list[dict[str, Any]] = []
    async with serve(odd_onebot, "127.0.0.1", 0) as server:
        client = OneBotClient(f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}")

        async def on_event(event: dict[str, Any]) -> None:
            events.append(event)
            await client.stop()

        await asyncio.wait_for(client.run(on_event), WAIT_SECONDS)
    assert events == [GROUP_EVENT]


async def test_invalid_url_is_not_logged(caplog) -> None:
    secret = secrets.token_urlsafe(TOKEN_BYTES)
    client = OneBotClient(f"http://127.0.0.1:9/?access_token={secret}")

    async def ignore(_event: dict[str, Any]) -> None:
        return None

    task = asyncio.create_task(client.run(ignore))
    await asyncio.sleep(FAST_RETRY_SECONDS)
    assert not task.done()
    task.cancel()
    await asyncio.wait([task])
    assert "invalid url" in caplog.text and secret not in caplog.text
