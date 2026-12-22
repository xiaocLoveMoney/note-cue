#!/usr/bin/env python3
"""宿主机看门狗：出口边车重启过之后，把共用它网络的 LLBot 容器也重启，让槽位恢复联网。

边车容器重启会重建网络命名空间，已在运行的 LLBot 留在旧的命名空间里、只剩 ``lo``，必须重启才能恢复
（``docs/design/multi-user/proxy-slot.md`` §6）。Docker 按重启策略拉起边车时不会连带重启 LLBot，note-cue 又不挂
Docker socket，所以由宿主机每分钟运行一次本脚本（systemd timer 或 cron，见 ``docs/deploy.md``「槽位」一节）::

    python3 deploy/slot_watchdog.py --project-dir ~/note-cue \\
        --compose-file compose.yaml --compose-file deploy/compose.slots.yaml

- 只处理槽位清单里登记的、带边车的槽位；服务名由清单给出，不做模糊匹配。
- stdout 每个动作一行，只有时间、动作和服务名；没有要处理的就不输出。
- 退出码：0 正常；1 有槽位没能重启；2 参数或清单有误，或 docker 命令失败。

只用标准库，宿主机 Python 3.10 及以上可以直接运行。
"""

import argparse
import enum
import json
import re
import shlex
import subprocess  # noqa: S404 -- 只以列表参数调用 docker，不经 shell
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from gen_slots import (
    DEFAULT_MANIFEST,
    DEFAULT_OUTPUT,
    MANIFEST_VERSION,
    MAX_SLOT_ID,
    MIN_SLOT_ID,
    egress_service_name,
    llbot_service_name,
    read_regular_file,
)

DEFAULT_COMPOSE_FILES = ("compose.yaml", DEFAULT_OUTPUT)
SERVICE_LABEL = "com.docker.compose.service"
HEALTHY = "healthy"

QUERY_TIMEOUT_SECONDS = 30
RESTART_TIMEOUT_SECONDS = 90
"""LLBot 的 stop_grace_period 是 30 秒，超时要比它长。"""

STARTED_AT_PATTERN = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d{1,9}))?Z$")
NANOSECOND_DIGITS = 9
LOG_TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

EXIT_OK = 0
EXIT_RESTART_FAILED = 1
EXIT_ERROR = 2

StartedAt = tuple[str, str]
"""（到秒的 UTC 时间，补足 9 位的纳秒），可以直接比较先后。"""
CommandRunner = Callable[[Sequence[str], Path, int], str]
"""执行一条命令并返回 stdout：参数列表、工作目录、超时秒数。"""


class WatchdogError(Exception):
    """清单不合法、docker 命令失败或输出看不懂；``str(e)`` 不含 docker 的原始输出。"""


class Action(enum.Enum):
    """对一个槽位要做的事。"""

    NONE = "none"
    WAIT = "wait"
    """该重启，但边车的防火墙还没就位：这时启动 LLBot 可能不经边车规则直接出网，等下一轮。"""
    RESTART = "restart"


@dataclass(frozen=True)
class SlotServices:
    """一个带边车的槽位在 compose 里的两个服务名。"""

    llbot: str
    egress: str


@dataclass(frozen=True)
class ContainerState:
    """``docker inspect`` 里判断需要的几项。"""

    started_at: StartedAt
    is_running: bool
    is_healthy: bool = False
    has_start_error: bool = False
    """最近一次启动失败（例如当时边车没在运行）；人工停掉的容器没有这个标记。"""


def decide(llbot: ContainerState | None, egress: ContainerState | None) -> Action:
    """按两个容器的状态判断要不要重启 LLBot；容器不存在时传 ``None``。

    - LLBot 在运行而边车不在：重启。边车仍没起来时这次启动会失败，等边车恢复后由下一条拉起。
    - 边车在运行，且比 LLBot 晚启动，或 LLBot 上次启动失败：重启，但要等边车健康（防火墙已就位）。
    - LLBot 是人工停掉的：不动。
    """
    if llbot is None:
        return Action.NONE
    if egress is None or not egress.is_running:
        return Action.RESTART if llbot.is_running else Action.NONE
    is_stale = llbot.is_running and egress.started_at > llbot.started_at
    has_failed_start = not llbot.is_running and llbot.has_start_error
    if not (is_stale or has_failed_start):
        return Action.NONE
    return Action.RESTART if egress.is_healthy else Action.WAIT


def parse_started_at(raw: str) -> StartedAt:
    """解析 ``State.StartedAt``。Docker 会省略小数末尾的 0，所以不能直接比较原始字符串。

    Raises:
        WatchdogError: 不是 UTC 的 RFC 3339 时间。
    """
    matched = STARTED_AT_PATTERN.match(raw)
    if matched is None:
        raise WatchdogError("docker inspect 返回的 StartedAt 格式不认识")
    return matched[1], (matched[2] or "").ljust(NANOSECOND_DIGITS, "0")


def load_slots(path: Path) -> list[SlotServices]:
    """读槽位清单，返回其中带边车的槽位。

    Raises:
        WatchdogError: 文件读不了，内容不是 ``gen_slots.py`` 生成的格式，或编号有重复。
    """
    try:
        # 清单在容器能写的目录里，而这里常以 root 运行：不跟随链接、不等待管道、限长
        content = read_regular_file(path)
        manifest = None if content is None else json.loads(content.decode("utf-8"))
    except (OSError, ValueError, RecursionError) as error:
        raise WatchdogError(f"读不了槽位清单 {path}：{type(error).__name__}") from error
    if content is None:
        raise WatchdogError(f"没有槽位清单 {path}")
    if not isinstance(manifest, dict) or manifest.get("version") != MANIFEST_VERSION:
        raise WatchdogError(f"槽位清单 {path} 的 version 必须是 {MANIFEST_VERSION}")
    entries = manifest.get("slots")
    if not isinstance(entries, list):
        raise WatchdogError(f"槽位清单 {path} 缺少 slots 列表")
    if len(entries) > MAX_SLOT_ID - MIN_SLOT_ID + 1:
        raise WatchdogError(f"槽位清单 {path} 的条目太多")
    services = [_parse_entry(entry, index) for index, entry in enumerate(entries)]
    # 重复的编号会让同一个容器在一轮里被反复重启，整份都不采用
    if len({entry["id"] for entry in entries}) != len(entries):
        raise WatchdogError(f"槽位清单 {path} 里有重复的编号")
    return [slot for slot in services if slot is not None]


def _parse_entry(entry: Any, index: int) -> SlotServices | None:
    """校验清单里的一条；不带边车的返回 ``None``。服务名必须与编号对应，不接受别的容器名。"""
    slot_id = entry.get("id") if isinstance(entry, dict) else None
    if type(slot_id) is not int or not MIN_SLOT_ID <= slot_id <= MAX_SLOT_ID:
        raise WatchdogError(f"槽位清单第 {index + 1} 条的 id 不合法")
    if entry.get("service") != llbot_service_name(slot_id):
        raise WatchdogError(f"槽位清单第 {index + 1} 条的 service 必须是 {llbot_service_name(slot_id)}")
    if entry.get("egress_dir") is None:
        return None
    return SlotServices(llbot=llbot_service_name(slot_id), egress=egress_service_name(slot_id))


def run_command(command: Sequence[str], cwd: Path, timeout: int) -> str:
    """执行 docker 命令。失败信息里不带 stderr：compose 解析 ``.env`` 出错时会把出错的那一行打出来。

    Raises:
        WatchdogError: 找不到 docker、超时或退出码非 0。
    """
    try:
        completed = subprocess.run(  # noqa: S603 -- 列表参数，服务名已按清单校验
            command, cwd=cwd, timeout=timeout, check=True, capture_output=True, text=True
        )
    except subprocess.CalledProcessError as error:
        raise WatchdogError(f"命令退出码 {error.returncode}，请手工执行查看原因：{shlex.join(command)}") from error
    except (OSError, subprocess.TimeoutExpired) as error:
        raise WatchdogError(f"命令没有执行完（{type(error).__name__}）：{shlex.join(command)}") from error
    return completed.stdout


class SlotWatchdog:
    """在一个 compose 项目里检查并恢复槽位。"""

    def __init__(self, project_dir: Path, compose_files: Sequence[str], runner: CommandRunner = run_command) -> None:
        """
        Args:
            project_dir: compose 项目目录（``compose.yaml`` 所在目录）。
            compose_files: 依次叠加的 compose 文件，相对路径以 ``project_dir`` 为准。
            runner: 命令执行函数，测试时替换。
        """
        self._project_dir = project_dir
        self._compose_files = tuple(compose_files)
        self._runner = runner

    def compose_command(self, *arguments: str) -> list[str]:
        """组出 ``docker compose`` 命令的参数列表。"""
        command = ["docker", "compose"]
        for compose_file in self._compose_files:
            command += ["-f", compose_file]
        return [*command, *arguments]

    def inspect_states(self, slots: Sequence[SlotServices]) -> dict[str, ContainerState]:
        """查各服务当前容器的状态；没有容器的服务不在结果里。

        Raises:
            WatchdogError: docker 命令失败、输出看不懂，或同一个服务有多个容器（多半正在重建）。
        """
        services = [name for slot in slots for name in (slot.llbot, slot.egress)]
        # 不带服务名的 compose ps 会列出整个项目
        if not services:
            return {}
        container_ids = self._run(self.compose_command("ps", "--all", "--quiet", *services)).split()
        if not container_ids:
            return {}
        states: dict[str, ContainerState] = {}
        try:
            for container in json.loads(self._run(["docker", "inspect", *container_ids])):
                service = container["Config"]["Labels"][SERVICE_LABEL]
                if service in states:
                    raise WatchdogError(f"服务 {service} 有多个容器，可能正在重建，这一轮不处理")
                states[service] = _parse_state(container["State"])
        except (ValueError, KeyError, TypeError) as error:
            raise WatchdogError("docker inspect 的输出格式不认识") from error
        return states

    def check(self, slots: Sequence[SlotServices], *, is_dry_run: bool = False) -> int:
        """检查一轮，返回没能重启的槽位数。单个槽位重启失败不影响其他槽位。

        Raises:
            WatchdogError: 查询容器状态失败。
        """
        states = self.inspect_states(slots)
        failures = 0
        for slot in slots:
            action = decide(states.get(slot.llbot), states.get(slot.egress))
            if action is Action.NONE:
                continue
            if action is Action.WAIT:
                _log("waiting-for-egress", slot.llbot)
                continue
            command = self.compose_command("restart", slot.llbot)
            if is_dry_run:
                _log("dry-run", shlex.join(command))
                continue
            try:
                self._run(command, RESTART_TIMEOUT_SECONDS)
            except WatchdogError as error:
                failures += 1
                _log("restart-failed", slot.llbot)
                print(f"slot_watchdog: {error}", file=sys.stderr)
                continue
            _log("restarted", slot.llbot)
        return failures

    def _run(self, command: Sequence[str], timeout: int = QUERY_TIMEOUT_SECONDS) -> str:
        return self._runner(command, self._project_dir, timeout)


def _parse_state(state: dict[str, Any]) -> ContainerState:
    health = state.get("Health") or {}
    return ContainerState(
        started_at=parse_started_at(state["StartedAt"]),
        is_running=state["Running"] is True,
        is_healthy=health.get("Status") == HEALTHY,
        has_start_error=bool(state.get("Error")),
    )


def _log(action: str, subject: str) -> None:
    print(f"{time.strftime(LOG_TIME_FORMAT, time.gmtime())} {action} {subject}", flush=True)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """解析命令行参数。"""
    parser = argparse.ArgumentParser(description="出口边车重启后，重启共用其网络的 LLBot 容器")
    parser.add_argument("--project-dir", type=Path, default=Path(), help="compose.yaml 所在目录（默认当前目录）")
    parser.add_argument("--manifest", type=Path, default=Path(DEFAULT_MANIFEST), help="槽位清单（默认 %(default)s）")
    parser.add_argument(
        "--compose-file",
        action="append",
        dest="compose_files",
        metavar="FILE",
        help=f"compose 文件，可多次给出（默认 {' '.join(DEFAULT_COMPOSE_FILES)}）",
    )
    parser.add_argument("--dry-run", action="store_true", help="只打印要执行的重启命令，不执行")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None, runner: CommandRunner = run_command) -> int:
    """命令行入口，返回退出码。``--manifest`` 与 ``--compose-file`` 的相对路径都以 ``--project-dir`` 为准。"""
    args = parse_args(argv)
    project_dir = args.project_dir.expanduser()
    watchdog = SlotWatchdog(project_dir, args.compose_files or DEFAULT_COMPOSE_FILES, runner)
    try:
        failures = watchdog.check(load_slots(project_dir / args.manifest), is_dry_run=args.dry_run)
    except WatchdogError as error:
        print(f"slot_watchdog: {error}", file=sys.stderr)
        return EXIT_ERROR
    return EXIT_RESTART_FAILED if failures else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
