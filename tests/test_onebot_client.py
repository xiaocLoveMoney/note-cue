"""用本地假 OneBot 实现（websockets 服务端）验证客户端：鉴权头、echo 配对、事件分发、失败响应。"""

import asyncio
import json
from typing import Any

import pytest
from websockets.asyncio.server import ServerConnection, serve

from note_cue.consts.onebot_consts import ActionName
from note_cue.manager.onebot_client import OneBotClient, OneBotError

TOKEN = "test-token"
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
