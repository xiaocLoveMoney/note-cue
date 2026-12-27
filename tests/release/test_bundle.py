"""解包：恶意与损坏的包一律拒绝，且不留下任何内容。"""

import gzip
import io
import tarfile
from collections.abc import Callable
from pathlib import Path

import pytest

from note_cue_release import bundle
from note_cue_release.bundle import extract_bundle
from note_cue_release.errors import BundleError


def member(name: str, content: bytes = b"x", kind: bytes = tarfile.REGTYPE, **fields: object) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.type = kind
    info.size = len(content) if kind == tarfile.REGTYPE else 0
    for key, value in fields.items():
        setattr(info, key, value)
    return info


def write_bundle(path: Path, *members: tarfile.TarInfo, tar_format: int = tarfile.PAX_FORMAT) -> Path:
    with tarfile.open(path, "w:gz", format=tar_format) as archive:
        for info in members:
            archive.addfile(info, io.BytesIO(b"x" * info.size))
    return path


@pytest.fixture
def refuse(tmp_path: Path) -> Callable[[Path], None]:
    """确认解包被拒绝，目标目录与外面都没有留下东西。"""

    def check(path: Path) -> None:
        root = tmp_path / "root"
        root.mkdir()
        with pytest.raises(BundleError):
            extract_bundle(path, root / "target")
        assert list(root.iterdir()) == []

    return check


def test_files_and_directories_are_extracted(tmp_path: Path) -> None:
    path = write_bundle(
        tmp_path / "bundle",
        member("./", kind=tarfile.DIRTYPE),
        member("deploy", kind=tarfile.DIRTYPE, mode=0o700),
        member("deploy/deploy.sh", b"abc", mode=0o4777),
        member("deploy/nested/deeper/file", mode=0o600, uid=12345),
        member("./compose.yaml", b"", mode=0o666),
    )
    target = tmp_path / "target"
    extract_bundle(path, target)
    modes = {str(item.relative_to(target)): item.stat().st_mode & 0o7777 for item in target.rglob("*")}
    assert modes == {
        "deploy": 0o755,
        "deploy/deploy.sh": 0o755,
        "deploy/nested": 0o755,
        "deploy/nested/deeper": 0o755,
        "deploy/nested/deeper/file": 0o644,
        "compose.yaml": 0o644,
    }
    assert (target / "deploy/deploy.sh").read_bytes() == b"xxx"


@pytest.mark.parametrize(
    "name", ["/etc/passwd", "../outside", "a/../../outside", "a/..", "a\\b", "a\nb", "a\x7fb", "b" * 300, "."]
)
def test_unsafe_path_is_refused(tmp_path: Path, refuse: Callable[[Path], None], name: str) -> None:
    refuse(write_bundle(tmp_path / "bundle", member("good"), member(name)))


@pytest.mark.parametrize(
    "kind",
    [tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.CHRTYPE, tarfile.BLKTYPE, tarfile.FIFOTYPE, tarfile.CONTTYPE, b"Z"],
)
def test_special_member_is_refused(tmp_path: Path, refuse: Callable[[Path], None], kind: bytes) -> None:
    refuse(write_bundle(tmp_path / "bundle", member("good"), member("bad", kind=kind, linkname="/etc/passwd")))


def test_sparse_file_is_refused(tmp_path: Path, refuse: Callable[[Path], None]) -> None:
    sparse = member("sparse", b"", pax_headers={"GNU.sparse.map": "0,0", "GNU.sparse.size": "999999999999"})
    refuse(write_bundle(tmp_path / "bundle", sparse))


@pytest.mark.parametrize(
    "names", [("a", "a"), ("a", "./a"), ("a", "a/b"), ("a/b", "a")], ids=["same", "dot", "file-as-parent", "parent"]
)
def test_conflicting_members_are_refused(
    tmp_path: Path, refuse: Callable[[Path], None], names: tuple[str, str]
) -> None:
    refuse(write_bundle(tmp_path / "bundle", *(member(name) for name in names)))


def test_member_count_is_limited(
    tmp_path: Path, refuse: Callable[[Path], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bundle, "MAX_BUNDLE_MEMBERS", 3)
    extract_bundle(write_bundle(tmp_path / "ok", *(member(str(i)) for i in range(3))), tmp_path / "target")
    refuse(write_bundle(tmp_path / "bundle", *(member(str(i)) for i in range(4))))


def test_unpacked_size_is_limited(
    tmp_path: Path, refuse: Callable[[Path], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bundle, "MAX_UNPACKED_BYTES", 1000)
    extract_bundle(write_bundle(tmp_path / "ok", member("a", b"x" * 1000)), tmp_path / "target")
    refuse(write_bundle(tmp_path / "bundle", member("a", b"x" * 600), member("b", b"x" * 401)))


def test_declared_size_is_checked_before_reading(tmp_path: Path, refuse: Callable[[Path], None]) -> None:
    info = member("huge")
    info.size = 10**12
    path = tmp_path / "bundle"
    path.write_bytes(gzip.compress(info.tobuf(tarfile.GNU_FORMAT)))
    refuse(path)


def test_huge_extension_header_is_refused(tmp_path: Path, refuse: Callable[[Path], None]) -> None:
    """扩展头不算成员大小，却会整段读进内存。"""
    refuse(write_bundle(tmp_path / "bundle", member("a", pax_headers={"comment": "x" * (80 * 1024 * 1024)})))


@pytest.mark.parametrize("keep", [0, 1, 40, -1, -9], ids=str)
def test_truncated_bundle_is_refused(tmp_path: Path, refuse: Callable[[Path], None], keep: int) -> None:
    path = write_bundle(tmp_path / "bundle", member("a", b"x" * 5000), member("b"))
    path.write_bytes(path.read_bytes()[:keep])
    refuse(path)


@pytest.mark.parametrize("content", [b"not gzip", gzip.compress(b"not tar" * 200), gzip.compress(b"")])
def test_garbage_is_refused(tmp_path: Path, refuse: Callable[[Path], None], content: bytes) -> None:
    path = tmp_path / "bundle"
    path.write_bytes(content)
    refuse(path)


def test_existing_target_is_left_alone(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.mkdir()
    (target / "keep").write_text("keep", encoding="utf-8")
    with pytest.raises(FileExistsError):
        extract_bundle(write_bundle(tmp_path / "bundle", member("a")), target)
    assert [item.name for item in target.iterdir()] == ["keep"]
