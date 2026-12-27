"""本机自检：逐项检查并说明怎么处理，只读，不改任何东西。"""

import json
from collections.abc import Callable
from dataclasses import dataclass

from note_cue_node.adopt_host import AdoptHost
from note_cue_node.config import NodeConfig, load_config
from note_cue_node.consts import (
    ADOPT_PROJECT_NAME,
    BYTES_PER_GB,
    COMMAND_TIMEOUT_SECONDS,
    LOOPBACK_ADDRESS,
    MAX_STATUS_BYTES,
    MILLIS_PER_MINUTE,
    MIN_FREE_DISK_GB,
    NODE_SLOT_LIMIT,
    PRIVATE_FILE_MODE,
    PROGRAM_NAME,
    STATUS_STALE_MINUTES,
    SYSTEMCTL_PATH,
    TIMER_UNIT,
    WATCHDOG_TIMER_UNIT,
)
from note_cue_node.context import NodeContext
from note_cue_node.deployment import APP_SERVICE, DEPLOY_JOURNAL, run_command
from note_cue_node.env_file import read_env_value
from note_cue_node.errors import NodeError
from note_cue_node.exchange import STATUS_FILE_NAME
from note_cue_node.files import read_limited
from note_cue_node.setup import DOMAIN_VARIABLE, ENABLED_VALUE, EXTERNAL_PROXY_VARIABLE, SiteChecks
from note_cue_node.site import is_hub_reachable
from note_cue_node.state import NodeState
from note_cue_release.errors import ReleaseError
from note_cue_release.fetch import fetch_file

_PERMISSION_BITS = 0o777
_STALE_MILLIS = STATUS_STALE_MINUTES * MILLIS_PER_MINUTE


@dataclass(frozen=True)
class CheckResult:
    """一项检查；``problem`` 为空表示正常。"""

    name: str
    problem: str = ""


def is_timer_active(unit: str) -> bool:
    """systemd 定时器是否开着。"""
    command = [SYSTEMCTL_PATH, "is-active", "--quiet", unit]
    return run_command(command, {"LANG": "C.UTF-8"}, COMMAND_TIMEOUT_SECONDS) is not None


class Doctor:
    """逐项自检。"""

    def __init__(
        self,
        context: NodeContext,
        checks: SiteChecks | None = None,
        timer_active: Callable[[str], bool] = is_timer_active,
        hub_reachable: Callable[[str], bool] = is_hub_reachable,
        host: AdoptHost | None = None,
    ) -> None:
        """后四个参数是要访问系统或网络的检查，测试时替换。"""
        self._context = context
        self._checks = checks if checks is not None else SiteChecks()
        self._timer_active = timer_active
        self._hub_reachable = hub_reachable
        self._host = host if host is not None else AdoptHost()

    def run(self) -> list[CheckResult]:
        """依次执行全部检查。"""
        results = [CheckResult("更新程序", self._updater_problem())]
        try:
            config = load_config(self._context.paths)
            state = self._context.load_state()
        except NodeError as error:
            return [*results, CheckResult("本机配置", str(error))]
        if config is None:
            return [*results, CheckResult("登记", "这台服务器还没有登记，请回网页生成安装命令并运行")]
        results += [
            CheckResult("本机配置", self._config_problem()),
            CheckResult("管理后台", self._hub_problem(config)),
            CheckResult("发布页", self._release_problem(config)),
            CheckResult("硬盘", self._disk_problem()),
        ]
        if state.current is None:
            return [*results, CheckResult("网站", f"还没有装好，请运行 sudo {PROGRAM_NAME} setup")]
        return [
            *results,
            CheckResult("上次的操作", self._pending_problem(state)),
            CheckResult("网站程序", self._app_problem()),
            *self._domain_results(),
            CheckResult("QQ 槽位", self._slot_problem()),
            CheckResult("QQ 断网检查", self._watchdog_problem()),
        ]

    def _updater_problem(self) -> str:
        if not self._timer_active(TIMER_UNIT):
            return f"定时检查没有开着，请运行 sudo systemctl enable --now {TIMER_UNIT}"
        status_file = self._context.paths.public_dir / STATUS_FILE_NAME
        try:
            checked_at = json.loads(read_limited(status_file, MAX_STATUS_BYTES))["checked_at"]
            is_stale = self._context.now() - checked_at > _STALE_MILLIS
        except (OSError, ValueError, KeyError, TypeError):
            is_stale = True
        if is_stale:
            return f"超过 1 小时没有检查过，请运行 sudo {PROGRAM_NAME} check 看看提示"
        return ""

    def _config_problem(self) -> str:
        path = self._context.paths.config_file
        if path.stat().st_mode & _PERMISSION_BITS != PRIVATE_FILE_MODE:
            return f"配置文件能被别的用户读到，请运行 sudo chmod 600 {path}"
        return ""

    def _hub_problem(self, config: NodeConfig) -> str:
        if self._hub_reachable(config.hub_url):
            return ""
        return "连不上管理后台，请检查服务器的网络；网站照常可用，只是暂时收不到新版本"

    def _release_problem(self, config: NodeConfig) -> str:
        try:
            self._context.fetch_latest_manifest(config)
        except (ReleaseError, NodeError) as error:
            return f"查不到新版本（{error}），请稍后再试，一直这样就联系管理员"
        return ""

    def _disk_problem(self) -> str:
        try:
            free_gigabytes = self._context.free_bytes(self._context.paths.deploy_dir) // BYTES_PER_GB
        except OSError as error:
            return f"查不到剩余空间（{error}），请重新运行安装命令"
        if free_gigabytes < MIN_FREE_DISK_GB:
            return f"只剩 {free_gigabytes} GB，请清理出至少 {MIN_FREE_DISK_GB} GB，否则不能更新"
        return ""

    def _pending_problem(self, state: NodeState) -> str:
        if state.pending is not None:
            return f"有一次操作没有做完，请运行 sudo {PROGRAM_NAME} run 让它恢复，仍不行就联系管理员"
        if self._has_journal():
            return "有一次部署没有做完，更新程序不知道怎样恢复，请联系管理员"
        return ""

    def _has_journal(self) -> bool:
        return (self._context.paths.deploy_dir / DEPLOY_JOURNAL).exists()

    def _watchdog_problem(self) -> str:
        if not self._timer_active(WATCHDOG_TIMER_UNIT):
            return f"没有开着，请运行 sudo systemctl enable --now {WATCHDOG_TIMER_UNIT}"
        if self._has_journal():
            return "已暂停：上次的操作没有做完，期间 QQ 断网不会自动恢复，请先处理上面「上次的操作」"
        return ""

    def _app_problem(self) -> str:
        if self._context.deployment.is_healthy():
            return ""
        return f"没有正常运行，请运行 sudo {PROGRAM_NAME} restart，仍不行就联系管理员"

    def _domain_results(self) -> list[CheckResult]:
        try:
            domain = read_env_value(self._context.paths.env_file, DOMAIN_VARIABLE)
            is_external = read_env_value(self._context.paths.env_file, EXTERNAL_PROXY_VARIABLE) == ENABLED_VALUE
        except NodeError as error:
            return [CheckResult("域名", str(error))]
        addresses = self._checks.resolve_domain(domain) if domain else ()
        if not addresses:
            return [CheckResult("域名", "查不到解析记录，请到买域名的地方检查")]
        if is_external:
            return self._external_results(domain)
        public_ip = self._checks.detect_public_ip()
        is_elsewhere = bool(public_ip) and addresses != (public_ip,)
        domain_problem = (
            f"现在指向 {'、'.join(addresses)}，不是这台服务器（{public_ip}），请改解析记录" if is_elsewhere else ""
        )
        site_problem = self._checks.site_problem(domain)
        if site_problem:
            site_problem = f"{site_problem}，请确认安全组放行了 80 和 443 端口；国内服务器还要确认已经备案"
        return [CheckResult("域名", domain_problem), CheckResult("网址与证书", site_problem)]

    def _external_results(self, domain: str) -> list[CheckResult]:
        """前面是本机已有的反向代理与 CDN：解析到哪里由它们决定，不能要求指向本机。"""
        site_problem = self._checks.site_problem(domain)
        if site_problem:
            site_problem = f"{site_problem}，请检查本机的反向代理与 CDN"
        return [
            CheckResult("域名"),
            CheckResult("网址与证书", site_problem),
            CheckResult("应用端口", self._port_problem()),
        ]

    def _port_problem(self) -> str:
        """绕过反向代理就能伪造来源地址，所以端口只能本机访问。"""
        try:
            containers = self._host.containers(ADOPT_PROJECT_NAME)
        except (NodeError, ValueError) as error:
            return f"查不到（{type(error).__name__}），请确认 Docker 正在运行"
        addresses = [address for item in containers if item.service == APP_SERVICE for _, address, _ in item.bindings]
        if not addresses:
            return f"网站没有发布端口，请运行 sudo {PROGRAM_NAME} restart，仍不行就联系管理员"
        if any(address != LOOPBACK_ADDRESS for address in addresses):
            return f"能从外面直接访问，应当只绑定 {LOOPBACK_ADDRESS}，请联系管理员"
        return ""

    def _slot_problem(self) -> str:
        total = self._context.deployment.slot_counts().total
        if total is None:
            return "查不到槽位数，请先处理上面「网站程序」的问题"
        if total > NODE_SLOT_LIMIT:
            return f"有 {total} 个，超过了上限，请联系管理员改回 {NODE_SLOT_LIMIT} 个以内"
        return ""


def self_test() -> None:
    """替换更新程序之前，由旧程序运行新文件来确认它能工作；不读写任何本机文件，不访问网络。

    能运行到这里，说明解释器版本合适、所有模块都能导入。

    Raises:
        RuntimeError: 基本功能不正常。
    """
    if not callable(fetch_file) or NodeState().current_sequence != 0:
        raise RuntimeError("自检没有通过")
