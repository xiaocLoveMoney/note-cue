"""测试工具：把 ``mock_onebot_server`` 起成子进程，模拟一个独立的 QQ 接入端。"""

import asyncio
import os
import secrets
import socket
import sys
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path

from websockets.asyncio.client import connect

from note_cue.consts.onebot_consts import AUTH_HEADER, AUTH_SCHEME
from note_cue.tools.mock_onebot_server import TOKEN_ENV_NAME

FIXTURE_DIR = Path(__file__).parent / "fixtures"
MODULE_NAME = "note_cue.tools.mock_onebot_server"
LOOPBACK = "127.0.0.1"
TOKEN_BYTES = 16
START_TIMEOUT_SECONDS = 20
STOP_TIMEOUT_SECONDS = 5
RETRY_DELAY_SECONDS = 0.1
DEFAULT_INTERVAL_SECONDS = 0.0

AllowPort = Callable[[int], None]
"""``conftest`` 的 ``allow_loopback_port`` 夹具。"""


@dataclass(frozen=True, slots=True)
class MockProcess:
    """一个模拟服务端子进程与它的连接信息。"""

    port: int
    token: str = field(repr=False)
    process: asyncio.subprocess.Process = field(repr=False)

    @property
    def url(self) -> str:
        """OneBot WebSocket 地址。"""
        return f"ws://{LOOPBACK}:{self.port}"

    def connect(self, token: str | None = None) -> connect:
        """连接它；``token`` 缺省用它自己的。"""
        headers = {AUTH_HEADER: f"{AUTH_SCHEME} {self.token if token is None else token}"}
        return connect(self.url, additional_headers=headers, proxy=None)

    async def kill(self) -> None:
        """强行杀掉，模拟接入端突然消失。"""
        self.process.kill()
        await asyncio.wait_for(self.process.wait(), STOP_TIMEOUT_SECONDS)


def free_loopback_port() -> int:
    """取一个系统分配的空闲端口，交给子进程监听；要连它先经 ``allow_loopback_port`` 放行。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind((LOOPBACK, 0))
        return probe.getsockname()[1]


@asynccontextmanager
async def mock_process(
    allow_port: AllowPort,
    *args: str,
    port: int | None = None,
    token: str | None = None,
    interval: float = DEFAULT_INTERVAL_SECONDS,
) -> AsyncIterator[MockProcess]:
    """起一个子进程并等到可以连接；退出时结束它。

    Args:
        allow_port: ``allow_loopback_port`` 夹具。
        args: 追加的命令行参数，如 ``--self-id``、``--tag``。
        port / token: 缺省各自新取；重启同一个接入端时传原来的。
        interval: 相邻两条消息的推送间隔（秒）。
    """
    port = port or free_loopback_port()
    token = token or secrets.token_urlsafe(TOKEN_BYTES)
    allow_port(port)
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        MODULE_NAME,
        *("--port", str(port), "--interval", str(interval), "--fixtures", str(FIXTURE_DIR), *args),
        env={**os.environ, TOKEN_ENV_NAME: token},
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    mock = MockProcess(port, token, process)
    try:
        await _wait_listening(mock)
        yield mock
    finally:
        if process.returncode is None:
            process.terminate()
        await asyncio.wait_for(process.wait(), STOP_TIMEOUT_SECONDS)


async def _wait_listening(mock: MockProcess) -> None:
    deadline = time.monotonic() + START_TIMEOUT_SECONDS
    while True:
        assert mock.process.returncode is None, f"mock server exited early, code={mock.process.returncode}"
        try:
            async with mock.connect():
                return
        except OSError:
            assert time.monotonic() < deadline, "mock server did not start in time"
            await asyncio.sleep(RETRY_DELAY_SECONDS)
