"""假平台：按「主机 + 路径」登记响应的 ``httpx`` 传输层，记下收到的每个请求；没登记的地址返回 404。"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from inspect import isawaitable
from typing import Any

import httpx

Reply = httpx.Response | Exception | Callable[[httpx.Request], httpx.Response | Awaitable[httpx.Response]]


async def no_sleep(_: float) -> None:
    """测试里不真的等请求间隔。"""


def html(text: str, status: int = 200, **headers: str) -> httpx.Response:
    return httpx.Response(status, text=text, headers={"content-type": "text/html;charset=utf-8", **headers})


def redirect(location: str, *cookies: str, status: int = 302) -> httpx.Response:
    return httpx.Response(status, headers=[("location", location), *(("set-cookie", c) for c in cookies)])


def with_cookies(payload: Any, *cookies: str) -> httpx.Response:
    return httpx.Response(200, json=payload, headers=[("set-cookie", c) for c in cookies])


@dataclass
class FakePlatform:
    """``replies`` 的键是 ``主机/路径``；值是列表时依次使用，最后一个一直用下去。"""

    replies: dict[str, Reply | list[Reply]] = field(default_factory=dict)
    requests: list[httpx.Request] = field(default_factory=list)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=self.transport())

    def sent_to(self, target: str) -> list[httpx.Request]:
        return [request for request in self.requests if self._target(request) == target]

    @staticmethod
    def _target(request: httpx.Request) -> str:
        return f"{request.url.host}{request.url.path}"

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        reply = self.replies.get(self._target(request), httpx.Response(404))
        if isinstance(reply, list):
            reply = reply.pop(0) if len(reply) > 1 else reply[0]
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, httpx.Response):
            # 同一个 Response 只能读一次，每次复制一份
            return httpx.Response(reply.status_code, headers=reply.headers.raw, content=reply.content)
        answer = reply(request)
        return await answer if isawaitable(answer) else answer
