"""演练：用生产数据的副本在隔离的网络里走一遍升级，生产不停。

副本没有外网出口，不会发邮件、推送或调用模型；不启动 LLBot，否则同一个 QQ 两处在线会把生产踢下线。
"""

import json
import logging
import sqlite3
import time
from collections.abc import Callable, Mapping
from contextlib import closing
from dataclasses import dataclass, field
from ipaddress import ip_network
from pathlib import Path

from note_cue_node.adopt import node_env_values, require_passed
from note_cue_node.adopt_checks import AdoptChecks, AdoptInputs, open_readonly, owner_problem
from note_cue_node.adopt_files import CONFIG_DIR_NAME, DATA_DIR, DATABASE_FILE
from note_cue_node.adopt_host import AdoptHost
from note_cue_node.adopt_release import PreparedRelease, prepare_release
from note_cue_node.adopt_undo import create_files
from note_cue_node.config import NodeConfig, NodePaths
from note_cue_node.consts import (
    ADOPT_PROJECT_NAME,
    APP_GID,
    APP_UID,
    HEALTH_POLL_SECONDS,
    HEALTH_WAIT_SECONDS,
    MIGRATE_TIMEOUT_SECONDS,
    REHEARSAL_BASE_URL,
    REHEARSAL_PROJECT_NAME,
    REHEARSAL_SUBNET,
)
from note_cue_node.context import NodeContext
from note_cue_node.env_file import set_env_values
from note_cue_node.errors import AdoptRefusedError, NodeError, UsageError
from note_cue_node.files import dump_json, parse_object, require_int
from note_cue_node.setup import SiteChecks

COUNTED_TABLES = ("raw_message", "notice_item", "item_source", "feedback", "llm_usage", "notification_log")
"""迁移前后都要有、行数不能减少的表。"""
REHEARSAL_COMPOSE = Path("deploy/compose.rehearsal.yaml")
_IMAGE_VARIABLE = "REHEARSAL_IMAGE"
_PUBLIC_DIR = "node/public"
_REQUESTS_DIR = "node/requests"
_SLOT_MANIFEST_VARIABLE = "SLOT_MANIFEST_PATH"
_REPORT_FORMAT = 1
_BYTES_PER_MB = 1024 * 1024
_MAX_MEMORY_BYTES = 2**50
_MEMORY_KEYS = ("peak", "limit", "oom")
_PAGE_CODE = """\
import json, urllib.request
with urllib.request.urlopen("http://127.0.0.1:8000/healthz", timeout=5) as response:
    assert json.load(response)["status"] == "ok"
with urllib.request.urlopen("http://127.0.0.1:8000/login", timeout=5) as response:
    assert response.status == 200
"""
_MEMORY_CODE = """\
import json
from pathlib import Path
group = Path("/sys/fs/cgroup")
events = dict(line.split() for line in (group / "memory.events").read_text().splitlines())
peak, limit = (int((group / name).read_text()) for name in ("memory.peak", "memory.max"))
print(json.dumps({"peak": peak, "limit": limit, "oom": int(events["oom"])}))
"""

_logger = logging.getLogger(__name__)


@dataclass
class _Report:
    """只含行数、耗时与结论。"""

    version: str
    rows_before: Mapping[str, int] = field(default_factory=dict)
    rows_after: Mapping[str, int] = field(default_factory=dict)
    pull_seconds: Mapping[str, int] = field(default_factory=dict)
    migrate_seconds: int = 0
    start_seconds: int = 0
    memory_peak_mb: int = 0
    problems: list[str] = field(default_factory=list)


def clean_rehearsal(paths: NodePaths, host: AdoptHost) -> None:
    """删掉演练的容器、网络与数据副本；没有时什么都不做。"""
    host.remove_project(REHEARSAL_PROJECT_NAME)
    files = create_files(paths, host)
    files.remove(paths.rehearsal_dir)
    files.remove(paths.adopt_work_dir)


class Rehearsal:
    """执行一次演练。调用方必须持有操作锁。"""

    def __init__(
        self,
        context: NodeContext,
        host: AdoptHost,
        site_checks: SiteChecks,
        inputs: AdoptInputs,
        config: NodeConfig,
        say: Callable[[str], None],
    ) -> None:
        """``inputs`` 的各项都要给全。"""
        if inputs.target is None:
            raise UsageError("没有给出要安装的版本")
        self._target = inputs.target
        self._context = context
        self._host = host
        self._site_checks = site_checks
        self._inputs = inputs
        self._config = config
        self._say = say
        self._source = Path(inputs.source_dir)
        self._directory = context.paths.rehearsal_dir
        self._files = create_files(context.paths, host)
        self._report = _Report(self._target.version)

    def run(self, *, is_kept: bool) -> None:
        """演练一遍并写报告。

        Args:
            is_kept: 结束后保留容器与副本，供人工登录查看。

        Raises:
            AdoptRefusedError: 预检没过。
            NodeError: 演练没有通过。
        """
        clean_rehearsal(self._context.paths, self._host)
        require_passed(AdoptChecks(self._context, self._host, self._site_checks, self._inputs, self._config), self._say)
        self._require_free_subnet()
        production = self._production()
        is_finished = False
        try:
            self._rehearse()
            is_finished = True
        except (NodeError, OSError, ValueError, sqlite3.Error) as error:
            reason = str(error) if isinstance(error, NodeError) else f"出了意外（{type(error).__name__}）"
            self._report.problems.append(reason)
        finally:
            if is_kept and is_finished:
                self._files.remove(self._context.paths.adopt_work_dir)
            else:
                clean_rehearsal(self._context.paths, self._host)
        self._check_site("结束时")
        if self._production() != production:
            self._report.problems.append("演练期间生产的容器变了")
        self._write_report()
        if self._report.problems:
            raise NodeError(f"演练没有通过：{'；'.join(self._report.problems)}。生产没有改动，查清原因之前不要接管")
        self._say(f"演练通过，报告在 {self._context.paths.rehearsal_report}")

    def _require_free_subnet(self) -> None:
        wanted = ip_network(REHEARSAL_SUBNET)
        for text in self._host.used_subnets():
            try:
                network = ip_network(text, strict=False)
            except ValueError:
                # 路由表里还有 default 之类的行
                continue
            if network.prefixlen and network.version == wanted.version and network.overlaps(wanted):
                raise AdoptRefusedError(f"演练要用的网段 {REHEARSAL_SUBNET} 已被占用，什么都没有改动")

    def _production(self) -> set[tuple[str, str]]:
        return {(container.id, container.started_at) for container in self._host.containers(ADOPT_PROJECT_NAME)}

    def _check_site(self, moment: str) -> None:
        if problem := self._site_checks.site_problem(self._inputs.domain):
            self._report.problems.append(f"{moment}生产网站不正常：{problem}")

    # ---------- 步骤 ----------

    def _rehearse(self) -> None:
        report = self._report
        prepared = prepare_release(
            self._context,
            self._host,
            self._files,
            self._config,
            self._context.load_state(),
            self._target,
            self._say,
        )
        report.pull_seconds = prepared.pull_seconds
        self._check_site("下载镜像之后")
        self._say("正在复制数据……")
        self._copy_production()
        database = self._directory / DATABASE_FILE
        report.rows_before = _count_rows(database)
        self._say("正在升级数据副本……")
        started = time.monotonic()
        arguments = ("run", "--rm", "--no-deps", "-T", "migrate")
        if self._compose(prepared, *arguments, timeout=MIGRATE_TIMEOUT_SECONDS) is None:
            raise NodeError("数据副本升级失败")
        report.migrate_seconds = round(time.monotonic() - started)
        report.rows_after = _count_rows(database)
        fewer = [name for name in COUNTED_TABLES if report.rows_after[name] < report.rows_before[name]]
        if fewer:
            report.problems.append(f"升级之后行数减少：{'、'.join(fewer)}")
        self._check_site("升级副本之后")
        self._say("正在启动新版本……")
        started = time.monotonic()
        if self._compose(prepared, "up", "-d", "--no-build", "--pull", "never", "app") is None:
            raise NodeError("新版本的容器没能启动")
        self._wait_until_ready(prepared)
        report.start_seconds = round(time.monotonic() - started)
        if problem := owner_problem(database, self._inputs.owner_username):
            report.problems.append(problem)
        self._check_memory(prepared)

    def _copy_production(self) -> None:
        """在线备份接口能在生产继续写入时得到一致的副本。"""
        files, directory = self._files, self._directory
        for path in (directory, directory / DATA_DIR, directory / _PUBLIC_DIR, directory / _REQUESTS_DIR):
            files.make_private_dir(path)
        with (
            closing(open_readonly(self._source / DATABASE_FILE)) as source,
            closing(sqlite3.connect(directory / DATABASE_FILE)) as target,
        ):
            source.backup(target)
        files.copy(self._source / CONFIG_DIR_NAME, directory / CONFIG_DIR_NAME)
        files.copy(self._source / ".env", directory / ".env")
        values = node_env_values(self._inputs)
        del values[_SLOT_MANIFEST_VARIABLE]
        set_env_values(directory / ".env", {**values, "PUBLIC_BASE_URL": REHEARSAL_BASE_URL, "WEB_HTTPS_ONLY": "false"})
        for name in (DATA_DIR, CONFIG_DIR_NAME, _PUBLIC_DIR, _REQUESTS_DIR):
            files.set_tree_owner(directory / name, APP_UID, APP_GID)

    def _wait_until_ready(self, prepared: PreparedRelease) -> None:
        deadline = time.monotonic() + HEALTH_WAIT_SECONDS
        while self._run_in_app(prepared, _PAGE_CODE) is None:
            if time.monotonic() >= deadline:
                raise NodeError(f"新版本启动后 {HEALTH_WAIT_SECONDS} 秒内没有就绪")
            self._context.sleep(HEALTH_POLL_SECONDS)

    def _check_memory(self, prepared: PreparedRelease) -> None:
        output = self._run_in_app(prepared, _MEMORY_CODE)
        if output is None:
            raise NodeError("读不到新版本的内存用量")
        fields = parse_object(output, _MEMORY_KEYS)
        peak, limit, oom = (require_int(fields[key], _MAX_MEMORY_BYTES) for key in _MEMORY_KEYS)
        self._report.memory_peak_mb = peak // _BYTES_PER_MB
        if oom or peak >= limit:
            self._report.problems.append("新版本用满了内存上限")

    def _run_in_app(self, prepared: PreparedRelease, code: str) -> bytes | None:
        return self._compose(prepared, "exec", "-T", "app", "python", "-c", code)

    def _compose(self, prepared: PreparedRelease, *arguments: str, timeout: int = HEALTH_WAIT_SECONDS) -> bytes | None:
        """不叠加生产的任何文件，相对路径都以演练目录为准。"""
        return self._host.compose(
            self._directory,
            "--project-directory",
            str(self._directory),
            "-f",
            str(prepared.bundle_dir / REHEARSAL_COMPOSE),
            *arguments,
            variables={_IMAGE_VARIABLE: prepared.app_image},
            timeout=timeout,
        )

    def _write_report(self) -> None:
        report = self._report
        document = {
            "format": _REPORT_FORMAT,
            "is_passed": not report.problems,
            "finished_at": self._context.now(),
            **vars(report),
        }
        self._files.write(self._context.paths.rehearsal_report, dump_json(document))
        _logger.info("演练结论：%s", "通过" if not report.problems else "没有通过")
        self._say(f"行数：{json.dumps(dict(report.rows_after), ensure_ascii=False)}")
        self._say(
            f"耗时：升级 {report.migrate_seconds} 秒，启动 {report.start_seconds} 秒；"
            f"内存峰值 {report.memory_peak_mb} MB"
        )


def _count_rows(database: Path) -> dict[str, int]:
    with closing(open_readonly(database)) as connection:
        # 表名来自上面的常量，不是输入
        return {
            name: connection.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0]  # noqa: S608
            for name in COUNTED_TABLES
        }
