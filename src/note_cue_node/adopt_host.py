"""接管要用到的系统能力：Docker、systemd、文件属主、本机网站的探测。测试时替换 ``AdoptHost`` 的各项。

删除容器与网络一律先按 compose 项目标签列出再删，不按名字前缀匹配：这台服务器上可能还有别的服务。
"""

import json
import os
import re
import socket
import ssl
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from note_cue_node.consts import (
    COMMAND_TIMEOUT_SECONDS,
    IMAGE_PULL_TIMEOUT_SECONDS,
    LOCAL_HTTPS_PORT,
    LOCAL_SITE_URL,
    LOOPBACK_ADDRESS,
    MEMINFO_PATH,
    NGINX_DIR,
    PROBE_TIMEOUT_SECONDS,
    PROGRAM_NAME,
    RESTART_TIMEOUT_SECONDS,
    SAFE_PATH,
    STOP_TIMEOUT_SECONDS,
    SYSTEMCTL_PATH,
    SYSTEMD_MARK_PATH,
)
from note_cue_node.deployment import run_command
from note_cue_node.errors import NodeError
from note_cue_node.site import is_hub_reachable

PROJECT_LABEL = "com.docker.compose.project"
SERVICE_LABEL = "com.docker.compose.service"
WORKING_DIR_LABEL = "com.docker.compose.project.working_dir"
_ENVIRONMENT = {"PATH": SAFE_PATH, "HOME": "/root", "LANG": "C.UTF-8"}
_VERSION_PATTERN = re.compile(r"v?(\d{1,5})\.(\d{1,5})(?:\.(\d{1,5}))?")
_MEMORY_PATTERN = re.compile(r"^MemAvailable:\s+(\d+) kB$", re.MULTILINE)
_KB_PER_MB = 1024
_LOGIN_PATH = "/login"
# 只取用得到的字段：完整的 inspect 里有环境变量，也就是全部密钥
_CONTAINER_FORMAT = (
    '{"id":{{json .Id}},"image":{{json .Config.Image}},"labels":{{json .Config.Labels}},'
    '"is_running":{{json .State.Running}},"started_at":{{json .State.StartedAt}},'
    '"bindings":{{json .HostConfig.PortBindings}}}'
)
_NETWORK_FORMAT = '{"labels":{{json .Labels}},"ipam":{{json .IPAM.Config}},"containers":{{json .Containers}}}'
_ID_AND_PROJECT_FORMAT = f'{{{{.ID}}}} {{{{.Label "{PROJECT_LABEL}"}}}}'

RunCommand = Callable[..., bytes | None]


@dataclass(frozen=True)
class Container:
    """一个容器里与接管有关的部分。"""

    id: str
    image: str
    service: str
    working_dir: str
    is_running: bool
    started_at: str
    bindings: tuple[tuple[str, str, str], ...]
    """发布到宿主机的端口：容器端口、宿主机地址、宿主机端口。"""


@dataclass(frozen=True)
class Network:
    """一个网络里与接管有关的部分。"""

    project: str
    pools: tuple[tuple[str, str], ...]
    """网段与网关。"""
    container_ids: frozenset[str]


def get_owner(path: Path) -> tuple[int, int]:
    """文件的 uid 与 gid，不跟随符号链接。"""
    status = path.lstat()
    return status.st_uid, status.st_gid


def set_owner(path: Path, uid: int, gid: int) -> None:
    """改属主，不跟随符号链接。"""
    os.chown(path, uid, gid, follow_symlinks=False)


def available_memory_mb() -> int:
    """现在可用的内存。

    Raises:
        ValueError: 系统没有给出这一项。
    """
    match = _MEMORY_PATTERN.search(Path(MEMINFO_PATH).read_text(encoding="ascii"))
    if match is None:
        raise ValueError("系统没有给出可用内存")
    return int(match.group(1)) // _KB_PER_MB


def local_site_status() -> int:
    """请求本机应用的登录页，返回状态码；连不上时返回 0。"""
    parts = urlsplit(LOCAL_SITE_URL)
    connection = HTTPConnection(parts.hostname or LOOPBACK_ADDRESS, parts.port, timeout=PROBE_TIMEOUT_SECONDS)
    return _status_of(connection, {})


def origin_status(domain: str) -> int:
    """不带回源头直连本机的反向代理，返回状态码；连不上时返回 0。

    只看它拒不拒绝，不发送任何秘密，所以不校验证书：源站用的常是只有 CDN 认的证书。
    """
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    connection = _LoopbackConnection(domain, timeout=PROBE_TIMEOUT_SECONDS, context=context)
    return _status_of(connection, {"Host": domain})


class _LoopbackConnection(HTTPSConnection):
    """连到本机，SNI 用给定的域名。"""

    def connect(self) -> None:
        """建立连接并握手。"""
        plain = socket.create_connection((LOOPBACK_ADDRESS, LOCAL_HTTPS_PORT), self.timeout)
        try:
            self.sock = self._context.wrap_socket(plain, server_hostname=self.host)
        except BaseException:
            plain.close()
            raise


def _status_of(connection: HTTPConnection, headers: Mapping[str, str]) -> int:
    try:
        connection.request("GET", _LOGIN_PATH, headers={"User-Agent": PROGRAM_NAME, **headers})
        return connection.getresponse().status
    except (OSError, HTTPException, ValueError):
        return 0
    finally:
        connection.close()


@dataclass
class AdoptHost:
    """接管要访问的系统，测试时逐项替换。"""

    run: RunCommand = run_command
    """参数同 ``deployment.run_command``，失败返回空值。"""
    get_owner: Callable[[Path], tuple[int, int]] = get_owner
    set_owner: Callable[[Path, int, int], None] = set_owner
    available_memory_mb: Callable[[], int] = available_memory_mb
    local_site_status: Callable[[], int] = local_site_status
    origin_status: Callable[[str], int] = origin_status
    is_hub_reachable: Callable[[str], bool] = is_hub_reachable
    has_systemd: Callable[[], bool] = Path(SYSTEMD_MARK_PATH).is_dir
    nginx_dir: Path = Path(NGINX_DIR)
    python: str = sys.executable

    # ---------- 查询 ----------

    def docker_version(self) -> tuple[int, ...]:
        """Docker 服务端的版本；没在运行时抛 ``NodeError``。"""
        return _parse_version(self._query("version", "--format", "{{.Server.Version}}"))

    def compose_version(self) -> tuple[int, ...]:
        """Compose 的版本；没装时抛 ``NodeError``。"""
        return _parse_version(self._query("compose", "version", "--short"))

    def docker_data_dir(self) -> Path:
        """镜像所在的目录。"""
        return Path(self._query("info", "--format", "{{.DockerRootDir}}"))

    def containers(self, project: str) -> list[Container]:
        """项目里的全部容器，含已停止的与一次性的。

        Raises:
            NodeError: 查不到。
        """
        ids = self._container_ids(project)
        if not ids:
            return []
        return [_parse_container(line) for line in self._lines("inspect", "--format", _CONTAINER_FORMAT, *ids)]

    def running_containers_outside(self, projects: Sequence[str]) -> frozenset[str]:
        """不属于这些项目、正在运行的容器。"""
        result = set()
        for line in self._lines("ps", "--no-trunc", "--format", _ID_AND_PROJECT_FORMAT):
            container_id, _, project = line.partition(" ")
            if project not in projects:
                result.add(container_id)
        return frozenset(result)

    def network(self, name: str) -> Network | None:
        """一个网络；不存在时返回空值。"""
        if not self._lines("network", "ls", "--quiet", "--filter", f"name=^{re.escape(name)}$"):
            return None
        return _parse_network(self._query("network", "inspect", "--format", _NETWORK_FORMAT, name))

    def used_subnets(self) -> list[str]:
        """全部 Docker 网络与本机路由占用的网段。"""
        ids = self._lines("network", "ls", "--quiet")
        template = "{{range .IPAM.Config}}{{println .Subnet}}{{end}}"
        subnets = self._lines("network", "inspect", "--format", template, *ids) if ids else []
        routes = self.run(["ip", "-o", "route", "show"], _ENVIRONMENT, COMMAND_TIMEOUT_SECONDS)
        if routes is None:
            raise NodeError("读不到本机的路由表")
        return [*subnets, *(line.split()[0] for line in routes.decode().splitlines() if line.strip())]

    def has_image(self, reference: str) -> bool:
        """本机有没有这个镜像。"""
        return self._docker("image", "inspect", "--format", "{{.Id}}", reference) is not None

    # ---------- 改动 ----------

    def pull(self, reference: str) -> None:
        """按摘要拉取镜像。

        Raises:
            NodeError: 没有拉下来。
        """
        if self._docker("pull", "--quiet", reference, timeout=IMAGE_PULL_TIMEOUT_SECONDS) is None:
            raise NodeError(f"镜像没有下载成功：{reference}")

    def tag_image(self, source: str, target: str) -> None:
        """给镜像加一个标签。"""
        self._require("加镜像标签", "tag", source, target)

    def remove_image_tag(self, reference: str) -> None:
        """去掉一个标签；已经没有时什么都不做。"""
        if self.has_image(reference):
            self._require("删镜像标签", "image", "rm", reference)

    def remove_project(self, project: str) -> None:
        """停止并删除一个 compose 项目的容器，再删它的默认网络。可以重复执行。

        Raises:
            NodeError: 没有停掉或删干净；此时不能动数据库。
        """
        if ids := self._container_ids(project):
            timeout = STOP_TIMEOUT_SECONDS + COMMAND_TIMEOUT_SECONDS
            # 命令失败也再看一眼：容器可能正好自己退出并被删掉了
            self._docker("stop", "-t", str(STOP_TIMEOUT_SECONDS), *ids, timeout=timeout)
            self._docker("rm", *ids)
            if self._container_ids(project):
                raise NodeError(f"项目 {project} 的容器没有停掉")
        filters = ("--filter", f"label={PROJECT_LABEL}={project}", "--filter", f"name=^{re.escape(project)}_default$")
        if networks := self._lines("network", "ls", "--quiet", "--no-trunc", *filters):
            self._require(f"删项目 {project} 的网络", "network", "rm", *networks)

    def compose(
        self,
        directory: Path,
        *arguments: str,
        variables: Mapping[str, str] | None = None,
        timeout: int = RESTART_TIMEOUT_SECONDS,
    ) -> bytes | None:
        """在 ``directory`` 里运行 ``docker compose``，失败返回空值。

        它的错误输出可能带出 ``.env`` 的片段，所以不记录。
        """
        environment = {**_ENVIRONMENT, **(variables or {})}
        return self.run(["docker", "compose", *arguments], environment, timeout, directory)

    def run_python(self, script: Path, *arguments: str, directory: Path) -> bool:
        """用隔离模式运行一个只用标准库的脚本，返回是否成功。"""
        command = [self.python, "-I", "-B", str(script), *arguments]
        return self.run(command, _ENVIRONMENT, COMMAND_TIMEOUT_SECONDS, directory) is not None

    def enable_units(self, units: Sequence[str]) -> bool:
        """打开并启动定时与路径单元，返回是否成功。"""
        return self._systemctl("enable", "--now", *units)

    def disable_units(self, units: Sequence[str]) -> bool:
        """停用单元，没启用过的跳过，返回是否都停了。"""
        started = [unit for unit in units if self._is_unit_on(unit)]
        return not started or self._systemctl("disable", "--now", *started)

    # ---------- 内部 ----------

    def _is_unit_on(self, unit: str) -> bool:
        return self._systemctl("is-enabled", "--quiet", unit) or self._systemctl("is-active", "--quiet", unit)

    def _systemctl(self, *arguments: str) -> bool:
        return self.run([SYSTEMCTL_PATH, *arguments], _ENVIRONMENT, COMMAND_TIMEOUT_SECONDS) is not None

    def _container_ids(self, project: str) -> list[str]:
        return self._lines("ps", "--all", "--quiet", "--no-trunc", "--filter", f"label={PROJECT_LABEL}={project}")

    def _docker(self, *arguments: str, timeout: int = COMMAND_TIMEOUT_SECONDS) -> bytes | None:
        return self.run(["docker", *arguments], _ENVIRONMENT, timeout)

    def _query(self, *arguments: str) -> str:
        output = self._docker(*arguments)
        if output is None:
            raise NodeError(f"docker {arguments[0]} 没有回答，请确认 Docker 正在运行")
        return output.decode("utf-8", errors="replace").strip()

    def _lines(self, *arguments: str) -> list[str]:
        return [line.strip() for line in self._query(*arguments).splitlines() if line.strip()]

    def _require(self, what: str, *arguments: str) -> None:
        if self._docker(*arguments) is None:
            raise NodeError(f"没有成功：{what}")


def _parse_version(text: str) -> tuple[int, ...]:
    match = _VERSION_PATTERN.match(text)
    if match is None:
        raise NodeError("版本号读不懂")
    return tuple(int(part or 0) for part in match.groups())


def _parse_container(line: str) -> Container:
    fields: dict[str, Any] = json.loads(line)
    labels = fields["labels"] or {}
    bindings = [
        (port, binding.get("HostIp", ""), binding.get("HostPort", ""))
        for port, targets in (fields["bindings"] or {}).items()
        for binding in targets or ()
    ]
    return Container(
        id=fields["id"],
        image=fields["image"],
        service=labels.get(SERVICE_LABEL, ""),
        working_dir=labels.get(WORKING_DIR_LABEL, ""),
        is_running=bool(fields["is_running"]),
        started_at=fields["started_at"],
        bindings=tuple(sorted(bindings)),
    )


def _parse_network(text: str) -> Network:
    fields: dict[str, Any] = json.loads(text)
    return Network(
        project=(fields["labels"] or {}).get(PROJECT_LABEL, ""),
        pools=tuple((pool.get("Subnet", ""), pool.get("Gateway", "")) for pool in fields["ipam"] or ()),
        container_ids=frozenset(fields["containers"] or {}),
    )
