"""把旧部署接管成节点：停机、备份、移动、改设置、安装、检查，失败就自动撤回。

每一步动手之前先把阶段写进 ``adopt.json``。任何时刻断电，再次运行都从撤回开始，不接着往下做。
"""

import logging
import signal
import stat
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import NoReturn

from note_cue_node.adopt_backup import AdoptBackup
from note_cue_node.adopt_checks import AdoptChecks, AdoptInputs, owner_problem
from note_cue_node.adopt_files import DATABASE_FILE, file_digest, walk
from note_cue_node.adopt_host import AdoptHost
from note_cue_node.adopt_release import GEN_SLOTS_SCRIPT, PreparedRelease, prepare_release
from note_cue_node.adopt_state import AdoptRecord, AdoptStage, save_adoption
from note_cue_node.adopt_undo import AdoptUndo, create_files, utc_stamp
from note_cue_node.config import NodeConfig
from note_cue_node.consts import (
    ADOPT_APP_BINDING,
    ADOPT_APP_PORT,
    ADOPT_IMAGE_REPOSITORY,
    ADOPT_NODE_SERVICES,
    ADOPT_PROJECT_NAME,
    ADOPT_SLOT_COUNT,
    APP_GID,
    APP_IMAGE_REPOSITORY,
    APP_UID,
    HEALTH_POLL_SECONDS,
    HEALTH_WAIT_SECONDS,
    HTTP_OK_STATUS,
    NODE_UNITS,
    ORIGIN_REFUSED_STATUS,
    PROGRAM_NAME,
    REHEARSAL_PROJECT_NAME,
    SITE_POLL_SECONDS,
    SITE_WAIT_SECONDS,
    UpdateResult,
)
from note_cue_node.context import NodeContext
from note_cue_node.doctor import CheckResult
from note_cue_node.env_file import set_env_values
from note_cue_node.errors import (
    AdoptRefusedError,
    AdoptRestoredError,
    InterruptedOperationError,
    NodeError,
    UsageError,
)
from note_cue_node.runner import Runner
from note_cue_node.setup import (
    DOMAIN_VARIABLE,
    SETUP_CODE_VARIABLE,
    SiteChecks,
    describe_failure,
    hash_setup_code,
    new_setup_code,
)

SLOT_DATA_DIRS = ("data/llbot-slots", "data/proxy-slots")
_SLOT_MANIFEST = "data/llbot-slots/slots.json"
_STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM)
_ALL_SIGNALS = (signal.SIGHUP, *_STOP_SIGNALS)
_UNDO_COMMAND = f"sudo {PROGRAM_NAME} adopt --undo"

_logger = logging.getLogger(__name__)


def ignore_signals() -> None:
    """撤回期间不接受任何停止信号，停在一半比做完更糟。"""
    for number in _ALL_SIGNALS:
        signal.signal(number, signal.SIG_IGN)


@contextmanager
def guarded_signals() -> Iterator[None]:
    """连接断开不影响操作；Ctrl-C 与终止信号转成 ``InterruptedOperationError``，只转一次。"""

    def interrupt(number: int, _: object) -> NoReturn:
        for other in _STOP_SIGNALS:
            signal.signal(other, signal.SIG_IGN)
        raise InterruptedOperationError(f"收到停止信号（{signal.Signals(number).name}）")

    previous = {number: signal.getsignal(number) for number in _ALL_SIGNALS}
    try:
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        for number in _STOP_SIGNALS:
            signal.signal(number, interrupt)
        yield
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


def quiet_say(say: Callable[[str], None]) -> Callable[[str], None]:
    """终端断开后写不出去只记日志，不打断操作。"""

    def write(line: str) -> None:
        try:
            say(line)
        except (OSError, ValueError) as error:
            _logger.warning("终端已经断开（%s）", type(error).__name__)

    return write


def show_results(results: list[CheckResult], say: Callable[[str], None]) -> bool:
    """逐行显示检查结果，返回是否全部通过。"""
    for result in results:
        _logger.info("预检 %s：%s", result.name, "没过" if result.problem else "通过")
        say(f"{result.name}：{f'没过：{result.problem}' if result.problem else '通过'}")
    return not any(result.problem for result in results)


def require_passed(checks: AdoptChecks, say: Callable[[str], None]) -> None:
    """跑完全部预检并显示。

    Raises:
        AdoptRefusedError: 有没过的。
    """
    if not show_results(checks.run(), say):
        raise AdoptRefusedError("有检查没通过，见上。什么都没有改动，旧部署照常运行")


@dataclass(frozen=True)
class _Baseline:
    """同机其他服务接管之前的样子，只用来在结束时提醒。"""

    containers: frozenset[str]
    nginx: dict[str, str]


class Adoption:
    """执行一次接管。调用方必须持有操作锁，并已确认没有做到一半的现场。"""

    def __init__(
        self,
        context: NodeContext,
        host: AdoptHost,
        site_checks: SiteChecks,
        inputs: AdoptInputs,
        config: NodeConfig,
        lock_descriptor: int,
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
        self._lock_descriptor = lock_descriptor
        self._say = quiet_say(say)
        self._source = Path(inputs.source_dir)
        self._files = create_files(context.paths, host, self._source)
        self._checks = AdoptChecks(context, host, site_checks, inputs, config)

    def run(self) -> None:
        """走完全部步骤。

        Raises:
            AdoptRefusedError: 预检没过。
            AdoptRestoredError: 停机之后失败，旧部署已恢复。
            AdoptRestoreFailedError: 停机之后失败，旧部署没能恢复。
            NodeError: 停机之前失败，什么都没改。
        """
        try:
            self._run()
        finally:
            self._files.remove(self._context.paths.adopt_work_dir)

    def _run(self) -> None:
        paths = self._context.paths
        require_passed(self._checks, self._say)
        for directory in (paths.public_dir, paths.requests_dir):
            if not directory.is_dir():
                raise NodeError(f"缺少目录 {directory}，请重新运行安装命令")
        state = self._context.load_state()
        prepared = prepare_release(self._context, self._host, self._files, self._config, state, self._target, self._say)
        baseline = self._capture_baseline()
        # 下载可能花了很久，停机之前再确认一次旧部署还是原来的样子
        record = self._new_record(self._checks.old_tag())
        with guarded_signals():
            try:
                self._switch(record, prepared)
            except Exception as error:
                ignore_signals()
                # 只写类型：意外的异常信息里可能带着设置的内容
                reason = str(error) if isinstance(error, NodeError) else f"出了意外（{type(error).__name__}）"
                _logger.error("接管失败：%s", reason)
                self._say(f"接管失败：{reason}")
                AdoptUndo(self._context, self._host, record, self._say).run()
                raise AdoptRestoredError(f"接管没有成功（{reason}），旧部署已恢复运行。查清原因之前不要重试") from error
            ignore_signals()
            self._finish(baseline)

    def _new_record(self, old_tag: str) -> AdoptRecord:
        now = self._context.now()
        uid, gid = self._host.get_owner(self._source)
        return AdoptRecord(
            stage=AdoptStage.STOPPING,
            source_dir=str(self._source),
            source_uid=uid,
            source_gid=gid,
            old_tag=old_tag,
            backup_dir=str(self._context.paths.adopt_backup_root / utc_stamp(now)),
            domain=self._inputs.domain,
            version=self._target.version,
            sequence=self._target.sequence,
            started_at=now,
            finished_at=0,
        )

    # ---------- 停机之后 ----------

    def _switch(self, record: AdoptRecord, prepared: PreparedRelease) -> None:
        paths = self._context.paths
        steps: tuple[tuple[AdoptStage, str, Callable[[], None]], ...] = (
            (AdoptStage.STOPPING, "正在停止旧网站", lambda: self._stop_old_site(record.old_tag)),
            (AdoptStage.BACKING_UP, "正在备份", lambda: self._back_up(record)),
            (AdoptStage.MOVING, f"正在移动到 {paths.deploy_dir}", self._move),
            (AdoptStage.CONFIGURING, "正在改设置", lambda: self._configure(prepared.bundle_dir)),
            (AdoptStage.INSTALLING, f"正在安装 {self._target.version}，通常要几分钟", self._install),
            (AdoptStage.VERIFYING, "正在检查", self._verify),
        )
        for stage, description, step in steps:
            save_adoption(paths.adopt_file, replace(record, stage=stage))
            _logger.info("接管：%s", stage.value)
            self._say(f"{description}……")
            step()
        save_adoption(paths.adopt_file, replace(record, stage=AdoptStage.DONE, finished_at=self._context.now()))

    def _stop_old_site(self, old_tag: str) -> None:
        self._host.tag_image(f"{APP_IMAGE_REPOSITORY}:{old_tag}", f"{ADOPT_IMAGE_REPOSITORY}:{old_tag}")
        self._host.remove_project(ADOPT_PROJECT_NAME)

    def _back_up(self, record: AdoptRecord) -> None:
        self._files.make_private_dir(self._context.paths.adopt_backup_root)
        backup = AdoptBackup(Path(record.backup_dir), record.old_tag, self._files)
        backup.create(self._source, self._context.paths.adopt_work_dir)
        backup.verify()

    def _move(self) -> None:
        self._files.rename(self._source, self._context.paths.deploy_dir)
        self._files.seize(self._context.paths.deploy_dir)

    def _configure(self, bundle_dir: Path) -> None:
        deploy_dir = self._context.paths.deploy_dir
        set_env_values(self._context.paths.env_file, node_env_values(self._inputs))
        options = ("--node", "--count", str(ADOPT_SLOT_COUNT))
        if not self._host.run_python(bundle_dir / GEN_SLOTS_SCRIPT, *options, directory=deploy_dir):
            raise NodeError("没能生成 QQ 槽位的设置")
        for name in SLOT_DATA_DIRS:
            self._files.set_tree_owner(deploy_dir / name, APP_UID, APP_GID)

    def _install(self) -> None:
        record = self._create_runner().install(self._target)
        if record.result is not UpdateResult.SUCCEEDED:
            raise NodeError(describe_failure(record))

    def _create_runner(self) -> Runner:
        return Runner(self._context, self._config, self._context.load_state(), self._lock_descriptor)

    # ---------- 接管后的检查 ----------

    def _verify(self) -> None:
        deadline = time.monotonic() + HEALTH_WAIT_SECONDS
        while problem := self._new_site_problem():
            if time.monotonic() >= deadline:
                raise NodeError(problem)
            self._context.sleep(HEALTH_POLL_SECONDS)

    def _new_site_problem(self) -> str:
        containers = self._host.containers(ADOPT_PROJECT_NAME)
        running = sorted(container.service for container in containers if container.is_running)
        if running != sorted(ADOPT_NODE_SERVICES) or len(running) != len(containers):
            return f"容器不对，正在运行的是：{'、'.join(running) or '没有'}"
        published = {container.service: container.bindings for container in containers if container.bindings}
        if published != {"app": ((ADOPT_APP_PORT, *ADOPT_APP_BINDING),)}:
            return f"端口不对，应当只有 app 发布 {':'.join(ADOPT_APP_BINDING)}"
        if self._host.local_site_status() != HTTP_OK_STATUS:
            return "本机打不开登录页"
        if self._host.origin_status(self._inputs.domain) != ORIGIN_REFUSED_STATUS:
            return f"直连源站没有返回 {ORIGIN_REFUSED_STATUS}"
        return owner_problem(self._context.paths.deploy_dir / DATABASE_FILE, self._inputs.owner_username)

    def _capture_baseline(self) -> _Baseline:
        projects = (ADOPT_PROJECT_NAME, REHEARSAL_PROJECT_NAME)
        return _Baseline(self._host.running_containers_outside(projects), _nginx_digests(self._host.nginx_dir))

    def _finish(self, baseline: _Baseline) -> None:
        """网站已经接管完成，这里的问题都只提醒，不撤回。"""
        _logger.info("接管完成")
        enable_node_units(self._host, self._say)
        try:
            self._create_runner().report()
        except (NodeError, OSError) as error:
            _logger.warning("接管后没能上报：%s", error)
        self._warn_about_site()
        self._warn_about_neighbours(baseline)
        for line in (
            f"完成：已经接管，网址 https://{self._inputs.domain}",
            f"登录用户名是 {self._inputs.owner_username}，口令用原来的看板口令",
            "所有人要重新登录；登录后请开启二步验证",
            "到「QQ 接入」页重新填 Auth Token 并扫码。第一次请登录原来的 QQ 号，历史消息才会归到它名下",
            f"要回到接管之前：{_UNDO_COMMAND}；接管之后产生的数据在旧版本里看不到",
            f"确认一切正常之后，删除含有密钥的接管备份：sudo {PROGRAM_NAME} adopt --finish",
        ):
            self._say(line)

    def _warn_about_site(self) -> None:
        deadline = time.monotonic() + SITE_WAIT_SECONDS
        while problem := self._site_checks.site_problem(self._inputs.domain):
            if time.monotonic() >= deadline:
                self._say(f"注意：公网现在打不开（{problem}），可能是一时不通。要撤回就运行：{_UNDO_COMMAND}")
                return
            self._context.sleep(SITE_POLL_SECONDS)

    def _warn_about_neighbours(self, baseline: _Baseline) -> None:
        try:
            current = self._capture_baseline()
        except (NodeError, OSError) as error:
            self._say(f"注意：没能核对同机的其他服务（{type(error).__name__}）")
            return
        if missing := sorted(baseline.containers - current.containers):
            self._say(f"注意：这些别的容器停了或者重建过，可能有人同时在操作：{'、'.join(missing)}")
        names = baseline.nginx.keys() | current.nginx.keys()
        if changed := sorted(name for name in names if baseline.nginx.get(name) != current.nginx.get(name)):
            self._say(f"注意：nginx 的这些文件变了，可能有人同时在操作：{'、'.join(changed)}")


def node_env_values(inputs: AdoptInputs) -> dict[str, str]:
    """接管要改写的 ``.env`` 各项。开通码直接作废：owner 已有口令，用不到它。"""
    return {
        "NODE_MODE": "true",
        "WEB_HTTPS_ONLY": "true",
        "DEPLOY_EXTERNAL_PROXY": "true",
        "DEPLOY_PUBLIC": "false",
        "SLOT_MANIFEST_PATH": _SLOT_MANIFEST,
        DOMAIN_VARIABLE: inputs.domain,
        "PUBLIC_BASE_URL": f"https://{inputs.domain}",
        "OWNER_USERNAME": inputs.owner_username,
        "OWNER_EMAIL": inputs.owner_email,
        SETUP_CODE_VARIABLE: hash_setup_code(new_setup_code()),
    }


def enable_node_units(host: AdoptHost, say: Callable[[str], None]) -> None:
    """打开定时检查与 QQ 断网检查；失败只提醒，网站已经在正常运行。"""
    if not host.enable_units(NODE_UNITS):
        say(f"注意：定时检查没能打开，请运行：sudo systemctl enable --now {' '.join(NODE_UNITS)}")


def _nginx_digests(directory: Path) -> dict[str, str]:
    if not directory.is_dir():
        return {}
    return {str(path): file_digest(path) for path in walk(directory) if stat.S_ISREG(path.lstat().st_mode)}
