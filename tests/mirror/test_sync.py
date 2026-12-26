"""一次同步的完整过程：验签、存文件、复制镜像、切换、删除。"""

import fcntl
import logging
from collections import namedtuple
from collections.abc import Callable
from dataclasses import replace

import pytest

from note_cue_mirror import cli, sync
from note_cue_mirror.consts import BYTES_PER_GB, EXIT_BUSY, EXIT_FAILED, EXIT_OK, EXIT_USAGE
from note_cue_mirror.errors import BusyError, MirrorError, UpstreamError
from note_cue_release.errors import FetchError, SignatureError, SignatureToolError

from .conftest import API_URL, RELEASES_URL, Mirror, SigningKey, image_keys, version_of

FIRST_PAGE = f"{API_URL}?per_page=100&page=1"
MANIFEST_NAMES = ("manifest.json", "manifest.json.sig")
DiskUsage = namedtuple("DiskUsage", "total used free")


def publish(mirror: Mirror, *sequences: int) -> None:
    for sequence in sequences:
        mirror.upstream.publish(sequence)


def versions(*sequences: int) -> set[str]:
    return {version_of(sequence) for sequence in sequences}


# ---------- 没有可同步的内容 ----------


def test_placeholder_key_does_nothing(mirror: Mirror) -> None:
    publish(mirror, 1)
    mirror.config.allowed_signers_path.write_text("# 占位\n", encoding="utf-8")
    assert mirror.sync().is_successful
    assert (mirror.upstream.requests, mirror.stored) == ([], set())
    assert list(mirror.config.releases_dir.iterdir()) == []


def test_no_formal_versions_does_nothing(mirror: Mirror) -> None:
    mirror.upstream.releases = [{"tag_name": "v1.0.0-rc.1", "draft": False, "prerelease": True}]
    assert mirror.sync().is_successful
    assert mirror.upstream.requests == [FIRST_PAGE]
    assert list(mirror.config.releases_dir.iterdir()) == []


def test_failed_listing_is_a_failure(mirror: Mirror) -> None:
    publish(mirror, 1)
    mirror.upstream.failing_urls = {FIRST_PAGE}
    with pytest.raises(UpstreamError):
        mirror.sync()
    assert mirror.stored == set()


# ---------- 正常同步 ----------


def test_first_sync_mirrors_everything_needed(mirror: Mirror) -> None:
    publish(mirror, 1, 2, 3, 4, 5, 6)
    report = mirror.sync()
    assert report.is_successful
    assert report.latest_version == version_of(6)
    assert mirror.stored == versions(1, 2, 3, 4, 5, 6)
    assert mirror.registry.images == image_keys(6, 5, 4, 3)
    assert mirror.latest == version_of(6)
    assert not mirror.is_gc_requested
    directory = mirror.config.releases_dir / "download" / version_of(6)
    for path in directory.iterdir():
        assert path.read_bytes() == mirror.upstream.files[mirror.upstream.url(6, path.name)]


def test_second_sync_only_checks(mirror: Mirror) -> None:
    publish(mirror, 1, 2)
    mirror.sync()
    mirror.upstream.requests.clear()
    mirror.registry.copied.clear()
    report = mirror.sync()
    assert report.is_successful
    assert (report.added_versions, mirror.registry.copied) == ([], [])
    assert mirror.upstream.requests == [FIRST_PAGE, *(f"{RELEASES_URL}/latest/download/{n}" for n in MANIFEST_NAMES)]


def test_new_version_replaces_the_oldest_resident(mirror: Mirror) -> None:
    publish(mirror, 1, 2, 3, 4)
    mirror.sync()
    publish(mirror, 5)
    report = mirror.sync()
    assert report.is_successful
    assert mirror.registry.images == image_keys(5, 4, 3, 2)
    assert set(report.removed_images) == image_keys(1) - image_keys(2), "共用的镜像不能删"
    assert mirror.latest == version_of(5)
    assert mirror.stored == versions(1, 2, 3, 4, 5), "旧版本的文件保留"
    assert mirror.is_gc_requested


def test_zero_history_keeps_only_the_latest(mirror: Mirror) -> None:
    mirror.config = replace(mirror.config, history_versions=0)
    publish(mirror, 1, 2)
    assert mirror.sync().is_successful
    assert mirror.registry.images == image_keys(2)


def test_withdrawn_latest_version_is_followed(mirror: Mirror) -> None:
    publish(mirror, 1, 2, 3)
    mirror.sync()
    mirror.upstream.withdraw(3)
    mirror.upstream.set_latest(2)
    assert mirror.sync().is_successful
    assert mirror.latest == version_of(2)
    assert mirror.registry.images == image_keys(2, 1)


def test_withdrawn_history_version_is_not_resident(mirror: Mirror) -> None:
    publish(mirror, 1, 2, 3, 4, 5)
    mirror.sync()
    mirror.upstream.withdraw(4)
    assert mirror.sync().is_successful
    assert mirror.registry.images == image_keys(5, 3, 2, 1)


def test_latest_missing_from_the_list_is_still_mirrored(mirror: Mirror) -> None:
    """两次请求之间刚发布了新版本。"""
    publish(mirror, 1, 2)
    mirror.upstream.withdraw(2)
    assert mirror.sync().is_successful
    assert mirror.latest == version_of(2)
    assert mirror.registry.images == image_keys(2, 1)


# ---------- 内容不对 ----------


def test_latest_with_a_bad_signature_fails_the_run(mirror: Mirror, other_key: SigningKey) -> None:
    publish(mirror, 1)
    mirror.upstream.publish(2, key=other_key)
    with pytest.raises(SignatureError):
        mirror.sync()
    assert (mirror.stored, mirror.latest) == (set(), None)


def test_changed_latest_manifest_fails_the_run(mirror: Mirror) -> None:
    publish(mirror, 1)
    mirror.upstream.files[f"{RELEASES_URL}/latest/download/manifest.json"] += b" "
    with pytest.raises(SignatureError):
        mirror.sync()
    assert mirror.stored == set()


def test_old_version_with_another_key_is_skipped(
    mirror: Mirror, other_key: SigningKey, caplog: pytest.LogCaptureFixture
) -> None:
    mirror.upstream.publish(1, key=other_key)
    publish(mirror, 2, 3)
    with caplog.at_level(logging.WARNING):
        report = mirror.sync()
    assert report.is_successful
    assert report.skipped_versions == [version_of(1)]
    assert version_of(1) in caplog.text
    assert mirror.stored == versions(2, 3)
    assert mirror.latest == version_of(3)


def test_stored_version_survives_a_key_change(mirror: Mirror, other_key: SigningKey) -> None:
    publish(mirror, 1)
    mirror.sync()
    mirror.config.allowed_signers_path.write_text(other_key.allowed_line, encoding="utf-8")
    mirror.upstream.publish(2, key=other_key)
    report = mirror.sync()
    assert (report.is_successful, report.skipped_versions) == (True, [])
    assert mirror.registry.images == image_keys(2, 1)


def test_unusable_verification_tool_is_a_failure(mirror: Mirror, monkeypatch: pytest.MonkeyPatch) -> None:
    """没有得出结论不等于「旧密钥签的」，不能跳过了事。"""
    publish(mirror, 1, 2)
    original = sync.fetch_verified_manifest

    def verify(files_url: str, *arguments: object) -> object:
        if files_url.endswith(version_of(1)):
            raise SignatureToolError("超时")
        return original(files_url, *arguments)

    monkeypatch.setattr(sync, "fetch_verified_manifest", verify)
    report = mirror.sync()
    assert (len(report.failures), report.skipped_versions) == (1, [])


def test_version_must_match_the_directory(mirror: Mirror) -> None:
    publish(mirror, 1, 2, 3)
    for name in (*MANIFEST_NAMES, "bundle.tar.gz", "install.sh"):
        mirror.upstream.files[mirror.upstream.url(1, name)] = mirror.upstream.files[mirror.upstream.url(2, name)]
    report = mirror.sync()
    assert len(report.failures) == 1
    assert mirror.stored == versions(2, 3)


@pytest.mark.parametrize("name", ["bundle.tar.gz", "install.sh"])
@pytest.mark.parametrize("change", [lambda content: content[:-1], lambda content: content[:-1] + b"?"])
def test_changed_file_is_never_stored(mirror: Mirror, name: str, change: Callable[[bytes], bytes]) -> None:
    publish(mirror, 1, 2)
    url = mirror.upstream.url(2, name)
    mirror.upstream.files[url] = change(mirror.upstream.files[url])
    report = mirror.sync()
    assert len(report.failures) == 1
    assert mirror.stored == versions(1)
    assert mirror.latest is None


def test_failed_download_leaves_nothing_and_others_continue(mirror: Mirror) -> None:
    publish(mirror, 1, 2, 3)
    mirror.upstream.failing_urls = {mirror.upstream.url(2, "install.sh")}
    report = mirror.sync()
    assert len(report.failures) == 1
    assert mirror.stored == versions(1, 3)
    assert mirror.registry.images == image_keys(3, 1)
    assert mirror.latest == version_of(3)


def test_republished_version_is_refused(mirror: Mirror) -> None:
    publish(mirror, 1)
    mirror.sync()
    mirror.upstream.publish(1, notes="另一份内容")
    with pytest.raises(MirrorError, match="发布两次"):
        mirror.sync()


# ---------- 镜像 ----------


def test_latest_switches_only_after_all_its_images_are_ready(mirror: Mirror) -> None:
    publish(mirror, 1)
    mirror.sync()
    publish(mirror, 2)
    seen: list[str | None] = []
    mirror.registry.on_copy = lambda: seen.append(mirror.latest)
    mirror.registry.uncopyable = {min(image_keys(2) - image_keys(1))}
    assert not mirror.sync().is_successful
    assert mirror.latest == version_of(1)
    mirror.registry.uncopyable = set()
    assert mirror.sync().is_successful
    assert mirror.latest == version_of(2)
    assert set(seen) == {version_of(1)}


def test_missing_history_image_does_not_block_the_latest(mirror: Mirror) -> None:
    publish(mirror, 1, 2)
    mirror.registry.uncopyable = {min(image_keys(1) - image_keys(2))}
    report = mirror.sync()
    assert len(report.failures) == 1
    assert mirror.latest == version_of(2)
    assert mirror.registry.images == image_keys(1, 2) - mirror.registry.uncopyable


def test_copy_without_effect_is_a_failure(mirror: Mirror, monkeypatch: pytest.MonkeyPatch) -> None:
    publish(mirror, 1)
    monkeypatch.setattr(mirror.registry, "copy", lambda name, digest: None)
    assert not mirror.sync().is_successful
    assert mirror.latest is None


def test_unreachable_registry_blocks_the_switch(mirror: Mirror) -> None:
    publish(mirror, 1)
    mirror.registry.is_down = True
    assert not mirror.sync().is_successful
    assert (mirror.stored, mirror.latest) == (versions(1), None)


def test_copying_stops_when_the_disk_is_nearly_full(mirror: Mirror, monkeypatch: pytest.MonkeyPatch) -> None:
    publish(mirror, 1)
    monkeypatch.setattr(sync.shutil, "disk_usage", lambda _: DiskUsage(0, 0, 5 * BYTES_PER_GB - 1))
    report = mirror.sync()
    assert len(report.failures) == 1, "只报一次，不按镜像重复"
    assert (mirror.registry.copied, mirror.latest) == ([], None)
    monkeypatch.setattr(sync.shutil, "disk_usage", lambda _: DiskUsage(0, 0, 5 * BYTES_PER_GB))
    assert mirror.sync().is_successful


@pytest.mark.parametrize("problem", ["file", "image"])
def test_nothing_is_deleted_after_any_failure(mirror: Mirror, problem: str) -> None:
    publish(mirror, 1, 2, 3, 4)
    mirror.sync()
    publish(mirror, 5, 6)
    if problem == "file":
        mirror.upstream.failing_urls = {mirror.upstream.url(5, "install.sh")}
    else:
        mirror.registry.uncopyable = {min(image_keys(5) - image_keys(4))}
    assert not mirror.sync().is_successful
    assert (mirror.registry.deleted, mirror.is_gc_requested) == ([], False)


def test_marker_is_written_before_deleting(mirror: Mirror) -> None:
    """删到一半被打断，已删的部分也要能被回收。"""
    publish(mirror, 1, 2, 3, 4)
    mirror.sync()
    publish(mirror, 5)
    seen: list[bool] = []
    mirror.registry.on_delete = lambda: seen.append(mirror.is_gc_requested)
    mirror.registry.undeletable = {min(image_keys(1) - image_keys(2))}
    report = mirror.sync()
    assert len(report.failures) == 1
    assert len(report.removed_images) == len(image_keys(1) - image_keys(2)) - 1
    assert seen
    assert all(seen)


def test_deleted_images_do_not_request_collection_again(mirror: Mirror) -> None:
    publish(mirror, 1, 2, 3, 4, 5)
    mirror.sync()
    assert not mirror.is_gc_requested, "从来没有复制过的镜像不用回收"


# ---------- 互斥与命令行 ----------


def test_concurrent_run_is_refused(mirror: Mirror) -> None:
    with open(mirror.config.lock_path, "rb") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX)
        with pytest.raises(BusyError):
            mirror.sync()
    assert mirror.sync().is_successful


def test_missing_lock_file_is_not_created(mirror: Mirror) -> None:
    mirror.config.lock_path.unlink()
    with pytest.raises(MirrorError, match="setup.sh"):
        mirror.sync()
    assert not mirror.config.lock_path.exists()


@pytest.fixture
def command(mirror: Mirror, monkeypatch: pytest.MonkeyPatch) -> Callable[..., int]:
    """用假的上游与仓库运行命令行。"""
    monkeypatch.setattr(cli, "load_config", lambda _: mirror.config)
    monkeypatch.setattr(cli, "run_sync", lambda _: mirror.sync())
    monkeypatch.setattr(cli, "ImageRegistry", lambda *_: mirror.registry)
    return lambda *arguments: cli.main(arguments)


def test_exit_codes(mirror: Mirror, command: Callable[..., int]) -> None:
    assert command("sync") == EXIT_OK, "没有任何版本"
    publish(mirror, 1)
    assert command("sync") == EXIT_OK
    with open(mirror.config.lock_path, "rb") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX)
        assert command("sync") == EXIT_BUSY
    mirror.registry.is_down = True
    assert command("sync") == EXIT_FAILED
    mirror.registry.is_down = False
    mirror.upstream.failing_urls = {FIRST_PAGE}
    assert command("sync") == EXIT_FAILED
    mirror.upstream.failing_urls = {f"{RELEASES_URL}/latest/download/manifest.json"}
    assert command("sync") == EXIT_FAILED


def test_missing_key_file_is_a_failure(mirror: Mirror, command: Callable[..., int]) -> None:
    mirror.config.allowed_signers_path.unlink()
    assert command("sync") == EXIT_FAILED


@pytest.mark.parametrize("arguments", [(), ("unknown",), ("sync", "extra")])
def test_usage_errors(command: Callable[..., int], arguments: tuple[str, ...]) -> None:
    assert command(*arguments) == EXIT_USAGE


def test_invalid_configuration_is_a_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MIRROR_CACHE_TTL", "24")
    assert cli.main(["status"]) == EXIT_FAILED


def test_status_only_looks_at_this_machine(
    mirror: Mirror, command: Callable[..., int], capsys: pytest.CaptureFixture[str]
) -> None:
    assert command("status") == EXIT_OK
    assert "还没有" in capsys.readouterr().out
    publish(mirror, 1, 2, 3, 4, 5)
    mirror.sync()
    mirror.registry.images.discard(min(image_keys(5) - image_keys(4)))
    mirror.upstream.requests.clear()
    assert command("status") == EXIT_OK
    output = capsys.readouterr().out
    assert "最新版本：v1.5.0" in output
    assert "v1.5.0（序号 5）：常驻，镜像 9/10" in output
    assert "v1.4.0（序号 4）：常驻，镜像 10/10" in output
    assert "v1.1.0（序号 1）：只有文件" in output
    assert "等待垃圾回收：否" in output
    assert mirror.upstream.requests == []
    mirror.registry.is_down = True
    assert command("status") == EXIT_FAILED


def test_fetch_errors_are_release_errors(mirror: Mirror) -> None:
    """最新版本取不到时整次失败，不会当成没有版本。"""
    publish(mirror, 1)
    mirror.upstream.failing_urls = {f"{RELEASES_URL}/latest/download/manifest.json.sig"}
    with pytest.raises(FetchError):
        mirror.sync()
