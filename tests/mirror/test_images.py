"""常驻仓库的查询、删除，以及用 skopeo 复制。"""

import socket
from pathlib import Path

import pytest

from note_cue_mirror import images
from note_cue_mirror.errors import ImageCopyError, RegistryError
from note_cue_mirror.images import ImageRegistry

from .conftest import RegistryServer, digest_of

NAME = "note-cue"
DIGEST = digest_of("image")
UPSTREAM = "ghcr.example.test/example"
PINNED = "127.0.0.1:5010/example"
MANIFEST_PATH = f"/v2/example/{NAME}/manifests/{DIGEST}"


@pytest.fixture
def registry(registry_server: RegistryServer) -> ImageRegistry:
    """连到本机假仓库的对象。"""
    return ImageRegistry(UPSTREAM, f"{registry_server.address}/example")


def install_skopeo(directory: Path, monkeypatch: pytest.MonkeyPatch, commands: str) -> None:
    program = directory / "skopeo"
    program.write_text(f"#!/bin/sh\n{commands}\n", encoding="utf-8")
    program.chmod(0o755)
    monkeypatch.setenv("PATH", f"{directory}:/usr/bin:/bin")


# ---------- 查询与删除 ----------


@pytest.mark.parametrize(("status", "expected"), [(200, True), (404, False)])
def test_presence_is_queried_by_digest(
    registry: ImageRegistry, registry_server: RegistryServer, status: int, expected: bool
) -> None:
    registry_server.status = status
    assert registry.has(NAME, DIGEST) is expected
    ((method, path, accept),) = registry_server.requests
    assert (method, path) == ("HEAD", MANIFEST_PATH)
    # 仓库对没有声明支持 OCI 格式的请求返回 404
    assert "application/vnd.oci.image.manifest.v1+json" in accept
    assert "application/vnd.docker.distribution.manifest.v2+json" in accept


@pytest.mark.parametrize("status", [202, 404])
def test_deleting_twice_is_fine(registry: ImageRegistry, registry_server: RegistryServer, status: int) -> None:
    registry_server.status = status
    registry.delete(NAME, DIGEST)
    assert registry_server.requests[0][:2] == ("DELETE", MANIFEST_PATH)


@pytest.mark.parametrize("status", [301, 307, 401, 405, 500, 503])
def test_other_statuses_are_errors(registry: ImageRegistry, registry_server: RegistryServer, status: int) -> None:
    registry_server.status = status
    with pytest.raises(RegistryError, match=str(status)):
        registry.has(NAME, DIGEST)
    with pytest.raises(RegistryError, match=str(status)):
        registry.delete(NAME, DIGEST)
    assert len(registry_server.requests) == 2, "不跟随跳转"


def test_proxy_settings_are_ignored(
    registry: ImageRegistry, registry_server: RegistryServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
    assert registry.has(NAME, DIGEST)


def test_unreachable_registry_is_an_error() -> None:
    with socket.socket() as reserved:
        # 只占用端口、不监听，连接必然被拒绝
        reserved.bind(("127.0.0.1", 0))
        registry = ImageRegistry(UPSTREAM, f"127.0.0.1:{reserved.getsockname()[1]}/example")
        with pytest.raises(RegistryError, match="连不上"):
            registry.has(NAME, DIGEST)
        with pytest.raises(RegistryError, match="连不上"):
            registry.delete(NAME, DIGEST)


@pytest.mark.parametrize(
    ("name", "digest"),
    [("other", DIGEST), ("../note-cue", DIGEST), (NAME, "latest"), (NAME, "sha256:abc"), (NAME, f"{DIGEST}\n")],
)
def test_unknown_names_and_digests_are_never_used(
    registry: ImageRegistry, registry_server: RegistryServer, name: str, digest: str
) -> None:
    for operation in (registry.has, registry.copy, registry.delete):
        with pytest.raises(ValueError, match="镜像名或摘要不对"):
            operation(name, digest)
    assert registry_server.requests == []


# ---------- 复制 ----------


def test_copy_uses_the_agreed_arguments(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_skopeo(tmp_path, monkeypatch, f'printf "%s\\n" "$@" >"{tmp_path}/arguments"')
    ImageRegistry(UPSTREAM, PINNED).copy(NAME, DIGEST)
    assert (tmp_path / "arguments").read_text(encoding="utf-8").splitlines() == [
        "--insecure-policy",
        "copy",
        "--preserve-digests",
        "--src-no-creds",
        "--dest-no-creds",
        "--dest-tls-verify=false",
        "--retry-times",
        "3",
        f"docker://{UPSTREAM}/{NAME}@{DIGEST}",
        f"docker://{PINNED}/{NAME}@{DIGEST}",
    ]


def test_failed_copy_reports_the_reason(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_skopeo(tmp_path, monkeypatch, "printf 'manifest unknown\\033[2J' >&2; exit 2")
    with pytest.raises(ImageCopyError, match="退出码 2.*manifest unknown") as caught:
        ImageRegistry(UPSTREAM, PINNED).copy(NAME, DIGEST)
    assert "\x1b" not in str(caught.value), "外来的控制字符不能进日志"


def test_slow_copy_is_abandoned(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(images, "IMAGE_COPY_TIMEOUT_SECONDS", 0.2)
    install_skopeo(tmp_path, monkeypatch, "exec sleep 30")
    with pytest.raises(ImageCopyError, match="超过"):
        ImageRegistry(UPSTREAM, PINNED).copy(NAME, DIGEST)


def test_missing_skopeo_is_an_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(ImageCopyError, match="无法运行"):
        ImageRegistry(UPSTREAM, PINNED).copy(NAME, DIGEST)
