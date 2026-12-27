"""撤回接管：自动失败处理与 ``adopt --undo`` 用同一段代码。每一步先看现状再动手，可以重复执行。

顺序不能换：新容器全部删掉之后才动数据库，数据库恢复之后才启动旧版本。旧代码不能用新结构的库。
"""

import logging
import os
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from note_cue_node.adopt_backup import AdoptBackup
from note_cue_node.adopt_files import DATA_DIR, AdoptFiles
from note_cue_node.adopt_host import AdoptHost
from note_cue_node.adopt_state import SETTLED_STAGES, AdoptRecord, AdoptStage, save_adoption
from note_cue_node.config import NodePaths
from note_cue_node.consts import (
    ADOPT_IMAGE_REPOSITORY,
    ADOPT_PROJECT_NAME,
    APP_IMAGE_REPOSITORY,
    HEALTH_POLL_SECONDS,
    HTTP_OK_STATUS,
    MILLIS_PER_SECOND,
    NODE_UNITS,
    OLD_SITE_WAIT_SECONDS,
    PROGRAM_NAME,
)
from note_cue_node.context import NodeContext
from note_cue_node.errors import AdoptRestoreFailedError, NodeError, StateError
from note_cue_node.state import NodeState

STAMP_FORMAT = "%Y%m%dT%H%M%SZ"
_COMPOSE_FILES = ("-f", "compose.yaml", "-f", "deploy/compose.deploy.yaml")
_UP_OPTIONS = ("--profile", "llbot", "up", "-d", "--no-build", "--pull", "never")
_TAG_VARIABLE = "NOTE_CUE_TAG"

_logger = logging.getLogger(__name__)


def utc_stamp(millis: int) -> str:
    """文件名里用的 UTC 时间。"""
    return time.strftime(STAMP_FORMAT, time.gmtime(millis // MILLIS_PER_SECOND))


def writable_paths(paths: NodePaths) -> tuple[Path, ...]:
    """接管与撤回可以写的固定位置，默认路径下等于 ``ADOPT_WRITABLE_PATHS`` 的前几项，由测试核对。"""
    return (paths.deploy_dir, paths.config_dir, paths.state_dir, paths.log_dir)


def create_files(paths: NodePaths, host: AdoptHost, *extra: Path) -> AdoptFiles:
    """建好改动文件的入口；``extra`` 是旧目录等命令行给出的位置。"""
    return AdoptFiles((*writable_paths(paths), *extra), host.get_owner, host.set_owner)


class AdoptUndo:
    """把旧部署恢复到停机那一刻的样子并启动它。调用方必须持有操作锁。"""

    def __init__(self, context: NodeContext, host: AdoptHost, record: AdoptRecord, say: Callable[[str], None]) -> None:
        """``record`` 是 ``adopt.json`` 现在的内容；``say`` 不能抛异常。"""
        self._context = context
        self._host = host
        self._record = record
        self._say = say
        self._source = Path(record.source_dir)
        self._target = context.paths.deploy_dir
        self._stray = self._source.with_name(f"{self._source.name}.stray-{utc_stamp(context.now())}")
        self._files = create_files(context.paths, host, self._source, self._stray)
        self._backup = AdoptBackup(Path(record.backup_dir), record.old_tag, self._files)

    def run(self) -> None:
        """执行撤回。

        Raises:
            AdoptRestoreFailedError: 没能恢复；处理之后可以再运行。
        """
        is_running = self._record.stage is AdoptStage.DONE
        state = "没有停任何容器" if is_running else "网站可能打不开"
        self._run_step(f"还没有开始撤回，{state}", self._require_restorable)
        self._run_step("旧部署没能恢复，网站可能打不开", self._restore)
        _logger.info("旧部署已恢复")

    def _run_step(self, consequence: str, step: Callable[[], None]) -> None:
        """执行一段；任何失败都要告诉人现在怎样、下一步做什么。"""
        try:
            step()
        except Exception as error:
            # 意外的异常只写类型：信息里可能带着设置的内容
            is_expected = isinstance(error, (NodeError, OSError))
            reason = str(error) if is_expected else f"出了意外（{type(error).__name__}）"
            _logger.error("%s：%s", consequence, reason)
            raise AdoptRestoreFailedError(
                f"{consequence}：{reason}。处理之后再运行：sudo {PROGRAM_NAME} adopt --undo；"
                f"不要删除 {self._record.backup_dir}"
            ) from error

    def _restore(self) -> None:
        self._save_stage(AdoptStage.UNDOING)
        self._say("正在恢复旧部署……")
        if not self._host.disable_units(NODE_UNITS):
            raise NodeError("更新程序的定时器没能停用")
        self._host.remove_project(ADOPT_PROJECT_NAME)
        self._restore_directory()
        self._start_old_site()
        self._reset_state()
        # 断电时可能留下数据库的副本
        self._files.remove(self._context.paths.adopt_work_dir)
        self._save_stage(AdoptStage.UNDONE)

    # ---------- 停容器之前 ----------

    def _require_restorable(self) -> None:
        """会让撤回做不下去的情况都在这里查完，免得停掉了还在运行的网站才发现。

        撤回途中断过电也从这里开始，所以目录已经改回去时只看旧目录。
        """
        image = self._old_image
        if not any(map(self._host.has_image, (image, self._kept_image))):
            raise NodeError(f"没有找到旧版本的镜像 {image}，或者 Docker 没有运行")
        if os.path.lexists(self._target):
            if any(os.path.lexists(self._source / name) for name in (".env", DATA_DIR)):
                raise NodeError(f"{self._source} 与 {self._target} 里都有部署，不知道该用哪个")
            self._require_backup()
        elif not all(os.path.lexists(self._source / name) for name in (".env", DATA_DIR)):
            raise NodeError(f"{self._source} 与 {self._target} 都没有完整的部署")

    @property
    def _old_image(self) -> str:
        return f"{APP_IMAGE_REPOSITORY}:{self._record.old_tag}"

    @property
    def _kept_image(self) -> str:
        """接管时另加的标签，更新程序清理旧镜像时不会删它。"""
        return f"{ADOPT_IMAGE_REPOSITORY}:{self._record.old_tag}"

    def _require_backup(self) -> None:
        if not self._backup.is_complete:
            raise NodeError("目录已经移动，却没有完整的接管备份")
        self._backup.verify()

    def _save_stage(self, stage: AdoptStage) -> None:
        is_final = stage in SETTLED_STAGES
        record = replace(self._record, stage=stage, finished_at=self._context.now() if is_final else 0)
        try:
            save_adoption(self._context.paths.adopt_file, record)
        except OSError as error:
            if is_final or self._record.stage in SETTLED_STAGES:
                raise
            # 原来的阶段同样表示「要撤回」；硬盘写满时更要接着恢复
            _logger.error("接管进度没能写入：%s", error)

    # ---------- 目录 ----------

    def _restore_directory(self) -> None:
        if not os.path.lexists(self._target):
            return
        if os.path.lexists(self._source):
            self._files.rename(self._source, self._stray)
            self._say(f"{self._source} 里不是原来的部署，已改名为 {self._stray.name}")
        self._backup.restore(self._target)
        self._files.rename(self._target, self._source)

    # ---------- 启动 ----------

    def _start_old_site(self) -> None:
        if not self._host.has_image(self._old_image):
            self._host.tag_image(self._kept_image, self._old_image)
        variables = {_TAG_VARIABLE: self._record.old_tag}
        if self._host.compose(self._source, *_COMPOSE_FILES, *_UP_OPTIONS, variables=variables) is None:
            raise NodeError("旧版本的容器没能启动")
        self._say("旧版本已启动，正在等它就绪……")
        deadline = time.monotonic() + OLD_SITE_WAIT_SECONDS
        while self._host.local_site_status() != HTTP_OK_STATUS:
            if time.monotonic() >= deadline:
                raise NodeError(f"旧版本启动后 {OLD_SITE_WAIT_SECONDS} 秒内没有就绪")
            self._context.sleep(HEALTH_POLL_SECONDS)

    def _reset_state(self) -> None:
        """当成没有装过。最高序号退到接管版本之前，才能再次接管同一版；更旧的仍然拒绝。"""
        try:
            state = self._context.load_state()
        except StateError as error:
            _logger.error("状态文件读不出来，换成全新的：%s", error)
            state = NodeState()
        state.current = state.previous = state.pending = state.available = state.install_target = None
        state.approved_sequence = state.blocked_sequence = 0
        state.highest_sequence = max(0, self._record.sequence - 1)
        self._context.deployment.clear_outcome()
        self._context.save_and_publish(state)
