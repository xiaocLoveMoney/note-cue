"""定时检查：处理请求、上报、查发布页，按需更新。调用方必须持有操作锁。"""

import logging
from collections.abc import Mapping
from typing import Any

from note_cue_node.config import NodeConfig
from note_cue_node.consts import (
    FORCED_CHECK_MINUTES,
    HUB_PROTOCOL,
    LATEST_CHECK_HOURS,
    LATEST_RETRY_HOURS,
    MILLIS_PER_HOUR,
    MILLIS_PER_MINUTE,
    MILLIS_PER_SECOND,
    HubStatus,
    Operation,
    RequestAction,
    UpdateErrorCode,
    UpdatePolicy,
    UpdateResult,
)
from note_cue_node.context import NodeContext
from note_cue_node.errors import HubError, HubRejectedError, NodeError, StateError, UpdateRefusedError
from note_cue_node.exchange import NodeRequest, take_request
from note_cue_node.state import (
    AvailableRelease,
    LatestRelease,
    NodeState,
    ReleaseTarget,
    UpdateRecord,
)
from note_cue_node.updater import Updater, fetch_target_manifest
from note_cue_release.errors import ReleaseError
from note_cue_release.manifest import ReleaseManifest

_logger = logging.getLogger(__name__)

_REFUSED_CONTENT_CODES = frozenset({UpdateErrorCode.SIGNATURE_INVALID, UpdateErrorCode.MANIFEST_INVALID})
"""推荐版本的清单有这些问题时，不等用户同意就记成更新失败并上报，好让管理后台暂停发布。"""


class Runner:
    """一次检查的各个步骤，命令行的 ``run``、``check``、``update``、``setup`` 都由它们组成。"""

    def __init__(self, context: NodeContext, config: NodeConfig, state: NodeState, lock_descriptor: int) -> None:
        """参数含义同 ``Updater``。"""
        self._context = context
        self._config = config
        self._state = state
        self._updater = Updater(context, config, state, lock_descriptor)
        self._is_offer_fresh = False

    def run(self) -> None:
        """定时器与路径单元触发的一次完整检查。

        Raises:
            RecoveryError: 上次中断的操作没能恢复；请求已处理、状态已上报，但不会更新。
            OSError: 状态文件写不进去。
        """
        recovery_error: NodeError | None = None
        try:
            self._updater.recover()
        except NodeError as error:
            recovery_error = error
        request = take_request(self._context.paths.requests_dir)
        is_check_requested = request is not None and request.action is RequestAction.CHECK
        self._apply_request(request)
        self.report()
        self.check_latest(is_forced=is_check_requested and self._is_forced_check_due())
        if recovery_error is not None:
            raise recovery_error
        target = self._installable_target()
        if target is not None:
            self.install(target)

    def recover(self) -> None:
        """先恢复上次中断的操作，见 ``Updater.recover``。"""
        self._updater.recover()

    def install(self, target: ReleaseTarget) -> UpdateRecord:
        """安装指定版本，随后上报一次。异常见 ``Updater.update``。"""
        try:
            return self._updater.update(target)
        finally:
            # 没能恢复时会抛异常，这种结果更要让管理后台知道
            self.report()

    def rollback(self) -> UpdateRecord:
        """回到上一个版本，随后上报一次。异常见 ``Updater.rollback``。"""
        try:
            return self._updater.rollback()
        finally:
            self.report()

    # ---------- 上报 ----------

    def report(self) -> None:
        """上报状态、取回推荐版本，并落盘。管理后台不可用时只记原因，不影响别的步骤。

        Raises:
            OSError: 状态文件写不进去。
        """
        state = self._state
        client = self._context.create_hub_client(self._config.hub_url)
        try:
            target = client.heartbeat(self._config.node_token, self._build_report())
        except HubRejectedError as error:
            _logger.warning("%s", error)
            state.hub_status = HubStatus.REJECTED
            state.available = None
        except HubError as error:
            # 保留之前的推荐：管理后台宕机时，用户仍能同意已经看到的版本
            _logger.warning("%s", error)
            state.hub_status = HubStatus.UNAVAILABLE
        else:
            state.hub_status = HubStatus.OK
            self._accept_recommendation(target)
        self._save()

    def _build_report(self) -> Mapping[str, Any]:
        state = self._state
        is_installed = state.current is not None
        slots = self._context.deployment.slot_counts() if is_installed else None
        last = state.last_update
        return {
            "protocol": HUB_PROTOCOL,
            "arch": self._context.arch,
            "version": state.current_version,
            "sequence": state.current_sequence,
            "highest_sequence": state.highest_sequence,
            "update_policy": state.update_policy,
            "is_healthy": is_installed and self._context.deployment.is_healthy(),
            "slots_total": slots.total if slots is not None else None,
            "slots_used": slots.used if slots is not None else None,
            "last_update": None
            if last is None
            else {
                "sequence": last.sequence,
                "result": last.result,
                "error_code": last.error_code,
                "finished_at": last.finished_at,
            },
        }

    def _accept_recommendation(self, target: ReleaseTarget | None) -> None:
        """核对推荐版本的清单，通过了才提供给用户。管理后台不可信，它只能指出版本，内容以签名为准。"""
        state = self._state
        # 装好之前不接受推荐：首次安装的版本由安装脚本指定
        if target is None or state.current is None or target.sequence <= state.highest_sequence:
            state.available = None
            return
        available = state.available
        if available is not None and (available.version, available.sequence) == (target.version, target.sequence):
            self._is_offer_fresh = True
            return
        state.available = None
        try:
            manifest, _, _ = fetch_target_manifest(self._context, self._config, target)
        except UpdateRefusedError as error:
            _logger.error("推荐的版本 %s 不能用：%s", target.version, error)
            if error.code in _REFUSED_CONTENT_CODES:
                state.add_record(
                    UpdateRecord(
                        Operation.UPDATE,
                        target.version,
                        target.sequence,
                        UpdateResult.FAILED,
                        error.code.value,
                        self._context.now(),
                    )
                )
            return
        except StateError as error:
            _logger.error("%s", error)
            return
        state.available = _to_available(manifest, state.current_sequence)
        self._is_offer_fresh = True

    # ---------- 发布页 ----------

    def _is_forced_check_due(self) -> bool:
        elapsed = self._context.now() - self._state.latest_checked_at
        # 时钟被往回拨过时 elapsed 是负数，也查一次
        return not 0 <= elapsed < FORCED_CHECK_MINUTES * MILLIS_PER_MINUTE

    def check_latest(self, *, is_forced: bool = False) -> None:
        """到时间就查一次发布页最新版本，用来发现管理后台扣住新版本。

        Args:
            is_forced: 不管到没到时间都查。

        Raises:
            OSError: 状态文件写不进去。
        """
        state = self._state
        now = self._context.now()
        has_succeeded = state.latest_checked_at == state.latest_succeeded_at and state.latest is not None
        interval_hours = LATEST_CHECK_HOURS if has_succeeded else LATEST_RETRY_HOURS
        elapsed = now - state.latest_checked_at
        # 时钟被往回拨过时 elapsed 是负数，也查一次
        if not is_forced and 0 <= elapsed < interval_hours * MILLIS_PER_HOUR:
            return
        state.latest_checked_at = now
        try:
            manifest = self._context.fetch_latest_manifest(self._config)
        except (ReleaseError, StateError) as error:
            _logger.warning("没能查到发布页最新版本：%s", error)
            # 从没查到过时，从第一次尝试开始算天数
            state.latest_succeeded_at = state.latest_succeeded_at or now
        else:
            state.latest_succeeded_at = now
            # 旧清单可以被重放，只往前走
            if state.latest is None or manifest.sequence >= state.latest.sequence:
                state.latest = LatestRelease(manifest.version, manifest.sequence, _created_millis(manifest))
        self._save()

    # ---------- 请求与更新 ----------

    def _apply_request(self, request: NodeRequest | None) -> None:
        if request is None:
            return
        state = self._state
        if request.action is RequestAction.SET_POLICY and request.policy is not None:
            state.update_policy = request.policy
        elif request.action is RequestAction.APPROVE and request.sequence is not None:
            if state.available is None or state.available.sequence != request.sequence:
                _logger.warning("同意的版本不是正在提供的那个，已忽略")
                return
            state.approved_sequence = request.sequence
        _logger.info("收到请求：%s", request.action.value)
        # 立即落盘：请求文件已经删了，这之后被杀不能丢掉用户的选择
        self._save()

    def _installable_target(self) -> ReleaseTarget | None:
        """现在该装的版本；没有或没有得到同意时返回空值。"""
        state = self._state
        available = state.available
        if available is None or state.current is None:
            return None
        is_approved = state.approved_sequence == available.sequence
        # 自动安装只认管理后台这一次的推荐：之前推荐过的可能已经撤回
        is_automatic = (
            state.update_policy is UpdatePolicy.AUTO
            and self._is_offer_fresh
            and available.sequence != state.blocked_sequence
        )
        if not is_approved and not is_automatic:
            return None
        return ReleaseTarget(available.version, available.sequence)

    def _save(self) -> None:
        self._context.save_state(self._state)
        self._context.publish_status(self._state)


def _to_available(manifest: ReleaseManifest, current_sequence: int) -> AvailableRelease:
    return AvailableRelease(
        version=manifest.version,
        sequence=manifest.sequence,
        notes=manifest.notes,
        is_security=current_sequence < manifest.security_sequence,
        created_at=_created_millis(manifest),
    )


def _created_millis(manifest: ReleaseManifest) -> int:
    return int(manifest.created_at.timestamp()) * MILLIS_PER_SECOND
