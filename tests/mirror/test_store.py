"""静态目录：完整存入、原子切换。"""

import os
from pathlib import Path

import pytest

from note_cue_mirror import store as store_module
from note_cue_mirror.errors import MirrorError
from note_cue_mirror.store import ReleaseStore
from note_cue_release.manifest import dump_manifest

from .conftest import make_manifest, release_files, version_of


def add(store: ReleaseStore, sequence: int) -> None:
    manifest = make_manifest(sequence)
    files = {"manifest.json": dump_manifest(manifest), "manifest.json.sig": b"signature", **release_files(sequence)}
    store.add(manifest, files)


@pytest.fixture
def store(tmp_path: Path) -> ReleaseStore:
    """空的静态目录。"""
    return ReleaseStore(tmp_path)


def test_empty_store(store: ReleaseStore) -> None:
    assert (store.list_manifests(), store.get_latest()) == ((), None)


def test_added_version_is_readable_by_everyone(tmp_path: Path, store: ReleaseStore) -> None:
    previous = os.umask(0o077)
    try:
        add(store, 1)
        store.set_latest(version_of(1))
    finally:
        os.umask(previous)
    directory = tmp_path / "download" / version_of(1)
    assert {path.name: path.stat().st_mode & 0o777 for path in directory.iterdir()} == dict.fromkeys(
        ("manifest.json", "manifest.json.sig", "bundle.tar.gz", "install.sh"), 0o644
    )
    for path in (directory, directory.parent, tmp_path / "latest"):
        assert path.stat().st_mode & 0o777 == 0o755
    assert (directory / "bundle.tar.gz").read_bytes() == release_files(1)["bundle.tar.gz"]


def test_manifests_are_listed_newest_first(tmp_path: Path, store: ReleaseStore) -> None:
    for sequence in (2, 10, 1):
        add(store, sequence)
    (tmp_path / "download" / "unrelated").mkdir()
    assert [manifest.sequence for manifest in store.list_manifests()] == [10, 2, 1]


def test_incomplete_files_are_refused(tmp_path: Path, store: ReleaseStore) -> None:
    with pytest.raises(ValueError, match="不一致"):
        store.add(make_manifest(1), release_files(1))
    assert list(tmp_path.iterdir()) == []


def test_interrupted_write_leaves_nothing(tmp_path: Path, store: ReleaseStore, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(path: Path, content: bytes) -> None:
        path.write_bytes(content[:1])
        raise OSError("磁盘已满")

    monkeypatch.setattr(store_module, "_write_file", fail)
    with pytest.raises(OSError, match="磁盘已满"):
        add(store, 1)
    assert list((tmp_path / "download").iterdir()) == []


def test_existing_version_is_not_overwritten(tmp_path: Path, store: ReleaseStore) -> None:
    add(store, 1)
    with pytest.raises(OSError):
        add(store, 1)
    assert [path.name for path in (tmp_path / "download").iterdir()] == [version_of(1)]


def test_leftovers_of_a_killed_run_are_removed(tmp_path: Path, store: ReleaseStore) -> None:
    leftover = tmp_path / "download" / ".incoming-abc"
    leftover.mkdir(parents=True)
    (leftover / "bundle.tar.gz").write_bytes(b"half")
    assert store.list_manifests() == ()
    add(store, 1)
    assert not leftover.exists()


def test_latest_is_a_relative_link(tmp_path: Path, store: ReleaseStore) -> None:
    add(store, 1)
    add(store, 2)
    for sequence in (1, 2, 1):
        store.set_latest(version_of(sequence))
        assert store.get_latest() == version_of(sequence)
    link = tmp_path / "latest" / "download"
    assert os.readlink(link) == f"../download/{version_of(1)}"
    assert (link / "bundle.tar.gz").read_bytes() == release_files(1)["bundle.tar.gz"]


def test_latest_is_replaced_atomically(tmp_path: Path, store: ReleaseStore, monkeypatch: pytest.MonkeyPatch) -> None:
    """改名之前旧的指向一直有效；改名失败时也不变。"""
    add(store, 1)
    add(store, 2)
    store.set_latest(version_of(1))
    link = tmp_path / "latest" / "download"

    def fail(source: Path, target: Path) -> None:
        assert (source.is_symlink(), target) == (True, link)
        assert os.readlink(link) == f"../download/{version_of(1)}"
        raise OSError("改名失败")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", fail)
        with pytest.raises(OSError, match="改名失败"):
            store.set_latest(version_of(2))
    assert store.get_latest() == version_of(1)
    store.set_latest(version_of(2))
    assert [path.name for path in link.parent.iterdir()] == ["download"]


@pytest.mark.parametrize("version", ["v9.9.9", "../download", ""])
def test_latest_must_be_a_stored_version(store: ReleaseStore, version: str) -> None:
    add(store, 1)
    with pytest.raises(MirrorError):
        store.set_latest(version)
    assert store.get_latest() is None


@pytest.mark.parametrize("target", ["/etc", "../../download/v1.1.0", "../download/other"])
def test_unexpected_latest_link_is_reported(tmp_path: Path, store: ReleaseStore, target: str) -> None:
    (tmp_path / "latest").mkdir()
    (tmp_path / "latest" / "download").symlink_to(target)
    with pytest.raises(MirrorError):
        store.get_latest()


@pytest.mark.parametrize("content", [b"{}", None, dump_manifest(make_manifest(2))], ids=["broken", "missing", "other"])
def test_damaged_version_is_reported(tmp_path: Path, store: ReleaseStore, content: bytes) -> None:
    add(store, 1)
    path = tmp_path / "download" / version_of(1) / "manifest.json"
    path.unlink()
    if content is not None:
        path.write_bytes(content)
    with pytest.raises(MirrorError, match="v1.1.0"):
        store.list_manifests()
