"""测试网络隔离：没有注入 LLBot HTTP 客户端的 context 不产生真实网络连接。"""

import httpx
import pytest

UNUSED_LLBOT_URL = "http://127.0.0.1:1"
LLBOT_UNREACHABLE_TEXT = "连不上 LLBot"


async def test_default_context_never_opens_llbot_connection(web, network_guard, unreachable_llbot) -> None:
    # web 夹具没有注入 LLBot HTTP 客户端，用的是默认客户端（已被替换成「连不上」的传输层）
    assert web.context.settings.llbot_webui_url == UNUSED_LLBOT_URL
    assert (await web.client.get("/qq/status")).json() == {"stage": "unreachable"}
    assert LLBOT_UNREACHABLE_TEXT in (await web.client.get("/qq")).text
    # 默认 LLBot 客户端走测试里的「连不上」传输层，连 socket 都不会建
    assert network_guard.blocked == []
    assert unreachable_llbot.requests


async def test_guard_refuses_unbound_loopback_port(network_guard) -> None:
    async with httpx.AsyncClient() as client:
        with pytest.raises(httpx.ConnectError):
            await client.get(UNUSED_LLBOT_URL)
    assert network_guard.blocked == [("127.0.0.1", 1)]
