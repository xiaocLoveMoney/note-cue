"""更新、回滚与中断恢复。

每一步之前先把步骤写进 ``state.json`` 并刷盘。任何时刻断电或被杀，下次运行都能从文件判断走到了哪里：

- 准备阶段：还没碰正在运行的版本，清掉半成品，记为中断。
- 部署阶段：部署脚本写了结果就采用；没写就请它恢复，由它确认新版本或退回旧版本。
- 替换自己：新版本已上线，重做一遍替换。
"""

import errno
import hashlib
import logging
import os
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import NoReturn

from note_cue_node.config import NodeConfig
from note_cue_node.consts import (
    BYTES_PER_GB,
    MAX_ALLOWED_SIGNERS_BYTES,
    MAX_PROGRAM_BYTES,
    MIN_FREE_DISK_GB,
    PRIVATE_FILE_MODE,
    PROGRAM_MODE,
    PROGRAM_NAME,
    PUBLIC_DIR_MODE,
    PUBLIC_FILE_MODE,
    SELF_TEST_OPTION,
    SELF_TEST_TIMEOUT_SECONDS,
    Operation,
    PendingStep,
    RunningStep,
    UpdateErrorCode,
    UpdateResult,
)
from note_cue_node.context import NodeContext, release_url
from note_cue_node.deployment import DEPLOY_SCRIPT, DeployOutcome, base_environment
from note_cue_node.errors import NodeError, RecoveryError, StateError, UpdateRefusedError
from note_cue_node.files import read_limited, sync_directory, write_atomic
from note_cue_node.state import (
    NO_ERROR,
    InstalledRelease,
    NodeState,
    PendingOperation,
    ReleaseTarget,
    UpdateRecord,
)
from note_cue_release.bundle import extract_bundle
from note_cue_release.consts import (
    ARCHITECTURES,
    BUNDLE_FILE_NAME,
    IMAGE_NAMES,
    MANIFEST_FILE_NAME,
    MAX_MANIFEST_BYTES,
    MAX_SIGNATURE_BYTES,
    SIGNATURE_FILE_NAME,
)
from note_cue_release.errors import BundleError, FetchError, ManifestError, ReleaseError, SignatureError
from note_cue_release.manifest import ReleaseManifest, image_reference
from note_cue_release.signature import verify_signature

ALLOWED_SIGNERS_MEMBER = "allowed_signers"
_DISK_FULL_ERRORS = frozenset({errno.ENOSPC, errno.EDQUOT})

_RECOVERY_FAILED_MESSAGE = "上次的操作没能恢复，网站可能打不开，稍后会自动再试；一直这样请联系管理员"

_logger = logging.getLogger(__name__)


def release_error_code(error: ReleaseError) -> UpdateErrorCode:
    """把发布物的异常对应到错误码；验签工具不可用没有得出结论，算内部错误，同样拒绝安装。"""
    if isinstance(error, FetchError):
        return UpdateErrorCode.DOWNLOAD_FAILED
    if isinstance(error, SignatureError):
        return UpdateErrorCode.SIGNATURE_INVALID
    if isinstance(error, ManifestError):
        return UpdateErrorCode.MANIFEST_INVALID
    if isinstance(error, BundleError):
        return UpdateErrorCode.BUNDLE_INVALID
    return UpdateErrorCode.INTERNAL


def fetch_target_manifest(
    context: NodeContext, config: NodeConfig, target: ReleaseTarget
) -> tuple[ReleaseManifest, bytes, bytes]:
    """取目标版本的清单，并核对版本号与序号就是要装的那个。

    Raises:
        UpdateRefusedError: 下载、验签、解析失败，或清单不是目标版本的。
        StateError: 验签公钥不可用。
    """
    try:
        manifest, raw, signature = context.fetch_manifest(release_url(config, target.version))
    except ReleaseError as error:
        raise UpdateRefusedError(release_error_code(error), str(error)) from error
    if (manifest.version, manifest.sequence) != (target.version, target.sequence):
        raise UpdateRefusedError(UpdateErrorCode.MANIFEST_INVALID, "清单里的版本与要安装的不一致")
    return manifest, raw, signature


def require_installable(
    context: NodeContext, config: NodeConfig, state: NodeState, manifest: ReleaseManifest
) -> dict[str, str]:
    """核对这一版能装在本机：不降级、不跳过必经的中间版本、有本机架构的镜像。

    Returns:
        镜像名到完整引用的映射。

    Raises:
        UpdateRefusedError: 不能装。
    """
    if manifest.sequence <= state.highest_sequence:
        raise UpdateRefusedError(UpdateErrorCode.DOWNGRADE_REFUSED, "这个版本不比装过的新，拒绝安装")
    if state.current is not None and manifest.min_sequence > state.current.sequence:
        raise UpdateRefusedError(UpdateErrorCode.VERSION_TOO_OLD, "当前版本太旧，要先更新到中间版本")
    if context.arch not in ARCHITECTURES:
        raise UpdateRefusedError(UpdateErrorCode.ARCH_UNSUPPORTED, "不支持这台服务器的 CPU 架构")
    try:
        return {name: image_reference(manifest, name, context.arch, config.image_prefix) for name in IMAGE_NAMES}
    except ValueError as error:
        raise UpdateRefusedError(UpdateErrorCode.INTERNAL, str(error)) from error


def fetch_bundle(context: NodeContext, config: NodeConfig, manifest: ReleaseManifest) -> bytes:
    """下载发布包，并按已验签的清单核对大小与校验值。

    Raises:
        ReleaseError: 下载失败。
        UpdateRefusedError: 与清单不符。
    """
    expected = manifest.files[BUNDLE_FILE_NAME]
    content = context.fetch(f"{release_url(config, manifest.version)}/{BUNDLE_FILE_NAME}", max_bytes=expected.size)
    if len(content) != expected.size or hashlib.sha256(content).hexdigest() != expected.sha256:
        raise UpdateRefusedError(UpdateErrorCode.BUNDLE_INVALID, "发布包与清单里的校验值不符")
    return content


def _is_unsettled(outcome: DeployOutcome) -> bool:
    """改动之后既没成功，也没能恢复，部署脚本的现场还留着。"""
    return outcome.result is UpdateResult.FAILED and outcome.error_code == UpdateErrorCode.RESTORE_FAILED.value


class Updater:
    """执行会改动正在运行的版本的操作。调用方必须持有操作锁。"""

    def __init__(self, context: NodeContext, config: NodeConfig, state: NodeState, lock_descriptor: int) -> None:
        """
        Args:
            context: 外部依赖。
            config: 本机配置。
            state: 当前状态，会被就地修改并落盘。
            lock_descriptor: 操作锁的描述符，传给部署脚本继承。
        """
        self._context = context
        self._config = config
        self._state = state
        self._lock_descriptor = lock_descriptor

    # ---------- 更新 ----------

    def update(self, target: ReleaseTarget) -> UpdateRecord:
        """安装一个版本，失败时自动恢复。

        Args:
            target: 要装的版本；清单必须与它一致。

        Returns:
            结果，同时记进状态文件。

        Raises:
            RecoveryError: 有中断的操作没恢复，或这次失败后没能恢复。
            OSError: 状态文件写不进去。
        """
        self._require_no_pending()
        state = self._state
        # 同意只用一次：无论成败，再装要重新同意
        state.approved_sequence = 0
        self._save_pending(
            PendingOperation(Operation.UPDATE, PendingStep.PREPARE, target.version, target.sequence, commit="")
        )
        self._context.publish_status(state, RunningStep.DOWNLOAD)
        try:
            commit = self._prepare(target)
        except UpdateRefusedError as error:
            _logger.error("更新 %s 没有开始：%s（%s）", target.version, error, error.code.value)
            self._clean_partial_files()
            return self._finish(UpdateResult.FAILED, error.code.value)
        outcome = self._run_deploy_script(script_commit=commit, arguments=(commit,), target_commit=commit)
        return self._settle(outcome, was_interrupted=False)

    def _prepare(self, target: ReleaseTarget) -> str:
        """下载、核对并解开发布包，返回提交哈希；失败时不改动正在运行的版本。"""
        try:
            manifest, raw, signature = fetch_target_manifest(self._context, self._config, target)
            self._check_installable(manifest)
            self._install_release_files(manifest, raw, signature)
        except ReleaseError as error:
            raise UpdateRefusedError(release_error_code(error), str(error)) from error
        except StateError as error:
            raise UpdateRefusedError(UpdateErrorCode.INTERNAL, str(error)) from error
        except OSError as error:
            is_disk_full = error.errno in _DISK_FULL_ERRORS
            code = UpdateErrorCode.DISK_FULL if is_disk_full else UpdateErrorCode.INTERNAL
            raise UpdateRefusedError(code, f"写文件失败：{error}") from error
        return manifest.commit

    def _check_installable(self, manifest: ReleaseManifest) -> None:
        require_installable(self._context, self._config, self._state, manifest)
        if self._context.free_bytes(self._context.paths.deploy_dir) < MIN_FREE_DISK_GB * BYTES_PER_GB:
            raise UpdateRefusedError(UpdateErrorCode.DISK_FULL, f"硬盘剩余不足 {MIN_FREE_DISK_GB} GB")

    def _install_release_files(self, manifest: ReleaseManifest, raw: bytes, signature: bytes) -> None:
        paths = self._context.paths
        content = fetch_bundle(self._context, self._config, manifest)
        self._clean_partial_files()
        write_atomic(paths.bundle_file, content, PRIVATE_FILE_MODE)
        paths.releases_dir.mkdir(mode=PUBLIC_DIR_MODE, exist_ok=True)
        extract_bundle(paths.bundle_file, paths.staging_dir)
        # 恢复也要靠它，没有的话中断后就无从恢复
        if not (paths.staging_dir / DEPLOY_SCRIPT).is_file():
            raise UpdateRefusedError(UpdateErrorCode.BUNDLE_INVALID, "发布包里没有部署脚本")
        for name, data in ((MANIFEST_FILE_NAME, raw), (SIGNATURE_FILE_NAME, signature)):
            write_atomic(paths.staging_dir / name, data, PUBLIC_FILE_MODE)
        destination = paths.release_dir(manifest.commit)
        if destination.exists():
            # 上次失败留下的，或同一提交又发了一版
            os.replace(destination, paths.replaced_dir)
        os.replace(paths.staging_dir, destination)
        sync_directory(paths.releases_dir)
        self._clean_partial_files()

    def _clean_partial_files(self) -> None:
        paths = self._context.paths
        paths.bundle_file.unlink(missing_ok=True)
        # 两次改名之间被杀：换下来的可能正是在用的版本或回滚要用的版本，放回去
        for release in (self._state.current, self._state.previous):
            if release is None or not paths.replaced_dir.exists():
                continue
            destination = paths.release_dir(release.commit)
            if not destination.exists():
                os.replace(paths.replaced_dir, destination)
        for directory in (paths.staging_dir, paths.replaced_dir):
            if directory.exists():
                shutil.rmtree(directory)

    # ---------- 回滚 ----------

    def rollback(self) -> UpdateRecord:
        """回到上一个版本。最高序号不降低，所以之后不能再装回现在这个版本。

        Returns:
            结果，同时记进状态文件。

        Raises:
            NodeError: 没有可以回到的版本。
            RecoveryError: 有中断的操作没恢复，或这次失败后没能恢复。
            OSError: 状态文件写不进去。
        """
        self._require_no_pending()
        current, previous = self._state.current, self._state.previous
        if current is None or previous is None:
            raise NodeError("没有可以回到的版本")
        self._state.pending = PendingOperation(
            Operation.ROLLBACK, PendingStep.DEPLOY, previous.version, previous.sequence, previous.commit
        )
        outcome = self._run_deploy_script(
            script_commit=current.commit, arguments=("--rollback",), target_commit=previous.commit
        )
        return self._settle(outcome, was_interrupted=False)

    # ---------- 恢复 ----------

    def recover(self) -> UpdateRecord | None:
        """处理上次中断的操作；没有时什么都不做。可以重复调用。

        Returns:
            补记的结果；没有中断的操作，或只差替换更新程序时返回空值。

        Raises:
            RecoveryError: 这次仍没能恢复，进行中的步骤保留，下次运行再试。
            OSError: 状态文件写不进去。
        """
        pending = self._state.pending
        if pending is None:
            return None
        _logger.warning("上次的操作被中断（%s，%s），正在恢复", pending.operation.value, pending.step.value)
        if pending.step is PendingStep.PREPARE:
            self._clean_partial_files()
            return self._finish(UpdateResult.FAILED, UpdateErrorCode.INTERRUPTED.value)
        if pending.step is PendingStep.REPLACE_SELF:
            self._replace_program_and_finish(pending.commit)
            return None
        outcome = self._context.deployment.read_outcome()
        if outcome is not None and _is_unsettled(outcome):
            # 上次没能恢复，现在再试
            outcome = None
        return self._settle(outcome, was_interrupted=True)

    # ---------- 共用 ----------

    def _require_no_pending(self) -> None:
        if self._state.pending is not None:
            raise RecoveryError("上次中断的操作还没有恢复")

    def _require_pending(self) -> PendingOperation:
        pending = self._state.pending
        if pending is None:
            raise RecoveryError("没有进行中的操作")
        return pending

    def _save_pending(self, pending: PendingOperation) -> None:
        self._state.pending = pending
        self._context.save_state(self._state)

    def _run_deploy_script(
        self, *, script_commit: str, arguments: tuple[str, ...], target_commit: str
    ) -> DeployOutcome | None:
        """落盘「部署阶段」，再运行部署脚本。脚本取自 ``script_commit``，清单属于 ``target_commit``。"""
        pending = self._require_pending()
        deployment = self._context.deployment
        # 先删旧结果再落盘：反过来的话，两步之间被杀会把旧结果当成这一次的
        deployment.clear_outcome()
        self._save_pending(replace(pending, step=PendingStep.DEPLOY, commit=target_commit))
        return deployment.run_script(
            script_commit,
            arguments,
            manifest_commit=target_commit,
            image_prefix=self._config.image_prefix,
            lock_descriptor=self._lock_descriptor,
            on_step=lambda step: self._context.publish_status(self._state, step),
        )

    def _settle(self, outcome: DeployOutcome | None, *, was_interrupted: bool) -> UpdateRecord:
        """按部署脚本的结果收尾；没有结果时先让它恢复。"""
        fallback_code = UpdateErrorCode.INTERRUPTED if was_interrupted else UpdateErrorCode.INTERNAL
        if outcome is None:
            outcome = self._run_recovery_script()
            if not _is_unsettled(outcome):
                outcome = replace(outcome, error_code=fallback_code.value)
        if _is_unsettled(outcome):
            self._keep_pending(outcome.error_code)
        if outcome.result is UpdateResult.SUCCEEDED:
            return self._complete()
        return self._finish(outcome.result, outcome.error_code or fallback_code.value)

    def _run_recovery_script(self) -> DeployOutcome:
        """让部署脚本判断现场：确认目标版本，或退回原来的版本。"""
        pending = self._require_pending()
        current = self._state.current
        # 更新时脚本来自新版本；回滚时来自正在运行的版本
        script_commit = pending.commit
        if pending.operation is Operation.ROLLBACK and current is not None:
            script_commit = current.commit
        outcome = self._run_deploy_script(
            script_commit=script_commit, arguments=("--recover", pending.commit), target_commit=pending.commit
        )
        if outcome is None:
            raise RecoveryError(_RECOVERY_FAILED_MESSAGE)
        if outcome.result is UpdateResult.FAILED and outcome.error_code == UpdateErrorCode.HEALTH_FAILED.value:
            # 已经切换到目标版本，只是现在没就绪。当成「没改动」会记错版本，等下次再确认
            raise RecoveryError(_RECOVERY_FAILED_MESSAGE)
        return outcome

    def _keep_pending(self, error_code: str) -> NoReturn:
        """旧版本也没能恢复：上报这个结果，但保留现场，下次运行继续恢复，恢复之前不接受别的改动。"""
        pending = self._require_pending()
        if pending.operation is Operation.UPDATE:
            self._state.blocked_sequence = pending.sequence
        self._add_record(pending, UpdateResult.FAILED, error_code)
        self._context.save_and_publish(self._state)
        raise RecoveryError(_RECOVERY_FAILED_MESSAGE)

    def _complete(self) -> UpdateRecord:
        """目标版本已上线：更新版本与序号，再替换更新程序。"""
        state = self._state
        pending = self._require_pending()
        is_update = pending.operation is Operation.UPDATE
        state.previous = state.current if is_update else None
        state.current = InstalledRelease(pending.version, pending.sequence, pending.commit)
        state.highest_sequence = max(state.highest_sequence, pending.sequence)
        state.install_target = None
        # 是否含安全更新是按旧的当前版本算的，下次上报时重新取
        state.available = None
        if not is_update:
            return self._finish(UpdateResult.SUCCEEDED, NO_ERROR)
        state.blocked_sequence = 0
        record = self._add_record(pending, UpdateResult.SUCCEEDED, NO_ERROR)
        self._save_pending(replace(pending, step=PendingStep.REPLACE_SELF))
        self._replace_program_and_finish(pending.commit)
        return record

    def _finish(self, result: UpdateResult, error_code: str) -> UpdateRecord:
        """记下结果，清掉进行中的步骤。"""
        state = self._state
        pending = self._require_pending()
        if pending.operation is Operation.UPDATE and result is UpdateResult.ROLLED_BACK:
            state.blocked_sequence = pending.sequence
        record = self._add_record(pending, result, error_code)
        state.pending = None
        self._context.save_and_publish(state)
        return record

    def _add_record(self, pending: PendingOperation, result: UpdateResult, error_code: str) -> UpdateRecord:
        record = UpdateRecord(
            pending.operation, pending.version, pending.sequence, result, error_code, self._context.now()
        )
        self._state.add_record(record)
        _logger.info("%s %s：%s %s", pending.operation.value, pending.version, result.value, error_code)
        return record

    # ---------- 替换自己 ----------

    def _replace_program_and_finish(self, commit: str) -> None:
        release_dir = self._context.paths.release_dir(commit)
        # 新版本已经在正常运行，这里失败只影响以后的更新：保留旧的，记日志，不算更新失败
        try:
            self._replace_program(release_dir / PROGRAM_NAME)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            _logger.error("没能替换更新程序，继续用旧的：%s", error)
        try:
            self._replace_allowed_signers(release_dir)
        except (OSError, ValueError, ReleaseError) as error:
            _logger.error("没有采用新版本带的验签公钥：%s", error)
        self._state.pending = None
        self._context.save_and_publish(self._state)

    def _replace_program(self, source: Path) -> None:
        program = self._context.paths.program
        content = read_limited(source, MAX_PROGRAM_BYTES)
        if program.exists():
            current = read_limited(program, MAX_PROGRAM_BYTES)
            if current == content:
                return
        else:
            current = None
        candidate = program.with_name(f"{PROGRAM_NAME}.new")
        write_atomic(candidate, content, PROGRAM_MODE)
        try:
            subprocess.run(  # noqa: S603 -- 参数列表，不经 shell
                [str(candidate), SELF_TEST_OPTION],
                env=base_environment(self._context.paths),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=SELF_TEST_TIMEOUT_SECONDS,
                check=True,
            )
            if current is not None:
                write_atomic(program.with_name(f"{PROGRAM_NAME}.previous"), current, PROGRAM_MODE)
            os.replace(candidate, program)
        finally:
            candidate.unlink(missing_ok=True)
        sync_directory(program.parent)

    def _replace_allowed_signers(self, release_dir: Path) -> None:
        """采用发布包里的公钥名单，换签名密钥靠它；名单认不出本版自己的签名时不采用，免得以后都更新不了。"""
        content = read_limited(release_dir / ALLOWED_SIGNERS_MEMBER, MAX_ALLOWED_SIGNERS_BYTES)
        verify_signature(
            read_limited(release_dir / MANIFEST_FILE_NAME, MAX_MANIFEST_BYTES),
            read_limited(release_dir / SIGNATURE_FILE_NAME, MAX_SIGNATURE_BYTES),
            content.decode("utf-8"),
        )
        write_atomic(self._context.paths.allowed_signers, content, PUBLIC_FILE_MODE)
