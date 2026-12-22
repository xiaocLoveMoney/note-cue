"""与事务前台交换的文件：请求一律当作不可信输入，状态的格式固定。"""

import json
import os
import socket
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from note_cue_node import exchange
from note_cue_node.consts import (
    MAX_STATUS_BYTES,
    MILLIS_PER_DAY,
    HubStatus,
    Operation,
    RequestAction,
    RunningStep,
    UpdateErrorCode,
    UpdatePolicy,
    UpdateResult,
)
from note_cue_node.exchange import NodeRequest, build_notices, take_request, write_status
from note_cue_node.state import AvailableRelease, InstalledRelease, LatestRelease, NodeState, UpdateRecord

from .conftest import FIXTURES, NOW, Machine, commit_of

SAMPLE = FIXTURES / "status_sample.json"
NESTED_DEPTH = 1100
"""超过 Python 默认的递归上限（1000）即可复现；再深在 macOS 上会很慢。"""
VALID = {"protocol": 1, "action": "check", "sequence": None, "policy": None}


@pytest.fixture
def requests(tmp_path: Path) -> Path:
    directory = tmp_path / "requests"
    directory.mkdir()
    return directory


def write(directory: Path, content: Any) -> Path:
    path = directory / "request.json"
    path.write_bytes(content if isinstance(content, bytes) else json.dumps(content).encode())
    return path


@pytest.mark.parametrize(
    ("document", "expected"),
    [
        (VALID, NodeRequest(RequestAction.CHECK)),
        ({**VALID, "action": "approve", "sequence": 6}, NodeRequest(RequestAction.APPROVE, sequence=6)),
        (
            {**VALID, "action": "set_policy", "policy": "auto"},
            NodeRequest(RequestAction.SET_POLICY, policy=UpdatePolicy.AUTO),
        ),
    ],
)
def test_valid_request(requests: Path, document: Any, expected: NodeRequest) -> None:
    path = write(requests, document)
    assert take_request(requests) == expected
    assert not path.exists()
    assert take_request(requests) is None


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"{",
        b"\xff\xfe",
        b"[" * 1000,
        b"null",
        b'{"protocol": 1, "protocol": 1, "action": "check", "sequence": null, "policy": null}',
        json.dumps(VALID).encode() + b" " * 1024,
        {**VALID, "protocol": 2},
        {**VALID, "protocol": True},
        {**VALID, "action": "rollback"},
        {**VALID, "action": "restart"},
        {**VALID, "action": ["check"]},
        {**VALID, "url": "https://evil.test"},
        {"protocol": 1, "action": "check"},
        {**VALID, "sequence": 6},
        {**VALID, "policy": "auto"},
        {**VALID, "action": "approve"},
        {**VALID, "action": "approve", "sequence": "6"},
        {**VALID, "action": "approve", "sequence": True},
        {**VALID, "action": "approve", "sequence": -1},
        {**VALID, "action": "approve", "sequence": 10**7},
        {**VALID, "action": "approve", "sequence": 6, "policy": "auto"},
        {**VALID, "action": "set_policy"},
        {**VALID, "action": "set_policy", "policy": "always"},
        {**VALID, "action": "set_policy", "policy": "auto", "sequence": 1},
    ],
)
def test_invalid_request_is_deleted_and_ignored(requests: Path, content: Any) -> None:
    path = write(requests, content)
    assert take_request(requests) is None
    assert not path.exists()


def link_to_valid_request(path: Path) -> None:
    target = path.parent.parent / "valid.json"
    target.write_text(json.dumps(VALID), encoding="utf-8")
    path.symlink_to(target)


def broken_link(path: Path) -> None:
    path.symlink_to("/nonexistent")


def full_directory(path: Path) -> None:
    (path / "nested").mkdir(parents=True)
    (path / "nested" / "file").write_text("x", encoding="utf-8")
    (path / "link").symlink_to(path.parent.parent)


def unix_socket(path: Path) -> None:
    # 套接字路径有长度上限，先在短路径上建好再移过来
    with tempfile.TemporaryDirectory(dir="/tmp") as short, socket.socket(socket.AF_UNIX) as server:  # noqa: S108
        server.bind(f"{short}/s")
        os.rename(f"{short}/s", path)


@pytest.mark.parametrize("make", [link_to_valid_request, broken_link, os.mkfifo, os.mkdir, full_directory, unix_socket])
def test_special_file_is_deleted_and_ignored(requests: Path, make: Callable[[Path], None]) -> None:
    keep = requests.parent / "keep"
    keep.touch()
    path = requests / "request.json"
    make(path)
    assert take_request(requests) is None
    assert not os.path.lexists(path)
    assert keep.exists()
    if make is link_to_valid_request:
        assert (requests.parent / "valid.json").exists()
    assert list(requests.iterdir()) == []


def nest_directories(path: Path, depth: int) -> None:
    """逐层建目录；路径总长会超过系统上限，只能从上一层的描述符往下建。"""
    path.mkdir()
    descriptor = os.open(path, os.O_RDONLY)
    for _ in range(depth):
        os.mkdir("d", dir_fd=descriptor)
        child = os.open("d", os.O_RDONLY, dir_fd=descriptor)
        os.close(descriptor)
        descriptor = child
    os.close(descriptor)


def test_deeply_nested_directory_does_not_stop_the_updater(machine: Machine) -> None:
    """``shutil.rmtree`` 在 Python 3.10 上遇到它会抛 ``RecursionError``。"""
    nest_directories(machine.paths.requests_dir / "request.json", NESTED_DEPTH)
    assert machine.command("run") == 0
    assert list(machine.paths.requests_dir.iterdir()) == []
    assert len(machine.hub.reports) == 1


def test_oversized_directory_is_moved_aside(requests: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(exchange, "_MAX_DISCARDED_ENTRIES", 3)
    path = requests / "request.json"
    path.mkdir()
    for index in range(5):
        (path / str(index)).touch()
    assert take_request(requests) is None
    # 没清理完也不能留在原位，否则路径单元会反复触发
    assert not path.exists()
    write(requests, VALID)
    assert take_request(requests) == NodeRequest(RequestAction.CHECK)


def test_request_that_cannot_be_removed_does_not_stop_the_updater(
    machine: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    (machine.paths.requests_dir / "request.json").mkdir()

    def refuse(*_: Any, **__: Any) -> None:
        raise PermissionError

    monkeypatch.setattr(exchange.os, "rename", refuse)
    assert machine.command("run") == 0
    assert len(machine.hub.reports) == 1


def test_unusable_request_directory(tmp_path: Path) -> None:
    assert take_request(tmp_path / "missing") is None
    (tmp_path / "real").mkdir()
    write(tmp_path / "real", VALID)
    (tmp_path / "link").symlink_to(tmp_path / "real")
    assert take_request(tmp_path / "link") is None


def test_malicious_request_through_the_command(machine: Machine) -> None:
    """走完整的 ``run``：不执行，也不影响照常上报。"""
    path = machine.paths.requests_dir / "request.json"
    os.mkfifo(path)
    assert machine.command("run") == 0
    assert not os.path.lexists(path)
    assert len(machine.hub.reports) == 1


# ---------- 状态 ----------


def sample_state() -> NodeState:
    """样例文件对应的状态。"""
    failed = UpdateRecord(
        Operation.UPDATE, "v1.7.0", 7, UpdateResult.ROLLED_BACK, UpdateErrorCode.HEALTH_FAILED.value, NOW - 60_000
    )
    rolled_back = UpdateRecord(Operation.ROLLBACK, "v1.5.0", 5, UpdateResult.SUCCEEDED, "", NOW - 3_600_000)
    updated = UpdateRecord(Operation.UPDATE, "v1.6.0", 6, UpdateResult.SUCCEEDED, "", NOW - 7_200_000)
    return NodeState(
        current=InstalledRelease("v1.5.0", 5, commit_of(5)),
        highest_sequence=6,
        blocked_sequence=7,
        available=AvailableRelease("v1.7.0", 7, "修复若干问题。\n包含安全更新。", True, NOW - MILLIS_PER_DAY),
        latest=LatestRelease("v1.9.0", 9, NOW - 20 * MILLIS_PER_DAY),
        latest_checked_at=NOW,
        latest_succeeded_at=NOW - 15 * MILLIS_PER_DAY,
        hub_status=HubStatus.REJECTED,
        history=[failed, rolled_back, updated],
    )


def test_status_matches_the_shared_sample(tmp_path: Path) -> None:
    """样例同时被前台的测试读取；要改格式，两边一起改。"""
    write_status(tmp_path, sample_state(), RunningStep.NONE, NOW)
    path = tmp_path / "status.json"
    assert json.loads(path.read_text(encoding="utf-8")) == json.loads(SAMPLE.read_text(encoding="utf-8"))
    assert path.stat().st_mode & 0o777 == 0o644
    assert [item.name for item in tmp_path.iterdir()] == ["status.json"]


def test_status_before_installation(tmp_path: Path) -> None:
    write_status(tmp_path, NodeState(), RunningStep.DOWNLOAD, NOW)
    assert json.loads((tmp_path / "status.json").read_text(encoding="utf-8")) == {
        "protocol": 1,
        "checked_at": NOW,
        "version": "",
        "sequence": 0,
        "update_policy": "manual",
        "available": None,
        "is_blocked": False,
        "running_step": "download",
        "last_update": None,
        "notices": [],
        "history": [],
    }


def test_status_size_is_limited(tmp_path: Path) -> None:
    state = sample_state()
    state.available = AvailableRelease("v1.7.0", 7, "\U0001f600" * 2000, True, NOW)
    state.history = state.history * 6
    write_status(tmp_path, state, RunningStep.NONE, NOW)
    assert (tmp_path / "status.json").stat().st_size <= MAX_STATUS_BYTES


def codes(state: NodeState, now: int = NOW) -> list[tuple[str, str, int]]:
    return [(notice["code"], notice["version"], notice["days"]) for notice in build_notices(state, now)]


def test_withheld_release_notice() -> None:
    state = NodeState(
        current=InstalledRelease("v1.5.0", 5, commit_of(5)),
        highest_sequence=5,
        latest=LatestRelease("v1.7.0", 7, NOW),
    )
    assert codes(state, NOW + 14 * MILLIS_PER_DAY - 1) == []
    assert codes(state, NOW + 14 * MILLIS_PER_DAY) == [("withheld", "v1.7.0", 14)]
    # 推荐了较旧的一版，仍算扣住最新的
    state.available = AvailableRelease("v1.6.0", 6, "", False, NOW)
    assert codes(state, NOW + 20 * MILLIS_PER_DAY) == [("withheld", "v1.7.0", 20)]
    state.available = AvailableRelease("v1.7.0", 7, "", False, NOW)
    assert codes(state, NOW + 20 * MILLIS_PER_DAY) == []
    # 装过又回滚的版本不算扣住
    state.available, state.highest_sequence = None, 7
    assert codes(state, NOW + 20 * MILLIS_PER_DAY) == []


def test_unreachable_release_page_notice() -> None:
    state = NodeState(latest_succeeded_at=NOW)
    assert codes(state, NOW + 14 * MILLIS_PER_DAY - 1) == []
    assert codes(state, NOW + 14 * MILLIS_PER_DAY) == [("release_unreachable", "", 14)]


def test_rejected_by_hub_notice() -> None:
    assert codes(NodeState(hub_status=HubStatus.REJECTED)) == [("hub_rejected", "", 0)]
    assert codes(NodeState(hub_status=HubStatus.UNAVAILABLE)) == []
