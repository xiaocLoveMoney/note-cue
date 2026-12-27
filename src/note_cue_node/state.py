"""``state.json``：当前与最高序号、更新方式、进行中的步骤、最近几次更新。"""

from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

from note_cue_node.consts import (
    HISTORY_KEEP,
    MAX_STATE_BYTES,
    PRIVATE_FILE_MODE,
    PROGRAM_NAME,
    STATE_FORMAT,
    HubStatus,
    Operation,
    PendingStep,
    UpdateErrorCode,
    UpdatePolicy,
    UpdateResult,
)
from note_cue_node.errors import NodeError, StateError
from note_cue_node.files import (
    dump_json,
    parse_object,
    read_limited,
    require_enum,
    require_int,
    require_object,
    require_text,
    write_atomic,
)
from note_cue_release.consts import MAX_NOTES_LENGTH, MAX_SEQUENCE
from note_cue_release.patterns import COMMIT_PATTERN, VERSION_PATTERN

_MAX_MILLIS = 253_402_300_799_999
"""公元 9999 年末。"""
NO_ERROR = ""


@dataclass(frozen=True)
class ReleaseTarget:
    """要安装的版本。"""

    version: str
    sequence: int


@dataclass(frozen=True)
class InstalledRelease:
    """装过的版本。"""

    version: str
    sequence: int
    commit: str


@dataclass(frozen=True)
class AvailableRelease:
    """管理后台推荐、并且已验过签的版本。"""

    version: str
    sequence: int
    notes: str
    is_security: bool
    created_at: int


@dataclass(frozen=True)
class LatestRelease:
    """发布页上最新的版本。"""

    version: str
    sequence: int
    created_at: int


@dataclass(frozen=True)
class PendingOperation:
    """进行中的操作。文件里有它而没有进程在做，就说明上次被中断了。"""

    operation: Operation
    step: PendingStep
    version: str
    sequence: int
    commit: str
    """准备阶段还不知道，为空串。"""


@dataclass(frozen=True)
class UpdateRecord:
    """一次更新或回滚的结果。"""

    operation: Operation
    version: str
    sequence: int
    result: UpdateResult
    error_code: str
    """``UpdateErrorCode`` 的取值，没有错误时为空串。"""
    finished_at: int


@dataclass
class NodeState:
    """状态文件的内容。"""

    current: InstalledRelease | None = None
    previous: InstalledRelease | None = None
    """回滚要回到的版本；只能退一次。"""
    highest_sequence: int = 0
    """成功安装过的最高序号，只增不减，回滚后也不降低。"""
    update_policy: UpdatePolicy = UpdatePolicy.MANUAL
    approved_sequence: int = 0
    """用户同意安装的序号，0 表示没有。"""
    blocked_sequence: int = 0
    """装过但失败恢复了的序号，自动方式不再重试，0 表示没有。"""
    install_target: ReleaseTarget | None = None
    """首次安装要装的版本。"""
    pending: PendingOperation | None = None
    available: AvailableRelease | None = None
    latest: LatestRelease | None = None
    hub_status: HubStatus = HubStatus.NEVER
    latest_checked_at: int = 0
    latest_succeeded_at: int = 0
    """最近一次查到发布页的时间；从没查到过时，是第一次尝试的时间。"""
    history: list[UpdateRecord] = field(default_factory=list)
    """新的在前。"""

    @property
    def current_sequence(self) -> int:
        """当前版本的序号，没装过为 0。"""
        return self.current.sequence if self.current is not None else 0

    @property
    def current_version(self) -> str:
        """当前版本号，没装过为空串。"""
        return self.current.version if self.current is not None else ""

    @property
    def last_update(self) -> UpdateRecord | None:
        """最近一次更新的结果，不含回滚。"""
        return next((record for record in self.history if record.operation is Operation.UPDATE), None)

    def add_record(self, record: UpdateRecord) -> None:
        """记下一次结果。与上一条除时间外完全相同时只更新时间，自动重试不会把历史刷满。"""
        if self.history and replace(self.history[0], finished_at=record.finished_at) == record:
            self.history[0] = record
            return
        self.history = [record, *self.history][:HISTORY_KEEP]


_STATE_KEYS = ("format", *NodeState.__dataclass_fields__)


def require_installed(state: NodeState) -> InstalledRelease:
    """返回正在运行的版本。

    Raises:
        NodeError: 前台还没有装好。
    """
    if state.current is None:
        raise NodeError(f"还没有装好，请先运行：sudo {PROGRAM_NAME} setup")
    return state.current


def load_state(path: Path) -> NodeState:
    """读取状态；文件不存在时返回全新的状态。

    Raises:
        StateError: 文件损坏或读不了。
    """
    try:
        document = parse_object(read_limited(path, MAX_STATE_BYTES), _STATE_KEYS)
        return _parse_state(document)
    except FileNotFoundError:
        return NodeState()
    except (OSError, ValueError) as error:
        raise StateError(f"状态文件 {path} 不可用（{error}）。请联系管理员，不要直接删除它") from error


def save_state(path: Path, state: NodeState) -> None:
    """原子写入状态并刷盘。

    Raises:
        OSError: 写不进去，原文件不变。
    """
    write_atomic(path, dump_json({"format": STATE_FORMAT, **asdict(state)}), PRIVATE_FILE_MODE)


def _parse_state(document: dict[str, Any]) -> NodeState:
    if document["format"] != STATE_FORMAT:
        raise ValueError("格式版本不支持")
    history = document["history"]
    if not isinstance(history, list) or len(history) > HISTORY_KEEP:
        raise ValueError("更新记录不对")
    state = NodeState(
        current=_parse_installed(document["current"]),
        previous=_parse_installed(document["previous"]),
        highest_sequence=_sequence(document["highest_sequence"]),
        update_policy=require_enum(document["update_policy"], UpdatePolicy),
        approved_sequence=_sequence(document["approved_sequence"]),
        blocked_sequence=_sequence(document["blocked_sequence"]),
        install_target=_parse_target(document["install_target"]),
        pending=_parse_pending(document["pending"]),
        available=_parse_available(document["available"]),
        latest=_parse_latest(document["latest"]),
        hub_status=require_enum(document["hub_status"], HubStatus),
        latest_checked_at=_millis(document["latest_checked_at"]),
        latest_succeeded_at=_millis(document["latest_succeeded_at"]),
        history=[_parse_record(item) for item in history],
    )
    if state.highest_sequence < state.current_sequence:
        raise ValueError("最高序号小于当前序号")
    return state


def _sequence(value: Any) -> int:
    return require_int(value, MAX_SEQUENCE)


def _millis(value: Any) -> int:
    return require_int(value, _MAX_MILLIS)


def _version(value: Any) -> str:
    return require_text(value, VERSION_PATTERN)


def _parse_installed(value: Any) -> InstalledRelease | None:
    if value is None:
        return None
    fields = require_object(value, InstalledRelease.__dataclass_fields__)
    return InstalledRelease(
        _version(fields["version"]), _sequence(fields["sequence"]), require_text(fields["commit"], COMMIT_PATTERN)
    )


def _parse_target(value: Any) -> ReleaseTarget | None:
    if value is None:
        return None
    fields = require_object(value, ReleaseTarget.__dataclass_fields__)
    return ReleaseTarget(_version(fields["version"]), _sequence(fields["sequence"]))


def _parse_pending(value: Any) -> PendingOperation | None:
    if value is None:
        return None
    fields = require_object(value, PendingOperation.__dataclass_fields__)
    step = require_enum(fields["step"], PendingStep)
    commit = fields["commit"]
    if step is not PendingStep.PREPARE or commit != "":
        require_text(commit, COMMIT_PATTERN)
    return PendingOperation(
        operation=require_enum(fields["operation"], Operation),
        step=step,
        version=_version(fields["version"]),
        sequence=_sequence(fields["sequence"]),
        commit=commit,
    )


def _parse_available(value: Any) -> AvailableRelease | None:
    if value is None:
        return None
    fields = require_object(value, AvailableRelease.__dataclass_fields__)
    notes = fields["notes"]
    is_security = fields["is_security"]
    if not isinstance(notes, str) or len(notes) > MAX_NOTES_LENGTH or not isinstance(is_security, bool):
        raise ValueError("可用版本的内容不对")
    return AvailableRelease(
        version=_version(fields["version"]),
        sequence=_sequence(fields["sequence"]),
        notes=notes,
        is_security=is_security,
        created_at=_millis(fields["created_at"]),
    )


def _parse_latest(value: Any) -> LatestRelease | None:
    if value is None:
        return None
    fields = require_object(value, LatestRelease.__dataclass_fields__)
    return LatestRelease(_version(fields["version"]), _sequence(fields["sequence"]), _millis(fields["created_at"]))


def _parse_record(value: Any) -> UpdateRecord:
    fields = require_object(value, UpdateRecord.__dataclass_fields__)
    error_code = fields["error_code"]
    if error_code != NO_ERROR:
        error_code = require_enum(error_code, UpdateErrorCode).value
    return UpdateRecord(
        operation=require_enum(fields["operation"], Operation),
        version=_version(fields["version"]),
        sequence=_sequence(fields["sequence"]),
        result=require_enum(fields["result"], UpdateResult),
        error_code=error_code,
        finished_at=_millis(fields["finished_at"]),
    )
