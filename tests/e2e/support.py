"""端到端演练的工具：docker 命令、节点容器里的操作、带终端的应答、网页客户端。"""

import html
import json
import os
import pty
import re
import select
import ssl
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import httpcore
import httpx
import pyotp

LABEL = "nc4e2e=1"
PREFIX = "nc4e2e-"
ZONE = "nc4e2e.internal"
STATE_DIR = "/var/lib/note-cue-node"
DEPLOY_DIR = "/opt/note-cue"
TOTP_STEP_SECONDS = 30
COMMAND_TIMEOUT_SECONDS = 1200
CSRF_PATTERN = re.compile(r'name="csrf_token" value="([^"]+)"')
SEED_PATTERN = re.compile(r'class="totp-seed">([^<]+)<')


# 每个二步验证密钥最近用过的时间步；同一账号会从几个客户端登录
_used_steps: dict[str, int] = {}
# 上一次运行可能刚用过现在这个时间步
_first_step = int(time.time()) // TOTP_STEP_SECONDS


class E2EError(Exception):
    """演练的某一步与预期不符。"""


def log(message: str) -> None:
    """打印一行带时间的进度。"""
    print(f"{time.strftime('%H:%M:%S')} {message}", flush=True)


def check(condition: object, message: str) -> None:
    """核对一条预期，不符时停止演练。

    Raises:
        E2EError: 条件不成立。
    """
    if not condition:
        raise E2EError(message)
    log(f"  ✓ {message}")


def run(command: Sequence[str], *, is_checked: bool = True, stdin: str | None = None, **options: Any) -> str:
    """执行命令并返回标准输出与错误输出。

    Raises:
        E2EError: 要求成功但退出码不是 0。
    """
    completed = subprocess.run(
        list(command),
        input=stdin,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=COMMAND_TIMEOUT_SECONDS,
        check=False,
        **options,
    )
    if is_checked and completed.returncode != 0:
        raise E2EError(f"命令失败（{completed.returncode}）：{' '.join(command)[:200]}\n{completed.stdout[-4000:]}")
    return completed.stdout.strip()


def docker(*arguments: str, **options: Any) -> str:
    """执行 docker 命令。"""
    return run(["docker", *arguments], **options)


def wait_for(probe: Callable[[], Any], what: str, seconds: float = 120, interval: float = 1.0) -> Any:
    """反复探测，直到得到真值。

    Raises:
        E2EError: 到时间仍没有等到。
    """
    deadline = time.monotonic() + seconds
    while not (value := probe()):
        if time.monotonic() >= deadline:
            raise E2EError(f"等了 {seconds:.0f} 秒没有等到：{what}")
        time.sleep(interval)
    return value


class Node:
    """一台节点容器。"""

    def __init__(self, name: str, address: str, port: int, is_heavy: bool) -> None:
        """``port`` 是映射到宿主机 127.0.0.1 上的 443。"""
        self.name = name
        self.container = f"{PREFIX}{name}"
        self.domain = f"{name}.{ZONE}"
        self.address = address
        self.port = port
        self.is_heavy = is_heavy

    def sh(self, script: str, *, is_checked: bool = True, stdin: str | None = None) -> str:
        """在节点里以 root 执行一段 shell。"""
        options = ["-i"] if stdin is not None else []
        return docker("exec", *options, self.container, "bash", "-c", script, is_checked=is_checked, stdin=stdin)

    def cli(self, arguments: str, *, is_checked: bool = True) -> str:
        """运行更新程序的一个子命令。"""
        return self.sh(f"sudo note-cue-node {arguments}", is_checked=is_checked)

    def cli_fails(self, arguments: str, reason: str) -> None:
        """核对子命令失败，并且说明里有 ``reason``。"""
        output = self.sh(f"sudo note-cue-node {arguments}; echo exit=$?")
        check(output.endswith("exit=1") and reason in output, f"note-cue-node {arguments} 被拒：{reason}")

    def talk(self, command: str, answers: Sequence[tuple[str, str]]) -> str:
        """在终端里运行命令并依次应答；``answers`` 是（提问里的文字，回答）。返回全部输出。

        Raises:
            E2EError: 退出码不是 0，或没有等到提问。
        """
        master, slave = pty.openpty()
        process = subprocess.Popen(
            ["docker", "exec", "-it", self.container, "bash", "-c", command],
            stdin=slave,
            stdout=slave,
            stderr=slave,
            close_fds=True,
        )
        os.close(slave)
        output, position, pending = "", 0, list(answers)
        deadline = time.monotonic() + COMMAND_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            if select.select([master], [], [], 1)[0]:
                try:
                    chunk = os.read(master, 65536)
                except OSError:
                    break  # Linux 上终端关闭时报 EIO
                if not chunk:
                    break
                output += chunk.decode("utf-8", errors="replace")
            elif process.poll() is not None:
                break
            if pending and (found := output.find(pending[0][0], position)) >= 0:
                position = found + len(pending[0][0])
                os.write(master, f"{pending.pop(0)[1]}\n".encode())
        os.close(master)
        code = process.wait(timeout=30)
        if code != 0 or pending:
            raise E2EError(f"终端命令没有按预期结束（退出码 {code}，还剩 {len(pending)} 个回答）\n{output[-4000:]}")
        return output.replace("\r\n", "\n")

    # ---------- 查询 ----------

    @property
    def state(self) -> dict[str, Any]:
        """更新程序的状态文件。"""
        return json.loads(self.sh(f"cat {STATE_DIR}/state.json"))

    @property
    def status(self) -> dict[str, Any]:
        """给前台看的状态文件。"""
        return json.loads(self.sh(f"cat {STATE_DIR}/public/status.json"))

    @property
    def version(self) -> str:
        """状态文件里的当前版本。"""
        return self.status["version"]

    @property
    def sequence(self) -> int:
        """状态文件里当前版本的序号。"""
        return int(self.state["current"]["sequence"])

    def compose(self, arguments: str, *, is_checked: bool = True, stdin: str | None = None) -> str:
        """经 ``compose.sh`` 操作正在运行的网站。"""
        return self.sh(f"bash {DEPLOY_DIR}/deploy/compose.sh {arguments}", is_checked=is_checked, stdin=stdin)

    def app_image(self) -> str:
        """正在运行的前台容器用的镜像标签（提交哈希）。"""
        filters = "--filter label=com.docker.compose.service=app --filter label=com.docker.compose.oneoff=False"
        return self.sh(f"docker ps {filters} --format '{{{{.Image}}}}'").rpartition(":")[2]

    def query(self, sql: str) -> str:
        """对前台的数据库执行一条 SQL，返回第一行第一列。"""
        if self.is_heavy:
            return self.compose(f'exec -T postgres psql -U note_cue -d note_cue -Atc "{sql}"').splitlines()[0]
        code = (
            "import sqlite3, sys; c = sqlite3.connect('/app/data/note_cue.db'); "
            "r = c.execute(sys.stdin.read()).fetchone(); c.commit(); print(r[0] if r else '')"
        )
        return self.compose(f'exec -T app python -c "{code}"', stdin=sql)

    def revision(self) -> str:
        """数据库的迁移版本。"""
        return self.query("SELECT version_num FROM alembic_version")

    def is_healthy(self) -> bool:
        """网站在容器网络里能不能打开。"""
        try:
            site = Site(f"https://{self.domain}", {self.domain: self.port}, None)
            return bool(site.client.get("/healthz").json()["status"] == "ok")
        except (httpx.HTTPError, ValueError, KeyError):
            return False


class _MappedBackend(httpcore.SyncBackend):
    """把域名换成 ``127.0.0.1`` 上映射出来的端口，TLS 与 Host 头仍用原来的域名。"""

    def __init__(self, ports: dict[str, int]) -> None:
        super().__init__()
        self._ports = ports

    def connect_tcp(self, host: str, port: int, **options: Any) -> httpcore.NetworkStream:
        """连接到映射的端口。"""
        return super().connect_tcp("127.0.0.1", self._ports[host], **options)


class Site:
    """一个网站的客户端，带会话与二步验证。"""

    def __init__(self, url: str, ports: dict[str, int], authority: Path | None) -> None:
        """``authority`` 是测试 CA；空值表示不核对证书（节点自己的证书由另外的步骤核对）。"""
        context = ssl.create_default_context(cafile=str(authority) if authority else None)
        if authority is None:
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
        transport = httpx.HTTPTransport(verify=context)
        transport._pool._network_backend = _MappedBackend(ports)
        self.client = httpx.Client(transport=transport, base_url=url, timeout=60, follow_redirects=False)
        self.secret = ""

    def page(self, path: str, status: int = 200) -> str:
        """打开一页，跟随本站跳转。"""
        response = self.client.get(path, follow_redirects=True)
        if response.status_code != status:
            raise E2EError(f"GET {path} 返回 {response.status_code}，预期 {status}")
        return response.text

    def post(self, path: str, source: str, status: int = 303, **fields: str) -> httpx.Response:
        """从 ``source`` 页取 CSRF token 后提交表单。"""
        match = CSRF_PATTERN.search(self.page(source))
        if match is None:
            raise E2EError(f"{source} 上没有 CSRF token")
        response = self.client.post(path, data={"csrf_token": match[1], **fields})
        if response.status_code != status:
            raise E2EError(f"POST {path} 返回 {response.status_code}，预期 {status}：{text_of(response.text)[:600]}")
        return response

    def code(self) -> str:
        """下一个没用过的验证码：同一个时间步只能用一次。"""
        while (step := int(time.time()) // TOTP_STEP_SECONDS) <= _used_steps.get(self.secret, _first_step):
            time.sleep(1)
        _used_steps[self.secret] = step
        return pyotp.TOTP(self.secret).now()

    def enable_totp(self) -> None:
        """开启二步验证。"""
        match = SEED_PATTERN.search(self.page("/account/totp"))
        if match is None:
            raise E2EError("二步验证页没有密钥")
        self.secret = match[1].strip()
        # 打开页面会换一个待绑定的密钥，所以直接用这一页的 token 提交
        csrf = CSRF_PATTERN.search(page := self.page("/account/totp"))
        self.secret = SEED_PATTERN.search(page)[1].strip()
        response = self.client.post("/account/totp/enable", data={"csrf_token": csrf[1], "code": self.code()})
        if response.status_code != 200 or "恢复码" not in response.text:
            raise E2EError(f"没能开启二步验证：{response.status_code}")


def text_of(page: str) -> str:
    """去掉标签后的文字。"""
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", page)))


def copy_text(page: str, element: str) -> str:
    """向导页上某个复制框里的文字。"""
    match = re.search(rf'id="{element}"[^>]*>([^<]+)<', page)
    if match is None:
        raise E2EError(f"页面上没有 {element}：{text_of(page)[:600]}")
    return html.unescape(match[1])


def fail(message: str) -> None:
    """报告失败并退出。"""
    print(f"e2e: 失败：{message}", file=sys.stderr, flush=True)
    raise SystemExit(1)
