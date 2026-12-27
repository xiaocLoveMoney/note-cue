"""调用部署目录里的脚本：部署、回滚、恢复，以及对正在运行的事务前台的查询与重启。

接口见 ``docs/node.md``。命令一律用绝对路径与列表参数，环境变量从头构造，不继承调用者的。
"""

import logging
import os
import select
import signal
import subprocess
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from note_cue_node.config import NodePaths
from note_cue_node.consts import (
    BASH_PATH,
    COMMAND_TIMEOUT_SECONDS,
    DEPLOY_DIR_VARIABLE,
    DEPLOY_LOG_KEEP,
    DEPLOY_POLL_SECONDS,
    DEPLOY_STOP_GRACE_SECONDS,
    DEPLOY_TIMEOUT_SECONDS,
    HEALTH_POLL_SECONDS,
    HEALTH_WAIT_SECONDS,
    MAX_COMMAND_OUTPUT_BYTES,
    MAX_REPORTED_SLOTS,
    MAX_RESULT_BYTES,
    PRIVATE_FILE_MODE,
    RESTART_TIMEOUT_SECONDS,
    SAFE_PATH,
    RunningStep,
    UpdateErrorCode,
    UpdateResult,
)
from note_cue_node.files import parse_object, read_limited, require_bool, require_enum, require_int
from note_cue_node.state import NO_ERROR

DEPLOY_SCRIPT = Path("deploy/deploy.sh")
COMPOSE_SCRIPT = Path("deploy/compose.sh")
"""相对部署目录：部署脚本切换版本时会一并更新它，总是与正在运行的版本一致。"""
DEPLOY_JOURNAL = Path(".deploy-journal")
"""部署的现场，相对部署目录；部署没有做完时一直留着，期间 QQ 断网检查也暂停。"""
APP_SERVICE = "app"
_DEPLOY_LOG_PREFIX = "deploy-"
_DEPLOY_LOG_TIME_FORMAT = "%Y%m%dT%H%M%SZ"
_NODE_STATUS_COMMAND = ("python", "-m", "note_cue.tools.node_status")
_WITH_HEALTH_OPTION = "--with-health"
_STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM)
_SLOT_COUNT_KEYS = ("slots_total", "slots_used")
_HEALTH_KEY = "is_healthy"
_HEALTH_CODE = """\
import json, urllib.request
with urllib.request.urlopen("http://127.0.0.1:8000/healthz", timeout=5) as response:
    assert json.load(response)["status"] == "ok"
"""

_logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DeployOutcome:
    """部署脚本报告的结果。"""

    result: UpdateResult
    error_code: str
    """``UpdateErrorCode`` 的取值，没有时为空串。"""


@dataclass(frozen=True)
class SlotCounts:
    """本机 QQ 槽位的总数与已用数；查不到时都是空值。"""

    total: int | None = None
    used: int | None = None


@dataclass(frozen=True)
class AppStatus:
    """上报用的前台状态。"""

    is_healthy: bool
    slots: SlotCounts


def base_environment(paths: NodePaths) -> dict[str, str]:
    """外部命令的环境变量。"""
    return {
        "PATH": SAFE_PATH,
        "HOME": "/root",
        "LANG": "C.UTF-8",
        DEPLOY_DIR_VARIABLE: str(paths.deploy_dir),
    }


class Deployment:
    """本机部署的操作入口。"""

    def __init__(self, paths: NodePaths, sleep: Callable[[float], None] = time.sleep) -> None:
        """
        Args:
            paths: 本机文件的位置。
            sleep: 等待用的函数。
        """
        self._paths = paths
        self._sleep = sleep

    def clear_outcome(self) -> None:
        """删掉上一次的步骤与结果。要在落盘「即将运行部署脚本」之前调用，恢复时才不会读到旧结果。"""
        self._paths.step_file.unlink(missing_ok=True)
        self._paths.result_file.unlink(missing_ok=True)

    def run_script(
        self,
        script_commit: str,
        arguments: Sequence[str],
        *,
        manifest_commit: str,
        image_prefix: str,
        lock_descriptor: int,
        on_step: Callable[[RunningStep], None],
    ) -> DeployOutcome | None:
        """运行某个版本自带的 ``deploy.sh --node``，直到它结束。

        Args:
            script_commit: 用哪个版本的脚本。
            arguments: ``--node`` 之后的参数。
            manifest_commit: 脚本要用的清单属于哪个版本。
            image_prefix: 镜像仓库前缀。
            lock_descriptor: 操作锁，由脚本继承，更新程序先退出时锁不会松开。
            on_step: 步骤变化时调用。

        Returns:
            脚本报告的结果；脚本没跑起来、没写结果，或结果与退出码矛盾时返回空值。

        抛出异常时脚本一定已经退出：接管会马上撤回，两边不能同时改动。
        只有 ``KeyboardInterrupt`` 例外，平时更新按 Ctrl-C 后脚本在后台做完。
        """
        script = self._paths.release_dir(script_commit) / DEPLOY_SCRIPT
        environment = {
            **base_environment(self._paths),
            "NOTE_CUE_MANIFEST": str(self._paths.manifest_file(manifest_commit)),
            "NOTE_CUE_IMAGE_PREFIX": image_prefix,
            "NOTE_CUE_STEP_FILE": str(self._paths.step_file),
            "NOTE_CUE_RESULT_FILE": str(self._paths.result_file),
        }
        process: subprocess.Popen[bytes] | None = None
        try:
            with open(self._new_log(), "ab") as log, _delayed_signals():
                process = subprocess.Popen(  # noqa: S603 -- 参数列表，不经 shell
                    [BASH_PATH, str(script), "--node", *arguments],
                    cwd=self._paths.deploy_dir,
                    env=environment,
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    pass_fds=(lock_descriptor,),
                    start_new_session=True,
                )
            exit_code = self._wait(process, on_step)
        except Exception as error:
            if process is None:
                if not isinstance(error, OSError):
                    raise
                _logger.error("部署脚本没能运行：%s", error)
                return None
            with _delayed_signals():
                _stop(process)
            raise
        outcome = self.read_outcome()
        if outcome is not None and (outcome.result is UpdateResult.SUCCEEDED) != (exit_code == 0):
            _logger.error("部署脚本的退出码 %s 与它报告的结果不符", exit_code)
            return None
        return outcome

    def read_outcome(self) -> DeployOutcome | None:
        """读取部署脚本写的结果；没有或不合法时返回空值。"""
        try:
            fields = parse_object(read_limited(self._paths.result_file, MAX_RESULT_BYTES), ("result", "error_code"))
            error_code = fields["error_code"]
            if error_code != NO_ERROR:
                error_code = require_enum(error_code, UpdateErrorCode).value
            return DeployOutcome(require_enum(fields["result"], UpdateResult), error_code)
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as error:
            _logger.error("部署结果文件不可用：%s", error)
            return None

    def is_healthy(self) -> bool:
        """事务前台是否在正常工作。"""
        return self._compose("exec", "-T", APP_SERVICE, "python", "-c", _HEALTH_CODE) is not None

    def wait_until_healthy(self) -> bool:
        """等事务前台恢复正常，到时间仍不正常就返回假。"""
        deadline = time.monotonic() + HEALTH_WAIT_SECONDS
        while not self.is_healthy():
            if time.monotonic() >= deadline:
                return False
            self._sleep(HEALTH_POLL_SECONDS)
        return True

    def slot_counts(self) -> SlotCounts:
        """查询槽位数；事务前台没在运行或回答不合法时，两项都是空值。"""
        output = self._compose("exec", "-T", APP_SERVICE, *_NODE_STATUS_COMMAND)
        try:
            return SlotCounts() if output is None else _parse_slot_counts(parse_object(output, _SLOT_COUNT_KEYS))
        except ValueError as error:
            _logger.warning("槽位数的格式不对：%s", error)
            return SlotCounts()

    def app_status(self) -> AppStatus:
        """网站是否正常与槽位数，通常只在容器里运行一条命令。

        更新过程中前台可能还是旧版本，它不认识 ``--with-health``，只回答槽位数；读不到库时它什么也不回答。
        这两种情况都另外检查一次网站，不能当成网站不正常。
        """
        output = self._compose("exec", "-T", APP_SERVICE, *_NODE_STATUS_COMMAND, _WITH_HEALTH_OPTION)
        if output is None:
            return AppStatus(self.is_healthy(), SlotCounts())
        try:
            fields = parse_object(output, (*_SLOT_COUNT_KEYS, _HEALTH_KEY))
            return AppStatus(require_bool(fields[_HEALTH_KEY]), _parse_slot_counts(fields))
        except ValueError:
            _logger.info("前台没有回答网站是否正常，另外检查")
        try:
            slots = _parse_slot_counts(parse_object(output, _SLOT_COUNT_KEYS))
        except ValueError as error:
            _logger.warning("槽位数的格式不对：%s", error)
            slots = SlotCounts()
        return AppStatus(self.is_healthy(), slots)

    def restart_app(self) -> bool:
        """重启事务前台，返回命令是否成功。"""
        return self._compose("restart", APP_SERVICE, timeout=RESTART_TIMEOUT_SECONDS) is not None

    def recreate_app(self) -> bool:
        """按最新的 ``.env`` 重建事务前台的容器，返回命令是否成功。"""
        output = self._compose("up", "-d", "--no-build", "--no-deps", APP_SERVICE, timeout=RESTART_TIMEOUT_SECONDS)
        return output is not None

    def _compose(self, *arguments: str, timeout: int = COMMAND_TIMEOUT_SECONDS) -> bytes | None:
        """运行 ``compose.sh``，成功时返回标准输出，失败时返回空值。"""
        script = self._paths.deploy_dir / COMPOSE_SCRIPT
        if not script.is_file():
            return None
        return run_command([BASH_PATH, str(script), *arguments], base_environment(self._paths), timeout)

    def _wait(self, process: "subprocess.Popen[bytes]", on_step: Callable[[RunningStep], None]) -> int:
        deadline = time.monotonic() + DEPLOY_TIMEOUT_SECONDS
        current = RunningStep.NONE
        while True:
            step = self._read_step()
            if step is not None and step is not current:
                current = step
                on_step(step)
            try:
                return process.wait(timeout=DEPLOY_POLL_SECONDS)
            except subprocess.TimeoutExpired:
                if time.monotonic() >= deadline:
                    _logger.error("部署超过 %s 秒", DEPLOY_TIMEOUT_SECONDS)
                    return _stop(process)

    def _read_step(self) -> RunningStep | None:
        try:
            text = read_limited(self._paths.step_file, MAX_RESULT_BYTES).decode("ascii").strip()
            return RunningStep(text)
        except (OSError, ValueError):
            # 只用于显示：还没写、写错都等下一次
            return None

    def _new_log(self) -> Path:
        logs = sorted(self._paths.log_dir.glob(f"{_DEPLOY_LOG_PREFIX}*.log"))
        for old in logs[: max(0, len(logs) - DEPLOY_LOG_KEEP + 1)]:
            old.unlink(missing_ok=True)
        stamp = time.strftime(_DEPLOY_LOG_TIME_FORMAT, time.gmtime())
        path = self._paths.log_dir / f"{_DEPLOY_LOG_PREFIX}{stamp}.log"
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, PRIVATE_FILE_MODE))
        return path


def _parse_slot_counts(fields: Mapping[str, Any]) -> SlotCounts:
    total, used = (require_int(fields[key], MAX_REPORTED_SLOTS) for key in _SLOT_COUNT_KEYS)
    return SlotCounts(total=total, used=used)


def run_command(
    command: Sequence[str], environment: Mapping[str, str], timeout: int, directory: Path | None = None
) -> bytes | None:
    """运行一条命令，成功时返回标准输出。

    有的命令在前台容器里执行，输出不可信：超过 ``MAX_COMMAND_OUTPUT_BYTES`` 就结束它，不会读进内存。

    Args:
        command: 参数列表。
        environment: 全部环境变量。
        timeout: 最多运行多少秒。
        directory: 在哪个目录里运行；空值表示沿用当前目录。

    Returns:
        标准输出；失败、超时、输出太长时记日志并返回空值。
    """
    try:
        process = subprocess.Popen(  # noqa: S603 -- 参数列表，不经 shell
            list(command),
            env=dict(environment),
            cwd=directory,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as error:
        _logger.warning("命令没能运行：%s", type(error).__name__)
        return None
    with process:
        try:
            output = _read_output(process, time.monotonic() + timeout)
        except (OSError, ValueError, subprocess.TimeoutExpired) as error:
            _logger.warning("命令没有完成：%s", type(error).__name__)
            _kill_group(process)
            return None
        except BaseException:
            _kill_group(process)
            raise
    if process.returncode != 0:
        _logger.info("命令以 %s 退出", process.returncode)
        return None
    return output


def _read_output(process: "subprocess.Popen[bytes]", deadline: float) -> bytes:
    """读到命令关闭标准输出并退出；超时抛 ``TimeoutExpired``，输出太长抛 ``ValueError``。"""
    if process.stdout is None:
        raise ValueError("没有接上标准输出")
    descriptor = process.stdout.fileno()
    output = bytearray()
    while select.select([descriptor], [], [], max(0.0, deadline - time.monotonic()))[0]:
        chunk = os.read(descriptor, MAX_COMMAND_OUTPUT_BYTES + 1 - len(output))
        if not chunk:
            process.wait(timeout=max(0.0, deadline - time.monotonic()))
            return bytes(output)
        output += chunk
        if len(output) > MAX_COMMAND_OUTPUT_BYTES:
            raise ValueError("输出太长")
    raise subprocess.TimeoutExpired(process.args, 0)


@contextmanager
def _delayed_signals() -> Iterator[None]:
    """里面收到的停止信号推迟到结束时再处理；原来就不理会或用默认处理的，照旧。

    不用信号屏蔽字：子进程会继承它，部署脚本就停不下来了。
    """
    previous = {number: handler for number in _STOP_SIGNALS if callable(handler := signal.getsignal(number))}
    received: list[int] = []
    for number in previous:
        signal.signal(number, lambda caught, _: received.append(caught))
    try:
        yield
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)
        if received:
            signal.raise_signal(received[0])


def _kill_group(process: "subprocess.Popen[bytes]", number: signal.Signals = signal.SIGKILL) -> None:
    """通知命令和它的子进程，默认强制结束；它在自己的会话里，进程组号就是进程号。"""
    try:
        os.killpg(process.pid, number)
    except (ProcessLookupError, PermissionError):
        # 已经退出；macOS 对只剩僵尸进程的组报 PermissionError
        _logger.info("命令已经自己退出")


def _stop(process: "subprocess.Popen[bytes]") -> int:
    """先请部署脚本停下并恢复旧版本，过了宽限时间再强制结束。"""
    _logger.warning("正在停止部署脚本")
    # 整组一起通知，卡住的子命令也会停
    _kill_group(process, signal.SIGTERM)
    try:
        return process.wait(timeout=DEPLOY_STOP_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        _kill_group(process)
        return process.wait()
