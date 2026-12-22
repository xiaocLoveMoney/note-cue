"""状态、配置与 ``.env`` 的读写。"""

import json
from pathlib import Path
from typing import Any

import pytest

from note_cue_node.config import NodeConfig, NodePaths, load_config, normalize_base_url, save_config
from note_cue_node.consts import HISTORY_KEEP, Operation, PendingStep, UpdateResult
from note_cue_node.env_file import read_env_value, set_env_values
from note_cue_node.errors import ConfigError, StateError
from note_cue_node.files import write_atomic
from note_cue_node.state import NodeState, PendingOperation, UpdateRecord, load_state, save_state

from .conftest import Machine, commit_of
from .test_exchange import sample_state


def full_state() -> NodeState:
    state = sample_state()
    state.previous = state.current
    state.pending = PendingOperation(Operation.UPDATE, PendingStep.DEPLOY, "v1.7.0", 7, commit_of(7))
    return state


def test_state_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    assert load_state(path) == NodeState()
    for state in (NodeState(), full_state()):
        save_state(path, state)
        assert load_state(path) == state
    assert path.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize(
    "change",
    [
        {"format": 2},
        {"extra": 1},
        {"highest_sequence": 4},
        {"highest_sequence": -1},
        {"highest_sequence": True},
        {"update_policy": "always"},
        {"current": {"version": "v1.5.0", "sequence": 5, "commit": "../../etc"}},
        {"current": {"version": "v1.5.0", "sequence": 5}},
        {"pending": {"operation": "update", "step": "deploy", "version": "v1.7.0", "sequence": 7, "commit": ""}},
        {"history": {}},
        {"history": [1]},
        {"available": []},
    ],
)
def test_damaged_state_is_not_treated_as_fresh(tmp_path: Path, change: dict[str, Any]) -> None:
    """当成全新安装的话，最高序号归零，防降级就失效了。"""
    path = tmp_path / "state.json"
    save_state(path, full_state())
    document = {**json.loads(path.read_text(encoding="utf-8")), **change}
    path.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(StateError):
        load_state(path)


@pytest.mark.parametrize("content", [b"", b"{", b"x" * 300_000], ids=["empty", "broken", "oversized"])
def test_unreadable_state_is_reported(tmp_path: Path, content: bytes) -> None:
    path = tmp_path / "state.json"
    path.write_bytes(content)
    with pytest.raises(StateError):
        load_state(path)


def test_damaged_state_stops_the_run_but_consumes_the_request(machine: Machine) -> None:
    """请求文件留着的话，路径单元会不停触发。"""
    machine.paths.state_file.write_text("{", encoding="utf-8")
    machine.request("check")
    assert machine.command("run") == 1
    assert list(machine.paths.requests_dir.iterdir()) == []


def test_history_is_limited_and_repeats_are_merged() -> None:
    state = NodeState()
    for number in range(1, HISTORY_KEEP + 5):
        for time in (1, 2):
            state.add_record(
                UpdateRecord(Operation.UPDATE, f"v1.{number}.0", number, UpdateResult.FAILED, "disk_full", time)
            )
    assert len(state.history) == HISTORY_KEEP
    assert state.history[0].sequence == HISTORY_KEEP + 4
    assert {record.finished_at for record in state.history} == {2}


def test_atomic_write_failure_keeps_the_old_content(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "file"
    path.write_bytes(b"old")

    def fail(*_: Any) -> None:
        raise OSError(28, "full")

    monkeypatch.setattr("os.replace", fail)
    with pytest.raises(OSError, match="full"):
        write_atomic(path, b"new", 0o600)
    assert path.read_bytes() == b"old"
    assert [item.name for item in tmp_path.iterdir()] == ["file"]


# ---------- 配置 ----------


def test_config_round_trip_hides_the_token(fresh: Machine) -> None:
    assert load_config(fresh.paths) is None
    config = NodeConfig("https://hub.test", fresh.hub.node_token, "registry.test/a", "https://releases.test")
    save_config(fresh.paths, config)
    assert load_config(fresh.paths) == config
    assert fresh.paths.config_file.stat().st_mode & 0o777 == 0o600
    assert fresh.hub.node_token not in repr(config)


def test_damaged_config_is_reported_without_its_content(fresh: Machine) -> None:
    fresh.paths.config_file.write_text(json.dumps({"node_token": fresh.hub.node_token}), encoding="utf-8")
    with pytest.raises(ConfigError) as caught:
        load_config(fresh.paths)
    assert fresh.hub.node_token not in str(caught.value)


@pytest.mark.parametrize("url", ["https://hub.test", " https://hub.test/ ", "https://hub.test:8443/base/"])
def test_usable_urls(url: str) -> None:
    assert normalize_base_url(url) == url.strip().rstrip("/")


@pytest.mark.parametrize(
    "url",
    [
        "",
        "hub.test",
        "http://hub.test",
        "https://",
        "https://user:x@hub.test",
        "https://hub.test?a=1",
        "https://hub.test#a",
        "https://hub.test:bad",
        "https://hub.test/a b",
        "https://hub.test/\nX: y",
        "https://例子.test",
        "https://hub.test/" + "a" * 600,
    ],
)
def test_unusable_urls(url: str) -> None:
    with pytest.raises(ConfigError):
        normalize_base_url(url)


def test_deploy_directory_from_environment() -> None:
    assert NodePaths.from_environment({}).deploy_dir == Path("/opt/note-cue")
    assert NodePaths.from_environment({"NOTE_CUE_DEPLOY_DIR": "/srv/x"}).deploy_dir == Path("/srv/x")
    with pytest.raises(ConfigError):
        NodePaths.from_environment({"NOTE_CUE_DEPLOY_DIR": "relative"})


# ---------- .env ----------


def test_env_file_keeps_other_lines(tmp_path: Path) -> None:
    path = tmp_path / ".env"
    path.write_text(
        "# NOTE_CUE_DOMAIN=comment\nOTHER='a b' # note\n export NOTE_CUE_DOMAIN = old\n\nNOTE_CUE_DOMAIN=older\nLAST=1",
        encoding="utf-8",
    )
    set_env_values(path, {"NOTE_CUE_DOMAIN": "new.example.com", "DEPLOY_PUBLIC": "true"})
    assert path.read_text(encoding="utf-8") == (
        "# NOTE_CUE_DOMAIN=comment\nOTHER='a b' # note\nNOTE_CUE_DOMAIN=new.example.com\n\nLAST=1\nDEPLOY_PUBLIC=true\n"
    )
    assert path.stat().st_mode & 0o777 == 0o600
    assert read_env_value(path, "NOTE_CUE_DOMAIN") == "new.example.com"
    assert read_env_value(path, "MISSING") == ""


@pytest.mark.parametrize("value", ["a\nB=1", "a b", "$(id)", '"', "#"])
def test_env_value_that_needs_escaping_is_refused(tmp_path: Path, value: str) -> None:
    path = tmp_path / ".env"
    path.write_text("A=1\n", encoding="utf-8")
    with pytest.raises(ValueError, match="不允许"):
        set_env_values(path, {"A": value})
    assert path.read_text(encoding="utf-8") == "A=1\n"


def test_missing_env_file(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        set_env_values(tmp_path / ".env", {"A": "1"})
