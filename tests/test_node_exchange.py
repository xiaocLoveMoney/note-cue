"""前台与更新程序交换的两个文件：各自用真实的写入代码写，再用对方真实的解析代码读。

两边是独立的实现（更新程序只用标准库、兼容 3.10），格式只在契约里约定，靠这里保证没有走样。
"""

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from note_cue.clock import now_millis
from note_cue.service import node_update_service
from note_cue.service.node_update_service import NodeUpdateService, parse_status
from note_cue_node.consts import (
    HISTORY_KEEP,
    MILLIS_PER_DAY,
    WITHHELD_NOTICE_DAYS,
    HubStatus,
    Operation,
    RequestAction,
    RunningStep,
    UpdateErrorCode,
    UpdatePolicy,
    UpdateResult,
)
from note_cue_node.exchange import STATUS_FILE_NAME, NodeRequest, take_request, write_status
from note_cue_node.state import AvailableRelease, InstalledRelease, LatestRelease, NodeState, UpdateRecord
from note_cue_release.consts import MAX_NOTES_LENGTH, MAX_SEQUENCE

COMMIT = "a" * 40


def full_state(now: int) -> NodeState:
    """每个字段都有值、每种错误码都出现过、三种提示齐全的状态。"""
    records = [
        UpdateRecord(operation, "v1.2.0", MAX_SEQUENCE - 1, result, code, now)
        for operation in Operation
        for result in UpdateResult
        for code in ("", *(item.value for item in UpdateErrorCode))
    ]
    return NodeState(
        current=InstalledRelease("v1.1.0", 1, COMMIT),
        highest_sequence=1,
        update_policy=UpdatePolicy.AUTO,
        blocked_sequence=2,
        available=AvailableRelease("v1.2.0", 2, "说" * MAX_NOTES_LENGTH, True, now),
        latest=LatestRelease("v1.3.0", 3, now - WITHHELD_NOTICE_DAYS * MILLIS_PER_DAY),
        hub_status=HubStatus.REJECTED,
        latest_succeeded_at=now - WITHHELD_NOTICE_DAYS * MILLIS_PER_DAY,
        history=records,
    )


@pytest.mark.parametrize("step", list(RunningStep))
def test_page_reads_what_the_updater_writes(tmp_path: Path, step: RunningStep) -> None:
    now = now_millis()
    whole = full_state(now)
    for start in range(0, len(whole.history), HISTORY_KEEP):
        state = full_state(now)
        state.history = whole.history[start : start + HISTORY_KEEP]
        write_status(tmp_path, state, step, now)
        status = parse_status((tmp_path / STATUS_FILE_NAME).read_bytes())
        assert status.running_step == step.value and status.is_blocked
        assert len(status.notices) == len({notice.code for notice in status.notices}) == 3
        assert [(item.operation, item.result, item.error_code) for item in status.history] == [
            (item.operation.value, item.result.value, item.error_code) for item in state.history
        ]


def test_page_reads_the_status_before_installation(tmp_path: Path) -> None:
    write_status(tmp_path, NodeState(), RunningStep.NONE, now_millis())
    status = parse_status((tmp_path / STATUS_FILE_NAME).read_bytes())
    assert (status.version, status.sequence, status.available, status.last_update) == ("", 0, None, None)


@pytest.mark.parametrize(
    ("action", "fields", "expected"),
    [
        ("check", {}, NodeRequest(RequestAction.CHECK)),
        ("approve", {"sequence": 12}, NodeRequest(RequestAction.APPROVE, sequence=12)),
        ("set_policy", {"policy": "auto"}, NodeRequest(RequestAction.SET_POLICY, policy=UpdatePolicy.AUTO)),
        ("set_policy", {"policy": "manual"}, NodeRequest(RequestAction.SET_POLICY, policy=UpdatePolicy.MANUAL)),
    ],
)
def test_updater_accepts_what_the_page_writes(
    tmp_path: Path, action: str, fields: dict[str, object], expected: NodeRequest
) -> None:
    settings = SimpleNamespace(node_status_dir=tmp_path, node_request_dir=tmp_path)
    service = NodeUpdateService(None, settings, None, None, None)  # type: ignore[arg-type]
    values = {**fields}
    if "policy" in values:
        values["policy"] = node_update_service.UpdatePolicy(values["policy"])
    asyncio.run(service._write(node_update_service.RequestAction(action), **values))  # type: ignore[arg-type]
    assert take_request(tmp_path) == expected
    assert list(tmp_path.iterdir()) == []
