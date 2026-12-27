"""命令行入口 ``note-cue-node``。

退出码：0 成功，64 用法错误，75 正忙，1 其他失败；接管另有 3、4、5，见 ``consts``。
"""

import argparse
import logging
import os
import sys
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from logging.handlers import RotatingFileHandler
from typing import NoReturn, TextIO

from note_cue_node.adopt_command import AdoptCommand, add_adopt_parser, adopt_mode, require_settled, show_adoption
from note_cue_node.adopt_host import AdoptHost
from note_cue_node.adopt_state import AdoptStage, load_adoption
from note_cue_node.config import NodeConfig, NodePaths, load_config
from note_cue_node.consts import (
    EXIT_BUSY,
    EXIT_FAILED,
    EXIT_OK,
    EXIT_USAGE,
    LOCK_WAIT_SECONDS,
    LOG_BACKUPS,
    MAX_LOG_BYTES,
    PROGRAM_NAME,
    SELF_TEST_OPTION,
    HubStatus,
    UpdateResult,
)
from note_cue_node.context import NodeContext
from note_cue_node.deployment import Deployment
from note_cue_node.doctor import Doctor, self_test
from note_cue_node.errors import BusyError, ConfigError, NodeError, NoTerminalError, UsageError
from note_cue_node.exchange import take_request
from note_cue_node.files import operation_lock
from note_cue_node.runner import Runner
from note_cue_node.setup import SetupWizard, SiteChecks, describe_failure, enroll, reset_setup_code
from note_cue_node.state import NodeState, ReleaseTarget, UpdateRecord, require_installed
from note_cue_release.consts import MAX_SEQUENCE
from note_cue_release.errors import ReleaseError
from note_cue_release.patterns import VERSION_PATTERN

_LOG_FILE_NAME = "node.log"
_LOG_FORMAT = "%(asctime)s %(levelname)s %(message)s"
_TERMINAL_PATH = "/dev/tty"
_ROOT_UID = 0
_MAX_CODE_LINE_LENGTH = 256

_LOGGED_PACKAGES = ("note_cue_node", "note_cue_release")

_logger = logging.getLogger(__name__)
# 日志文件打开之前的消息不另外打到终端，出错信息由入口统一显示
for _package in _LOGGED_PACKAGES:
    logging.getLogger(_package).addHandler(logging.NullHandler())


def _ask_terminal(question: str) -> str:
    """在终端上提问；标准输入不是终端时（例如安装脚本经管道运行）改用控制终端。"""
    try:
        if sys.stdin.isatty():
            return input(question)
        with open(_TERMINAL_PATH, "r+b", buffering=0) as terminal:
            terminal.write(question.encode())
            answer = terminal.readline()
    except (EOFError, OSError, UnicodeDecodeError) as error:
        raise NoTerminalError("没有读到回答，请在终端里再运行一次同样的命令") from error
    if not answer:
        raise NoTerminalError("没有读到回答，请在终端里再运行一次同样的命令")
    return answer.decode("utf-8", errors="replace").rstrip("\n")


def _say_line(line: str) -> None:
    """显示一行并马上写出去：接管道时 Python 会攒着，停机期间就看不到进度。

    读的一方已经退出时只记日志，正在做的事照常做完。
    """
    try:
        print(line, flush=True)
    except OSError as error:
        _logger.warning("终端已经断开（%s）", type(error).__name__)


@dataclass
class Application:
    """命令行用到的全部依赖，测试时逐项替换。"""

    context: NodeContext
    ask: Callable[[str], str] = _ask_terminal
    say: Callable[[str], None] = _say_line
    stdin: TextIO = field(default_factory=lambda: sys.stdin)
    checks: SiteChecks = field(default_factory=SiteChecks)
    adopt_host: AdoptHost = field(default_factory=AdoptHost)
    create_doctor: Callable[[NodeContext, SiteChecks], Doctor] = Doctor
    effective_uid: Callable[[], int] = os.geteuid
    lock_wait_seconds: float = LOCK_WAIT_SECONDS

    # ---------- 各个子命令 ----------

    def run(self, _: argparse.Namespace) -> None:
        """处理请求、上报、按需更新。"""
        try:
            with self._locked() as descriptor:
                config, state = self._load()
                Runner(self.context, config, state, descriptor).run()
        except BusyError:
            # 请求留给下一次处理；已经等过一会儿，不会让路径单元触发得太快
            raise
        except (NodeError, OSError):
            # 没走到读请求那一步就失败时也要删掉它，否则路径单元会反复触发
            take_request(self.context.paths.requests_dir)
            raise

    def check(self, _: argparse.Namespace) -> None:
        """立即检查并显示结果，不安装。"""
        with self._runner() as (runner, state):
            runner.recover()
            runner.report()
            runner.check_latest(is_forced=True)
            self._show_state(state)

    def update(self, arguments: argparse.Namespace) -> None:
        """安装推荐的版本，或发布页上最新的版本。"""
        with self._locked() as descriptor:
            config, state = self._load()
            runner = Runner(self.context, config, state, descriptor)
            runner.recover()
            require_installed(state)
            target = self._latest_target(config) if arguments.latest else self._recommended_target(runner, state)
            if target is None or target.sequence <= state.highest_sequence:
                self.say(_describe_no_update(state))
                return
            self.say(f"正在更新到 {target.version}，期间网站会短暂打不开……")
            self._require_success(runner.install(target))
            self.say(f"完成：已更新到 {target.version}")

    def rollback(self, _: argparse.Namespace) -> None:
        """回到上一个版本。"""
        with self._runner() as (runner, state):
            runner.recover()
            if state.current is None or state.previous is None:
                raise NodeError(self._describe_no_rollback())
            self.say(f"将从 {state.current.version} 回到 {state.previous.version}。")
            self.say("更新之后产生的数据会丢失，且之后不能再装回这个版本，只能等更新的版本。")
            answer = self.ask(f"确定的话，请输入要回到的版本号 {state.previous.version}：")
            if answer.strip() != state.previous.version:
                raise NodeError("版本号不一致，没有改动任何东西")
            self._require_success(runner.rollback())
            self.say(f"完成：已回到 {state.current.version}")

    def restart(self, _: argparse.Namespace) -> None:
        """重启前台。"""
        with self._locked():
            state = self.context.load_state()
            require_installed(state)
            deployment = self.context.deployment
            if not deployment.restart_app() or not deployment.wait_until_healthy():
                raise NodeError(f"没能正常启动，请运行 sudo {PROGRAM_NAME} doctor 看看哪里不对")
            self.say("完成：网站已重启")

    def setup(self, arguments: argparse.Namespace) -> None:
        """继续没走完的安装。"""
        has_version, has_sequence = arguments.version is not None, arguments.sequence is not None
        if has_version != has_sequence:
            raise UsageError("--version 与 --sequence 要一起给")
        target = ReleaseTarget(arguments.version, arguments.sequence) if has_version else None
        with self._runner() as (runner, state):
            SetupWizard(self.context, state, runner, self.ask, self.say, self.checks).run(target)

    def enroll(self, arguments: argparse.Namespace) -> None:
        """登记这台服务器，安装码从标准输入读。"""
        with self._locked() as descriptor:
            state = self.context.load_state()
            if self.stdin.isatty():
                self.say("请粘贴安装码，然后按回车：")
            code = self.stdin.readline(_MAX_CODE_LINE_LENGTH)
            config = enroll(self.context, arguments.hub_url, code, arguments.release_base_url, arguments.image_prefix)
            self.say("完成：已登记")
            Runner(self.context, config, state, descriptor).report()
            if state.hub_status is not HubStatus.OK:
                self.say("登记成功，但第一次上报没有送到，稍后会自动再试")

    def setup_code(self, _: argparse.Namespace) -> None:
        """换一个新的开通码。"""
        with self._locked():
            code = reset_setup_code(self.context, self.context.load_state())
        self.say(f"新的开通码：{code}")
        self.say("只显示这一次，旧的已经作废。已经创建过账号的话，开通码不再有用")

    def doctor(self, _: argparse.Namespace) -> None:
        """本机自检。"""
        results = self.create_doctor(self.context, self.checks).run()
        for result in results:
            self.say(f"{result.name}：{f'有问题：{result.problem}' if result.problem else '正常'}")
        if any(result.problem for result in results):
            raise NodeError("有项目需要处理，见上")

    def adopt(self, arguments: argparse.Namespace) -> None:
        """接管旧部署，用法见 ``AdoptCommand``。"""
        mode = adopt_mode(arguments)
        if mode == "status":
            show_adoption(self.context.paths, self.say)
            return
        with self._locked(is_adopting=True) as descriptor:
            AdoptCommand(self.context, self.adopt_host, self.checks, self.ask, self.say, descriptor).run(
                mode, arguments
            )

    # ---------- 共用 ----------

    @contextmanager
    def _locked(self, *, is_adopting: bool = False) -> Iterator[int]:
        """拿到操作锁；接管做到一半时，除了接管命令自己都不能动。"""
        self.context.prepare_directories()
        _configure_logging(self.context.paths)
        with operation_lock(self.context.paths.lock_file, self.lock_wait_seconds, self.context.sleep) as descriptor:
            if not is_adopting:
                require_settled(self.context.paths)
            yield descriptor

    @contextmanager
    def _runner(self) -> Iterator[tuple[Runner, NodeState]]:
        with self._locked() as descriptor:
            config, state = self._load()
            yield Runner(self.context, config, state, descriptor), state

    def _load(self) -> tuple[NodeConfig, NodeState]:
        config = load_config(self.context.paths)
        if config is None:
            raise ConfigError("这台服务器还没有登记，请回网页生成安装命令并运行")
        return config, self.context.load_state()

    def _describe_no_rollback(self) -> str:
        record = load_adoption(self.context.paths.adopt_file)
        if record is None or record.stage is not AdoptStage.DONE:
            return "没有可以回到的版本"
        return f"没有可以回到的节点版本。要回到接管之前的旧部署，运行：sudo {PROGRAM_NAME} adopt --undo"

    def _latest_target(self, config: NodeConfig) -> ReleaseTarget:
        try:
            manifest = self.context.fetch_latest_manifest(config)
        except ReleaseError as error:
            raise NodeError(f"没能取得发布页的最新版本：{error}") from error
        return ReleaseTarget(manifest.version, manifest.sequence)

    def _recommended_target(self, runner: Runner, state: NodeState) -> ReleaseTarget | None:
        runner.report()
        if state.hub_status is not HubStatus.OK:
            raise NodeError(
                f"现在联系不上管理后台。要直接装发布页的最新版本，运行：sudo {PROGRAM_NAME} update --latest"
            )
        if state.available is None:
            return None
        return ReleaseTarget(state.available.version, state.available.sequence)

    def _require_success(self, record: UpdateRecord) -> None:
        if record.result is not UpdateResult.SUCCEEDED:
            raise NodeError(describe_failure(record))

    def _show_state(self, state: NodeState) -> None:
        self.say(f"当前版本：{state.current_version or '还没有装好'}")
        if state.hub_status is HubStatus.REJECTED:
            self.say("管理后台不再认识这台服务器，请回网页重新生成安装码并重新登记")
        elif state.hub_status is not HubStatus.OK:
            self.say("现在联系不上管理后台")
        if state.available is None:
            self.say("没有推荐的新版本")
        else:
            security = "，包含安全更新" if state.available.is_security else ""
            self.say(f"可以更新到：{state.available.version}{security}")
            self.say(f"安装：sudo {PROGRAM_NAME} update")
        if state.latest is not None:
            self.say(f"发布页最新版本：{state.latest.version}")


class _ArgumentParser(argparse.ArgumentParser):
    """参数不对时抛异常，由入口统一换成退出码 64。"""

    def error(self, message: str) -> NoReturn:
        """报告用法错误。"""
        raise UsageError(message)


def _version(value: str) -> str:
    if VERSION_PATTERN.fullmatch(value) is None:
        raise argparse.ArgumentTypeError("版本号格式不对，例如 v1.2.3")
    return value


def _sequence(value: str) -> int:
    if not value.isascii() or not value.isdigit() or not 1 <= int(value[: len(str(MAX_SEQUENCE)) + 1]) <= MAX_SEQUENCE:
        raise argparse.ArgumentTypeError("序号格式不对")
    return int(value)


def build_parser() -> argparse.ArgumentParser:
    """命令行的结构。"""
    parser = _ArgumentParser(prog=PROGRAM_NAME, description="更新与维护本机的 note-cue，都要用 sudo 运行")
    parser.add_argument(SELF_TEST_OPTION, action="store_true", help="检查这个程序本身能否运行")
    commands = parser.add_subparsers(dest="command", metavar="<命令>")
    commands.add_parser("run", help="由定时器调用：上报状态，按需更新")
    commands.add_parser("check", help="立即检查有没有新版本")
    update = commands.add_parser("update", help="安装推荐的版本")
    update.add_argument("--latest", action="store_true", help="改为安装发布页上最新的版本")
    commands.add_parser("rollback", help="回到上一个版本，更新之后产生的数据会丢失")
    commands.add_parser("restart", help="重启网站")
    setup = commands.add_parser("setup", help="继续没走完的安装")
    setup.add_argument("--version", type=_version, help="要安装的版本，由安装脚本传入")
    setup.add_argument("--sequence", type=_sequence, help="要安装的版本的序号，由安装脚本传入")
    enroll_parser = commands.add_parser("enroll", help="登记这台服务器，安装码从标准输入读")
    enroll_parser.add_argument("hub_url", metavar="<管理后台网址>")
    enroll_parser.add_argument("--release-base-url", help="发布页地址，由安装脚本传入")
    enroll_parser.add_argument("--image-prefix", help="镜像前缀，由安装脚本传入")
    add_adopt_parser(commands, _version, _sequence)
    commands.add_parser("setup-code", help="换一个新的开通码")
    commands.add_parser("doctor", help="检查哪里不正常")
    return parser


def run_command_line(argv: Sequence[str], create_application: Callable[[], Application]) -> int:
    """解析参数并执行，返回退出码。

    Args:
        argv: 不含程序名的参数。
        create_application: 参数正确时才调用，建好依赖。
    """
    parser = build_parser()
    try:
        arguments = parser.parse_args(list(argv))
        if arguments.self_test:
            self_test()
            print("ok")
            return EXIT_OK
        if arguments.command is None:
            raise UsageError(f"缺少命令，运行 {PROGRAM_NAME} --help 查看用法")
        application = create_application()
        if application.effective_uid() != _ROOT_UID:
            raise NodeError(f"请用 sudo 运行：sudo {PROGRAM_NAME} {arguments.command}")
        handler: Callable[[argparse.Namespace], None] = getattr(application, arguments.command.replace("-", "_"))
        handler(arguments)
    except UsageError as error:
        print(f"用法不对：{error}", file=sys.stderr)
        return EXIT_USAGE
    except BusyError as error:
        print(error, file=sys.stderr)
        return EXIT_BUSY
    except (NodeError, OSError) as error:
        _logger.error("%s", error)
        _print_error(f"失败：{error}")
        return error.exit_code if isinstance(error, NodeError) else EXIT_FAILED
    except KeyboardInterrupt:
        print(f"\n已中断。更新若已开始，会在后台做完；稍后运行 sudo {PROGRAM_NAME} check 查看结果", file=sys.stderr)
        return EXIT_FAILED
    return EXIT_OK


def _print_error(message: str) -> None:
    """接管途中连接可能已经断开；错误信息写不出去不能改变退出码。"""
    try:
        print(message, file=sys.stderr)
    except OSError as error:
        _logger.warning("终端已经断开（%s）", type(error).__name__)


def _flush_output() -> None:
    """退出前先写完输出。终端已经断开时改写到空设备，否则解释器退出时会把退出码改掉。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except (OSError, ValueError):
            os.dup2(os.open(os.devnull, os.O_WRONLY), stream.fileno())


def main(argv: Sequence[str] | None = None) -> int:
    """程序入口。

    Args:
        argv: 不含程序名的参数；空值表示取自 ``sys.argv``。

    Returns:
        退出码。
    """

    def create_application() -> Application:
        paths = NodePaths.from_environment()
        return Application(NodeContext(paths, Deployment(paths)))

    exit_code = run_command_line(sys.argv[1:] if argv is None else argv, create_application)
    _flush_output()
    return exit_code


def _describe_no_update(state: NodeState) -> str:
    """说明为什么没有可以安装的版本。"""
    if state.current_sequence < state.highest_sequence:
        return "没有可以安装的新版本：退回之前的那个版本不能再装回去，要等更新的版本"
    return "已经是最新的版本"


def _configure_logging(paths: NodePaths) -> None:
    """日志写到只有 root 能读的目录。内容不含令牌、安装码与开通码。"""
    package_loggers = [logging.getLogger(name) for name in _LOGGED_PACKAGES]
    handler = RotatingFileHandler(
        paths.log_dir / _LOG_FILE_NAME, maxBytes=MAX_LOG_BYTES, backupCount=LOG_BACKUPS, encoding="utf-8"
    )
    handler.setFormatter(logging.Formatter(_LOG_FORMAT))
    for logger in package_loggers:
        for old in list(logger.handlers):
            logger.removeHandler(old)
            old.close()
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False


if __name__ == "__main__":
    sys.exit(main())
