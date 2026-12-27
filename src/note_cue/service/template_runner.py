"""在可以强杀的子进程里渲染用户自定义的邮件模板（子进程一侧见 ``template_worker``）。

沙箱里的检查是协作式的：一次 C 调用（反向查找、大整数取余……）里检查不到时长，还一直占着 GIL，放在主进程里渲染会让
整个服务停住。单独的进程到时限可以直接杀掉，也看不到主进程的内存与环境变量。
"""

import asyncio
import contextlib
import logging
import os
import sys
from asyncio.subprocess import DEVNULL, PIPE, Process
from collections.abc import AsyncIterator, Mapping
from typing import Any
from weakref import WeakValueDictionary

import note_cue
from note_cue.consts.mail_template_consts import (
    MAX_RENDERED_LENGTH,
    RENDER_PROCESSES,
    RENDER_QUEUE_TIMEOUT_SECONDS,
    RENDER_TIMEOUT_GRACE_SECONDS,
    RENDER_TIMEOUT_SECONDS,
    WORKER_CWD,
    WORKER_ENV_NAMES,
    WORKER_OUTPUT_BYTES,
    WORKER_READ_CHUNK_BYTES,
)
from note_cue.service.template_sandbox import MailTemplateError, TemplateBudgetError
from note_cue.service.template_worker import (
    ERROR_KEY,
    HTML_KEY,
    IS_BUDGET_KEY,
    MISSING_LIMITS_KEY,
    decode_response,
    encode_request,
)

logger = logging.getLogger(__name__)

WORKER_MODULE = "note_cue.service.template_worker"
WORKER_COMMAND = (sys.executable, "-P", "-s", "-B", "-m", WORKER_MODULE)
"""``-P`` 不把工作目录放进模块搜索路径，``-s`` 不看用户目录里的包，``-B`` 不写字节码。"""
PYTHON_PATH_NAME = "PYTHONPATH"
PACKAGE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(note_cue.__file__)))
"""本项目的包所在目录。子进程换了工作目录，相对的 ``PYTHONPATH`` 会失效，所以直接给绝对路径。"""


class TemplateRunner:
    """渲染子进程的名额与生命周期。全局同时最多 ``RENDER_PROCESSES`` 个；同一个用户的排队逐个进行，占不满全部名额。"""

    def __init__(self) -> None:
        self._slots = asyncio.Semaphore(RENDER_PROCESSES)
        self._user_locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()
        self._reported_limits: set[str] = set()

    async def render(self, user_id: int, source: str, context: Mapping[str, Any]) -> str:
        """渲染一次。

        Args:
            user_id: 模板是谁的。
            source: 模板源码。
            context: 只含字典、列表、元组、字符串（含 ``Markup``）与数字。

        Raises:
            MailTemplateError: 模板出错、超出资源上限、等不到名额，或子进程起不来、异常退出。
        """
        payload = encode_request(source, context)
        async with self._slot(user_id):
            output = await self._run(user_id, payload)
        try:
            response = decode_response(output)
        except ValueError as exc:
            raise MailTemplateError("渲染进程没有给出结果") from exc
        self._report_missing_limits(response.get(MISSING_LIMITS_KEY, []))
        if ERROR_KEY in response:
            raise (TemplateBudgetError if response.get(IS_BUDGET_KEY) else MailTemplateError)(response[ERROR_KEY])
        html: str = response[HTML_KEY]
        if len(html) > MAX_RENDERED_LENGTH:
            raise TemplateBudgetError(f"渲染结果过长，超过 {MAX_RENDERED_LENGTH} 个字符")
        return html

    @contextlib.asynccontextmanager
    async def _slot(self, user_id: int) -> AsyncIterator[None]:
        """先排该用户自己的队，再占一个全局名额；锁没人用时自动回收。"""
        lock = self._user_locks.setdefault(user_id, asyncio.Lock())
        async with contextlib.AsyncExitStack() as stack:
            try:
                async with asyncio.timeout(RENDER_QUEUE_TIMEOUT_SECONDS):
                    await stack.enter_async_context(lock)
                    await stack.enter_async_context(self._slots)
            except TimeoutError as exc:
                raise TemplateBudgetError("正在渲染的模板太多，请稍后再试") from exc
            yield

    async def _run(self, user_id: int, payload: bytes) -> bytes:
        """起一个子进程，返回它的输出；不论怎样离开，子进程都已结束并回收。"""
        environment = {name: os.environ[name] for name in WORKER_ENV_NAMES if name in os.environ}
        environment[PYTHON_PATH_NAME] = PACKAGE_ROOT
        process: Process | None = None
        try:
            async with asyncio.timeout(RENDER_TIMEOUT_SECONDS + RENDER_TIMEOUT_GRACE_SECONDS):
                process = await asyncio.create_subprocess_exec(
                    *WORKER_COMMAND, stdin=PIPE, stdout=PIPE, stderr=DEVNULL, cwd=WORKER_CWD, env=environment
                )
                output = await _exchange(process, payload)
                code = await process.wait()
        except TimeoutError as exc:
            logger.warning("mail template worker timed out, user_id=%d", user_id)
            raise TemplateBudgetError("渲染超时") from exc
        except OSError as exc:
            logger.error("mail template worker failed to start, user_id=%d, error=%s", user_id, exc)
            raise MailTemplateError("渲染进程没能启动") from exc
        finally:
            if process is not None:
                await _reap(process)
        if code != 0:
            # 负数是被信号结束的：CPU 时间用完、内核因内存不足杀掉等
            logger.warning("mail template worker exited abnormally, user_id=%d, code=%d", user_id, code)
            raise TemplateBudgetError("渲染进程异常退出，模板可能用了过多内存或时间")
        return output

    def _report_missing_limits(self, names: list[str]) -> None:
        """有的系统设不了某项上限（macOS 的 ``RLIMIT_AS``），每项只提醒一次。"""
        for name in sorted(set(names) - self._reported_limits):
            self._reported_limits.add(name)
            logger.warning("mail template worker runs without %s: not supported by this system", name)


async def _exchange(process: Process, payload: bytes) -> bytes:
    """写入请求、读完输出。子进程读完请求才开始输出，先写后读不会互相等住。

    Raises:
        TemplateBudgetError: 输出过大。
    """
    if process.stdin is None or process.stdout is None:
        raise RuntimeError("worker pipes are missing")
    try:
        process.stdin.write(payload)
        await process.stdin.drain()
    except (BrokenPipeError, ConnectionResetError):
        logger.warning("mail template worker exited before reading its input")
    process.stdin.close()
    output = bytearray()
    while chunk := await process.stdout.read(WORKER_READ_CHUNK_BYTES):
        output += chunk
        if len(output) > WORKER_OUTPUT_BYTES:
            raise TemplateBudgetError("渲染结果过长")
    return bytes(output)


async def _reap(process: Process) -> None:
    """强杀还没结束的子进程并回收，不留僵尸进程。"""
    if process.returncode is None:
        # 正好在这时自己退出了就不用杀
        with contextlib.suppress(ProcessLookupError):
            process.kill()
    if process.stdout is not None:
        # 管道里没读走的内容会让 wait 一直等下去
        while await process.stdout.read(WORKER_READ_CHUNK_BYTES):
            pass
    await process.wait()
