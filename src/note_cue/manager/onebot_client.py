"""OneBot 11 正向 WebSocket 客户端：动作调用、事件分发、断线重连。

同一条 WebSocket 连接上既收事件也收动作响应，用 OneBot 的 echo 字段把响应配对回请求。
"""

import asyncio
import json
import logging
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake

from note_cue.consts.onebot_consts import (
    ACTION_TIMEOUT_SECONDS,
    AUTH_HEADER,
    AUTH_SCHEME,
    EVENT_QUEUE_SIZE,
    RECONNECT_BACKOFF_FACTOR,
    RECONNECT_INITIAL_DELAY_SECONDS,
    RECONNECT_MAX_DELAY_SECONDS,
    RESPONSE_STATUS_OK,
    RETCODE_OK,
    ActionName,
)

logger = logging.getLogger(__name__)

EventHandler = Callable[[dict[str, Any]], Awaitable[None]]
ConnectedHandler = Callable[["OneBotClient"], Awaitable[None]]


class OneBotError(Exception):
    """OneBot 实现返回了失败的动作响应。"""

    def __init__(self, action: str, retcode: int, message: str) -> None:
        super().__init__(f"action={action} retcode={retcode} message={message}")
        self.action = action
        self.retcode = retcode


class OneBotConnectionError(Exception):
    """与 OneBot 实现的连接不可用（未连接或请求途中断开）。"""


class OneBotClient:
    """OneBot 11 正向 WebSocket 客户端。

    用法：构造后调用 ``run()`` 进入常驻循环；``run()`` 会在断线后按指数退避自动重连，
    每次连上后先回调 ``on_connected``（可在其中调用 ``call()``），之后逐条把事件交给 ``on_event``。
    """

    def __init__(self, ws_url: str, token: str = "") -> None:
        """
        Args:
            ws_url: 正向 WebSocket 地址，如 ``ws://127.0.0.1:3001``。
            token: OneBot access token；为空则不发送鉴权头。
        """
        self._ws_url = ws_url
        self._token = token
        self._ws: ClientConnection | None = None
        self._pending: dict[str, asyncio.Future[Any]] = {}
        self._stopping = False

    @property
    def is_connected(self) -> bool:
        """当前 WebSocket 连接是否可用。"""
        return self._ws is not None

    async def call(self, action: ActionName | str, params: dict[str, Any] | None = None) -> Any:
        """调用一个 OneBot 动作并等待响应。

        Args:
            action: 动作名。
            params: 动作参数，缺省为空。

        Returns:
            响应中的 ``data`` 字段。

        Raises:
            OneBotConnectionError: 当前未连接，或等待响应期间连接断开。
            OneBotError: OneBot 实现返回失败状态。
            TimeoutError: 超过 ``ACTION_TIMEOUT_SECONDS`` 未收到响应。
        """
        if self._ws is None:
            raise OneBotConnectionError(f"not connected, action={action}")
        echo = uuid.uuid4().hex
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[echo] = future
        request = {"action": str(action), "params": params or {}, "echo": echo}
        try:
            await self._ws.send(json.dumps(request))
            response = await asyncio.wait_for(future, ACTION_TIMEOUT_SECONDS)
        except ConnectionClosed as e:
            raise OneBotConnectionError(f"connection closed while calling action={action}") from e
        finally:
            self._pending.pop(echo, None)
        return _unwrap_response(str(action), response)

    async def run(self, on_event: EventHandler, on_connected: ConnectedHandler | None = None) -> None:
        """常驻运行：连接、分发事件，断线后自动重连，直到 ``stop()`` 被调用。

        Args:
            on_event: 每个事件的异步回调；回调抛出的异常会被记录，不会中断连接。
            on_connected: 每次（重新）连上后的异步回调，与事件接收并发执行，用于初始化或补漏。
        """
        delay = RECONNECT_INITIAL_DELAY_SECONDS
        while not self._stopping:
            try:
                await self._serve_one_connection(on_event, on_connected)
                delay = RECONNECT_INITIAL_DELAY_SECONDS
            except (OSError, InvalidHandshake, ConnectionClosed, TimeoutError) as e:
                logger.warning("onebot connection failed, url=%s, retry in %.0fs: %r", self._ws_url, delay, e)
            if self._stopping:
                return
            await asyncio.sleep(delay)
            delay = min(delay * RECONNECT_BACKOFF_FACTOR, RECONNECT_MAX_DELAY_SECONDS)

    async def stop(self) -> None:
        """停止常驻循环并关闭连接。"""
        self._stopping = True
        if self._ws is not None:
            await self._ws.close()

    async def _serve_one_connection(self, on_event: EventHandler, on_connected: ConnectedHandler | None) -> None:
        headers = {AUTH_HEADER: f"{AUTH_SCHEME} {self._token}"} if self._token else None
        async with connect(self._ws_url, additional_headers=headers) as ws:
            self._ws = ws
            logger.info("onebot connected, url=%s", self._ws_url)
            init_task = asyncio.create_task(self._run_on_connected(on_connected)) if on_connected else None
            events: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(EVENT_QUEUE_SIZE)
            event_task = asyncio.create_task(self._handle_events(events, on_event))
            try:
                async for raw in ws:
                    await self._dispatch(raw, events)
            finally:
                self._ws = None
                self._fail_pending()
                # 已收到的事件处理完再退出；此时连接已断，回调里再调用动作会立即失败而不是等待
                await events.put(None)
                await event_task
                if init_task is not None and not init_task.done():
                    init_task.cancel()
            logger.info("onebot disconnected, url=%s", self._ws_url)

    async def _run_on_connected(self, on_connected: ConnectedHandler) -> None:
        try:
            await on_connected(self)
        except (OneBotError, OneBotConnectionError, TimeoutError):
            logger.exception("on_connected handler failed")

    @staticmethod
    async def _handle_events(events: asyncio.Queue[dict[str, Any] | None], on_event: EventHandler) -> None:
        """按到达顺序逐个处理事件，取到 None 时结束。

        不在接收循环里直接处理：事件回调可能要调用动作（如展开合并转发），而动作的响应也靠接收循环读取，
        在循环里等响应会把自己卡到超时。
        """
        while True:
            payload = await events.get()
            if payload is None:
                return
            try:
                await on_event(payload)
            except Exception:
                # 事件处理是业务回调，任何异常都不应打断连接；记录堆栈与事件类型便于排查
                logger.exception("event handler failed, post_type=%s", payload.get("post_type"))

    async def _dispatch(self, raw: str | bytes, events: asyncio.Queue[dict[str, Any] | None]) -> None:
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            logger.warning("onebot sent non-json frame, length=%d", len(raw))
            return
        echo = payload.get("echo")
        if echo is not None:
            future = self._pending.get(echo)
            if future is not None and not future.done():
                future.set_result(payload)
            return
        await events.put(payload)

    def _fail_pending(self) -> None:
        for future in self._pending.values():
            if not future.done():
                future.set_exception(OneBotConnectionError("connection closed before response"))
        self._pending.clear()


def _unwrap_response(action: str, response: dict[str, Any]) -> Any:
    retcode = response.get("retcode", RETCODE_OK)
    if response.get("status") != RESPONSE_STATUS_OK or retcode != RETCODE_OK:
        message = response.get("wording") or response.get("message") or ""
        raise OneBotError(action, retcode, message)
    return response.get("data")
