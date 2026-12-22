"""OneBot 11 正向 WebSocket 客户端：动作调用、事件分发、断线重连。

同一条 WebSocket 连接上既收事件也收动作响应，用 OneBot 的 echo 字段把响应配对回请求。
"""

import asyncio
import json
import logging
import uuid
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidURI

from note_cue.consts.onebot_consts import (
    ACTION_TIMEOUT_SECONDS,
    AUTH_HEADER,
    AUTH_SCHEME,
    EVENT_DROP_LOG_INTERVAL,
    EVENT_QUEUE_SIZE,
    ON_CONNECTED_RETRY_INITIAL_DELAY_SECONDS,
    ON_CONNECTED_RETRY_MAX_DELAY_SECONDS,
    RECONNECT_BACKOFF_FACTOR,
    RECONNECT_INITIAL_DELAY_SECONDS,
    RECONNECT_MAX_DELAY_SECONDS,
    RESPONSE_STATUS_OK,
    RETCODE_OK,
    ActionName,
)

logger = logging.getLogger(__name__)

UNPARSABLE_URL = "<unparsable url>"
IPV6_SEPARATOR = ":"
CLOSE_TIMEOUT_SECONDS = 3.0
"""关闭连接时等对端回应的上限；对端没响应时不拖住运行时的停止。"""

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
        self._is_initialized = False
        """当前（或上一个）连接是否完成过初始化；完成过才把重连间隔退回初值。"""
        self._loggable_url = loggable_url(ws_url)
        self.dropped_events = 0
        """事件队列满时被丢弃的事件累计数（丢最旧的）；被丢的消息靠重连后的补漏取回。"""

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
            on_connected: 每次（重新）连上后的异步回调，与事件接收并发执行，用于初始化或补漏；
                抛出任何异常都会在同一连接上按指数退避重试，直到成功或连接断开。

        连上又马上断开（如 token 不对被对端关掉）时间隔继续加长，不会每秒重连一次。
        预期之外的异常照常抛出，由调用方决定怎么处理。
        """
        delay = RECONNECT_INITIAL_DELAY_SECONDS
        while not self._stopping:
            try:
                self._is_initialized = False
                await self._serve_one_connection(on_event, on_connected)
                reason = "closed by peer"
            except InvalidURI:
                # 异常文本里有完整地址（可能带 token），不进日志
                reason = "invalid url"
            except (OSError, InvalidHandshake, ConnectionClosed, TimeoutError) as e:
                reason = repr(e)
            if self._stopping:
                return
            if self._is_initialized:
                delay = RECONNECT_INITIAL_DELAY_SECONDS
            logger.warning("onebot connection failed, url=%s, retry in %.0fs: %s", self._loggable_url, delay, reason)
            await asyncio.sleep(delay)
            delay = min(delay * RECONNECT_BACKOFF_FACTOR, RECONNECT_MAX_DELAY_SECONDS)

    async def stop(self) -> None:
        """停止常驻循环并关闭连接。"""
        self._stopping = True
        if self._ws is not None:
            await self._ws.close()

    async def _serve_one_connection(self, on_event: EventHandler, on_connected: ConnectedHandler | None) -> None:
        headers = {AUTH_HEADER: f"{AUTH_SCHEME} {self._token}"} if self._token else None
        # OneBot 是到槽位容器的内部连接：proxy=None 让 websockets 不读系统代理与 *_proxy 环境变量，一律直连
        async with connect(
            self._ws_url, additional_headers=headers, proxy=None, close_timeout=CLOSE_TIMEOUT_SECONDS
        ) as ws:
            if self._stopping:
                # 握手期间被 stop()：那时还没有连接可关
                return
            self._ws = ws
            logger.info("onebot connected, url=%s", self._loggable_url)
            events: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(EVENT_QUEUE_SIZE)
            tasks = [asyncio.create_task(self._handle_events(events, on_event))]
            if on_connected is None:
                self._is_initialized = True
            else:
                tasks.append(asyncio.create_task(self._run_on_connected(on_connected)))
            try:
                closed = await self._receive(ws, events)
                # 已收到的事件处理完再退出；此时连接已断，回调里再调用动作会立即失败而不是等待
                await events.put(None)
                await tasks[0]
            finally:
                # 初始化没做完的不再做；本任务被取消时，没处理完的事件丢弃，由重连后的补漏取回
                await _cancel_and_wait(tasks)
            logger.info("onebot disconnected, url=%s", self._loggable_url)
            if closed is not None:
                raise closed

    async def _receive(
        self, ws: ClientConnection, events: asyncio.Queue[dict[str, Any] | None]
    ) -> ConnectionClosed | None:
        """接收直到连接断开；异常断开时返回原因，正常关闭返回 None。"""
        try:
            async for raw in ws:
                self._dispatch(raw, events)
        except ConnectionClosed as e:
            return e
        finally:
            self._ws = None
            self._fail_pending()
        return None

    async def _run_on_connected(self, on_connected: ConnectedHandler) -> None:
        """执行初始化回调，失败后退避重试；连接断开时本任务会被取消，或在下次重试前发现已断开而退出。

        初始化失败而连接保持时不重试，会让登录账号、群列表、补漏、合并转发展开一直缺失，所以这里接住所有异常。
        """
        delay = ON_CONNECTED_RETRY_INITIAL_DELAY_SECONDS
        attempt = 0
        while not self._stopping and self._ws is not None:
            attempt += 1
            try:
                await on_connected(self)
                self._is_initialized = True
                return
            except Exception:
                # 异常信息只含动作名、返回码与异常类型；数据库参数已由引擎 hide_parameters 隐去
                logger.exception("on_connected handler failed, attempt=%d, retry in %.1fs", attempt, delay)
            await asyncio.sleep(delay)
            delay = min(delay * RECONNECT_BACKOFF_FACTOR, ON_CONNECTED_RETRY_MAX_DELAY_SECONDS)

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

    def _dispatch(self, raw: str | bytes, events: asyncio.Queue[dict[str, Any] | None]) -> None:
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            logger.warning("onebot sent non-json frame, length=%d", len(raw))
            return
        if not isinstance(payload, dict):
            logger.warning("onebot sent non-object frame, length=%d", len(raw))
            return
        echo = payload.get("echo")
        if echo is not None:
            future = self._pending.get(echo)
            if future is not None and not future.done():
                future.set_result(payload)
            return
        self._enqueue_event(payload, events)

    def _enqueue_event(self, payload: dict[str, Any], events: asyncio.Queue[dict[str, Any] | None]) -> None:
        """放入事件队列；队列满时丢弃最旧的一条，而不是阻塞接收循环。

        接收循环一旦阻塞就读不到动作响应，而唯一的消费者可能正等着这个响应（如展开合并转发），
        两边互等到超时。丢最旧的事件后计数告警，被丢的群消息靠重连后的补漏取回。
        """
        if events.full():
            events.get_nowait()
            self.dropped_events += 1
            if self.dropped_events % EVENT_DROP_LOG_INTERVAL == 1:
                logger.warning("onebot event queue full, dropped oldest events, total_dropped=%d", self.dropped_events)
        events.put_nowait(payload)

    def _fail_pending(self) -> None:
        for future in self._pending.values():
            if not future.done():
                future.set_exception(OneBotConnectionError("connection closed before response"))
        self._pending.clear()


async def _cancel_and_wait(tasks: list[asyncio.Task[None]]) -> None:
    """取消还没结束的任务并等它们退出。"""
    unfinished = [task for task in tasks if not task.done()]
    for task in unfinished:
        task.cancel()
    if unfinished:
        await asyncio.wait(unfinished)


def loggable_url(url: str) -> str:
    """去掉 URL 里的用户信息、查询串与片段后再写日志：有人把 token 写进查询串时不至于泄露。

    Args:
        url: 原始地址。

    Returns:
        只含协议、主机、端口与路径的地址；解析失败时返回占位文本。
    """
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return UNPARSABLE_URL
    host = parts.hostname or ""
    if IPV6_SEPARATOR in host:
        host = f"[{host}]"
    netloc = f"{host}:{port}" if port is not None else host
    return urlunsplit((parts.scheme, netloc, parts.path, "", ""))


def _unwrap_response(action: str, response: dict[str, Any]) -> Any:
    retcode = response.get("retcode", RETCODE_OK)
    if response.get("status") != RESPONSE_STATUS_OK or retcode != RETCODE_OK:
        message = response.get("wording") or response.get("message") or ""
        raise OneBotError(action, retcode, message)
    return response.get("data")
