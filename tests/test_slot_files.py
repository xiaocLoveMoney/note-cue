"""槽位数据目录清理：必须删除与必须保留的路径（``llbot-instances.md`` §11.2），以及不影响目录外文件的路径安全。"""

import os
import shutil
import traceback
from pathlib import Path

import pytest

from note_cue.manager import slot_files
from note_cue.manager.slot_files import SlotFilesError, WipeReport, has_user_data, webui_password_file, wipe_user_data

NT_PLUGIN = "plugin-data/@luckylillia-dev+plugin-nt-protocol"
FAKE_UIN = "10001"
MUST_DELETE = (
    "instances/default/plugins.json",
    "instances/default/database.db",
    "instances/default/plugin-data/bots/ntqq/state.json",
    f"{NT_PLUGIN}/auth_token.txt",
    f"{NT_PLUGIN}/machine_guid.bin",
    f"{NT_PLUGIN}/machine_guid.bin.bad-1",
    f"{NT_PLUGIN}/linux_device.json",
    f"{NT_PLUGIN}/watch_device.json",
    f"{NT_PLUGIN}/windows-devices/device.json",
    f"{NT_PLUGIN}/qq-session-{FAKE_UIN}.json",
    f"{NT_PLUGIN}/qq-session-{FAKE_UIN}-linux.json",
    f"{NT_PLUGIN}/database/{FAKE_UIN}.v3.db",
    f"{NT_PLUGIN}/database/{FAKE_UIN}.v3.db-wal",
    f"{NT_PLUGIN}/packets/1.bin",
    "plugin-data/another-plugin/state.json",
    "plugin-data/loose-file",
    "temp/image.jpg",
    "temp/nested/voice.amr",
    "logs/llbot-2026-12-21.log",
    "logs/llbot-2026-12-22.log",
)
MUST_KEEP = (
    "webui_token.txt",
    "manager.json",
    "state/manager.json",
    "state/instances/default.json",
    "plugins/installed/package.json",
    "logs/other.log",
)
ACCESS_LOG = "logs/webui_access.log"
CONTENT = "content"
EXPECTED_REMOVED = 8
"""instances 下 1 个、plugin-data 下 3 个、temp 下 2 个、实例日志 2 个。"""


@pytest.fixture
def data_root(tmp_path: Path) -> Path:
    root = tmp_path / "llbot-slots"
    root.mkdir()
    return root


@pytest.fixture
def slot_dir(data_root: Path) -> Path:
    """带有上一个占用者全部文件的槽位数据目录。"""
    slot = data_root / "1"
    for relative in (*MUST_DELETE, *MUST_KEEP, ACCESS_LOG):
        _write(slot / relative)
    return slot


@pytest.fixture
def outside(tmp_path: Path) -> Path:
    """数据目录之外的目录，里面的文件在任何情况下都不能变。"""
    directory = tmp_path / "outside"
    for name in ("precious.txt", "llbot-outside.log", "webui_access.log", "nested/deep.txt"):
        _write(directory / name)
    return directory


def _write(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(CONTENT, encoding="utf-8")


def _snapshot(directory: Path) -> dict[str, str]:
    return {
        str(path.relative_to(directory)): path.read_text(encoding="utf-8")
        for path in directory.rglob("*")
        if path.is_file()
    }


def _replace_with_link(path: Path, target: Path) -> None:
    path.rename(path.with_name(f"{path.name}-moved"))
    path.symlink_to(target)


def test_password_file_is_in_data_dir_root(tmp_path: Path) -> None:
    assert webui_password_file(tmp_path) == tmp_path / "webui_token.txt"


def test_wipe_deletes_every_user_path(slot_dir: Path, data_root: Path) -> None:
    report = wipe_user_data(slot_dir, data_root=data_root)
    assert [relative for relative in MUST_DELETE if (slot_dir / relative).exists()] == []
    assert list((slot_dir / "plugin-data").iterdir()) == []
    assert list((slot_dir / "temp").iterdir()) == []
    assert (slot_dir / ACCESS_LOG).read_text(encoding="utf-8") == ""
    assert report == WipeReport(removed=EXPECTED_REMOVED, truncated=1)


@pytest.mark.parametrize("relative", MUST_KEEP)
def test_wipe_keeps_slot_path(slot_dir: Path, data_root: Path, relative: str) -> None:
    wipe_user_data(slot_dir, data_root=data_root)
    assert (slot_dir / relative).read_text(encoding="utf-8") == CONTENT


def test_user_data_is_detected_until_wiped(slot_dir: Path, data_root: Path, tmp_path: Path) -> None:
    assert has_user_data(slot_dir, data_root=data_root)
    wipe_user_data(slot_dir, data_root=data_root)
    assert not has_user_data(slot_dir, data_root=data_root)
    # 空目录与实例自己的日志不算
    (slot_dir / NT_PLUGIN / "database").mkdir(parents=True)
    (slot_dir / "logs" / "llbot-new.log").write_text(CONTENT, encoding="utf-8")
    assert not has_user_data(slot_dir, data_root=data_root)
    (slot_dir / NT_PLUGIN / "database" / f"{FAKE_UIN}.v3.db").symlink_to(tmp_path)
    assert has_user_data(slot_dir, data_root=data_root)


def test_user_data_check_refuses_other_dirs(data_root: Path, outside: Path) -> None:
    assert not has_user_data(data_root / "missing", data_root=data_root)
    for data_dir in (outside, data_root):
        with pytest.raises(SlotFilesError):
            has_user_data(data_dir, data_root=data_root)


def test_wipe_is_repeatable_and_accepts_fresh_dir(slot_dir: Path, data_root: Path) -> None:
    wipe_user_data(slot_dir, data_root=data_root)
    assert wipe_user_data(slot_dir, data_root=data_root).removed == 0
    fresh = data_root / "2"
    fresh.mkdir()
    assert wipe_user_data(fresh, data_root=data_root) == WipeReport(removed=0, truncated=0)


def test_wipe_accepts_relative_paths(slot_dir: Path, data_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(data_root.parent)
    root = Path(data_root.name)
    assert wipe_user_data(root / slot_dir.name, data_root=root).removed == EXPECTED_REMOVED


def test_wipe_leaves_other_slots_alone(slot_dir: Path, data_root: Path) -> None:
    neighbour = data_root / "2" / "plugin-data" / "auth_token.txt"
    _write(neighbour)
    wipe_user_data(slot_dir, data_root=data_root)
    assert neighbour.read_text(encoding="utf-8") == CONTENT


# ---- 链接 ----


@pytest.mark.parametrize("parent", ["instances", "plugin-data", NT_PLUGIN, "temp"])
def test_symlinks_inside_are_removed_without_following(
    slot_dir: Path, data_root: Path, outside: Path, parent: str
) -> None:
    before = _snapshot(outside)
    (slot_dir / parent / "dir-link").symlink_to(outside)
    (slot_dir / parent / "file-link").symlink_to(outside / "precious.txt")
    (slot_dir / parent / "relative-link").symlink_to(Path("../" * 8) / str(outside).lstrip("/"))
    (slot_dir / parent / "dangling-link").symlink_to(outside / "missing")
    wipe_user_data(slot_dir, data_root=data_root)
    assert list((slot_dir / parent.split("/")[0]).iterdir()) == []
    assert _snapshot(outside) == before


@pytest.mark.parametrize("name", ["instances", "plugin-data", "temp", "logs"])
def test_top_level_symlink_only_loses_the_link(slot_dir: Path, data_root: Path, outside: Path, name: str) -> None:
    before = _snapshot(outside)
    shutil.rmtree(slot_dir / name)
    (slot_dir / name).symlink_to(outside)
    wipe_user_data(slot_dir, data_root=data_root)
    assert not (slot_dir / name).is_symlink()
    assert _snapshot(outside) == before


def test_symlink_to_kept_dir_does_not_delete_it(slot_dir: Path, data_root: Path) -> None:
    (slot_dir / "plugin-data" / "state-link").symlink_to(slot_dir / "state")
    wipe_user_data(slot_dir, data_root=data_root)
    assert (slot_dir / "state" / "manager.json").read_text(encoding="utf-8") == CONTENT


def test_log_symlinks_do_not_touch_targets(slot_dir: Path, data_root: Path, outside: Path) -> None:
    before = _snapshot(outside)
    (slot_dir / ACCESS_LOG).unlink()
    (slot_dir / ACCESS_LOG).symlink_to(outside / "webui_access.log")
    (slot_dir / "logs" / "llbot-link.log").symlink_to(outside / "llbot-outside.log")
    report = wipe_user_data(slot_dir, data_root=data_root)
    assert report.truncated == 0
    assert not (slot_dir / ACCESS_LOG).is_symlink()
    assert not (slot_dir / "logs" / "llbot-link.log").is_symlink()
    assert _snapshot(outside) == before


def test_hard_links_do_not_change_outside_content(slot_dir: Path, data_root: Path, outside: Path) -> None:
    before = _snapshot(outside)
    (slot_dir / ACCESS_LOG).unlink()
    # 访问日志是「清空」而不是删除：硬链接的内容与目录外共享，清空会毁掉外面的文件
    os.link(outside / "webui_access.log", slot_dir / ACCESS_LOG)
    os.link(outside / "precious.txt", slot_dir / NT_PLUGIN / "hard-link")
    os.link(outside / "llbot-outside.log", slot_dir / "logs" / "llbot-hard.log")
    report = wipe_user_data(slot_dir, data_root=data_root)
    assert report.truncated == 0
    assert not (slot_dir / ACCESS_LOG).exists()
    assert _snapshot(outside) == before


def test_fifo_does_not_block(slot_dir: Path, data_root: Path) -> None:
    (slot_dir / ACCESS_LOG).unlink()
    os.mkfifo(slot_dir / ACCESS_LOG)
    os.mkfifo(slot_dir / "temp" / "pipe")
    wipe_user_data(slot_dir, data_root=data_root)
    assert not (slot_dir / ACCESS_LOG).exists()
    assert not (slot_dir / "temp" / "pipe").exists()


# ---- 清理过程中被替换 ----


def test_top_dir_swapped_while_wiping(
    slot_dir: Path, data_root: Path, outside: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``plugin-data`` 打开之后被换成指向目录外的链接：继续删的是原目录。"""
    before = _snapshot(outside)
    original = os.scandir
    swapped: list[bool] = []

    def scandir(target):
        if not swapped:
            swapped.append(True)
            _replace_with_link(slot_dir / "plugin-data", outside)
        return original(target)

    monkeypatch.setattr(os, "scandir", scandir)
    wipe_user_data(slot_dir, data_root=data_root)
    assert swapped
    assert list((slot_dir / "plugin-data-moved").iterdir()) == []
    assert _snapshot(outside) == before


@pytest.mark.parametrize(
    ("name", "path"),
    [(Path(NT_PLUGIN).name, NT_PLUGIN), ("windows-devices", f"{NT_PLUGIN}/windows-devices")],
)
def test_nested_dir_swapped_before_open(
    slot_dir: Path, data_root: Path, outside: Path, monkeypatch: pytest.MonkeyPatch, name: str, path: str
) -> None:
    """检查之后、打开之前被换成链接：报错停下，目录外的文件完好；再次清理可以成功。"""
    before = _snapshot(outside)
    original = os.open
    swapped: list[bool] = []

    def swapping_open(target, flags, *args, **kwargs):
        if target == name and not swapped:
            swapped.append(True)
            _replace_with_link(slot_dir / path, outside)
        return original(target, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", swapping_open)
    with pytest.raises(SlotFilesError, match="plugin-data"):
        wipe_user_data(slot_dir, data_root=data_root)
    assert swapped
    assert _snapshot(outside) == before
    wipe_user_data(slot_dir, data_root=data_root)
    assert list((slot_dir / "plugin-data").iterdir()) == []
    assert _snapshot(outside) == before


@pytest.mark.parametrize("is_hard_link", [True, False])
def test_access_log_swapped_before_open(
    slot_dir: Path, data_root: Path, outside: Path, monkeypatch: pytest.MonkeyPatch, is_hard_link: bool
) -> None:
    before = _snapshot(outside)
    original = os.open
    log = slot_dir / ACCESS_LOG

    def swapping_open(target, flags, *args, **kwargs):
        if target == log.name:
            log.unlink()
            if is_hard_link:
                os.link(outside / log.name, log)
            else:
                log.symlink_to(outside / log.name)
        return original(target, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", swapping_open)
    with pytest.raises(SlotFilesError, match="logs"):
        wipe_user_data(slot_dir, data_root=data_root)
    assert _snapshot(outside) == before


def test_slot_dir_swapped_after_check(
    slot_dir: Path, data_root: Path, outside: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(outside / "plugin-data" / "auth_token.txt")
    before = _snapshot(outside)
    original = slot_files._check_inside_root

    def check_then_swap(data_dir: Path, root: Path) -> None:
        original(data_dir, root)
        _replace_with_link(slot_dir, outside)

    monkeypatch.setattr(slot_files, "_check_inside_root", check_then_swap)
    with pytest.raises(SlotFilesError):
        wipe_user_data(slot_dir, data_root=data_root)
    assert _snapshot(outside) == before


# ---- 目录越界 ----


def test_dir_outside_root_is_rejected(data_root: Path, outside: Path) -> None:
    _write(outside / "plugin-data" / "auth_token.txt")
    before = _snapshot(outside)
    candidates = (
        outside,
        data_root / ".." / "outside",
        data_root / "1" / ".." / ".." / "outside",
        data_root,
        data_root.parent,
        Path(""),
        Path("/"),
    )
    for candidate in candidates:
        with pytest.raises(SlotFilesError):
            wipe_user_data(candidate, data_root=data_root)
    assert _snapshot(outside) == before


def test_dir_nested_below_a_slot_is_rejected(slot_dir: Path, data_root: Path) -> None:
    with pytest.raises(SlotFilesError):
        wipe_user_data(slot_dir / "state", data_root=data_root)


def test_symlinked_slot_dir_is_rejected(slot_dir: Path, data_root: Path, outside: Path) -> None:
    _write(outside / "plugin-data" / "auth_token.txt")
    for number, target in (("8", outside), ("9", slot_dir)):
        (data_root / number).symlink_to(target)
        before = _snapshot(target)
        with pytest.raises(SlotFilesError):
            wipe_user_data(data_root / number, data_root=data_root)
        assert _snapshot(target) == before


def test_missing_slot_dir_is_an_error(data_root: Path) -> None:
    with pytest.raises(SlotFilesError):
        wipe_user_data(data_root / "7", data_root=data_root)


def test_symlinked_data_root_is_allowed(slot_dir: Path, data_root: Path, tmp_path: Path) -> None:
    alias = tmp_path / "alias"
    alias.symlink_to(data_root)
    assert wipe_user_data(alias / slot_dir.name, data_root=alias).removed == EXPECTED_REMOVED


# ---- 失败 ----


def test_delete_failure_is_raised_without_file_names(
    slot_dir: Path, data_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = os.unlink
    session_file = f"qq-session-{FAKE_UIN}.json"

    def failing_unlink(target, *args, **kwargs):
        if target == session_file:
            raise PermissionError(13, "Permission denied", session_file)
        return original(target, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", failing_unlink)
    with pytest.raises(SlotFilesError, match=r"plugin-data.*Permission denied") as caught:
        wipe_user_data(slot_dir, data_root=data_root)
    # 文件名里有 QQ 号，异常信息与会进日志的堆栈里都不能出现
    assert FAKE_UIN not in "".join(traceback.format_exception(caught.value))
    assert (slot_dir / NT_PLUGIN / session_file).exists()


def test_refuses_without_symlink_safe_rmtree(slot_dir: Path, data_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil.rmtree, "avoids_symlink_attacks", False)
    before = _snapshot(slot_dir)
    with pytest.raises(SlotFilesError):
        wipe_user_data(slot_dir, data_root=data_root)
    assert _snapshot(slot_dir) == before
