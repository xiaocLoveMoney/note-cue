"""镜像站测试的公共夹具。要能在 Python 3.10 下单独运行，只依赖标准库、pytest 与被测的两个包。

上游用一个「网址 → 内容」的字典代替，常驻仓库用内存里的替身或本机的 HTTP 假服务，签名用真的 ``ssh-keygen``。
"""

import hashlib
import json
import subprocess
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from typing import Any

import pytest

from note_cue_mirror.config import MirrorConfig, load_config
from note_cue_mirror.consts import RELEASES_PER_PAGE
from note_cue_mirror.errors import ImageCopyError, RegistryError
from note_cue_mirror.plan import ImageKey
from note_cue_mirror.sync import SyncReport, run_sync
from note_cue_release.consts import (
    ARCHITECTURES,
    BUNDLE_FILE_NAME,
    IMAGE_NAMES,
    INSTALL_SCRIPT_FILE_NAME,
    SIGNATURE_NAMESPACE,
    SIGNER_IDENTITY,
)
from note_cue_release.errors import FetchError
from note_cue_release.manifest import ReleaseManifest, parse_manifest
from note_cue_release.signature import sign_payload

RELEASES_URL = "https://releases.test/note-cue/releases"
API_URL = "https://api.test/note-cue/releases"
SHARED_IMAGES = ("caddy", "postgres")
"""这些镜像在各版本之间相同，与真实情况一致。"""
KEYGEN_TIMEOUT_SECONDS = 30


class SigningKey:
    """临时生成的签名密钥对。"""

    def __init__(self, directory: Path, name: str) -> None:
        self.path = directory / name
        subprocess.run(  # noqa: S603
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", name, "-f", str(self.path)],  # noqa: S607
            check=True,
            capture_output=True,
            timeout=KEYGEN_TIMEOUT_SECONDS,
        )
        key_type, key_data = self.path.with_suffix(".pub").read_text(encoding="utf-8").split()[:2]
        self.allowed_line = f'{SIGNER_IDENTITY} namespaces="{SIGNATURE_NAMESPACE}" {key_type} {key_data}\n'


@pytest.fixture(scope="session")
def signing_key(tmp_path_factory: pytest.TempPathFactory) -> SigningKey:
    """当前使用的签名密钥。"""
    return SigningKey(tmp_path_factory.mktemp("key"), "current")


@pytest.fixture(scope="session")
def other_key(tmp_path_factory: pytest.TempPathFactory) -> SigningKey:
    """不在公钥名单里的签名密钥。"""
    return SigningKey(tmp_path_factory.mktemp("key"), "other")


def digest_of(text: str) -> str:
    """由文字得出一个固定的镜像摘要。"""
    return f"sha256:{hashlib.sha256(text.encode()).hexdigest()}"


def version_of(sequence: int) -> str:
    """测试里版本号与序号一一对应。"""
    return f"v1.{sequence}.0"


def release_files(sequence: int) -> dict[str, bytes]:
    """某个版本的发布包与安装脚本。"""
    return {
        BUNDLE_FILE_NAME: f"bundle {sequence}".encode(),
        INSTALL_SCRIPT_FILE_NAME: f"install {sequence}".encode(),
    }


def make_document(sequence: int, **changes: Any) -> dict[str, Any]:
    """一份合法的清单；除 ``SHARED_IMAGES`` 外，镜像的摘要因版本而异。"""
    return {
        "format": 1,
        "version": version_of(sequence),
        "sequence": sequence,
        "min_sequence": 0,
        "security_sequence": 0,
        "commit": f"{sequence:040x}",
        "created_at": "2027-01-10T08:00:00Z",
        "images": {
            name: {
                arch: digest_of(f"{name} {arch} {'shared' if name in SHARED_IMAGES else sequence}")
                for arch in ARCHITECTURES
            }
            for name in IMAGE_NAMES
        },
        "files": {
            name: {"sha256": hashlib.sha256(content).hexdigest(), "size": len(content)}
            for name, content in release_files(sequence).items()
        },
        "notes": "",
        **changes,
    }


def make_manifest(sequence: int, **changes: Any) -> ReleaseManifest:
    """解析好的清单。"""
    return parse_manifest(json.dumps(make_document(sequence, **changes)).encode())


def image_keys(*sequences: int) -> set[ImageKey]:
    """若干版本用到的全部镜像。"""
    return {
        (name, digest)
        for sequence in sequences
        for name, digests in make_manifest(sequence).images.items()
        for digest in digests.values()
    }


@dataclass
class FakeUpstream:
    """上游：发布页的文件与版本列表接口。"""

    key: SigningKey
    files: dict[str, bytes] = field(default_factory=dict)
    releases: list[Any] = field(default_factory=list)
    requests: list[str] = field(default_factory=list)
    failing_urls: set[str] = field(default_factory=set)

    def publish(self, sequence: int, *, key: SigningKey | None = None, **changes: Any) -> str:
        """发布一个版本并设为最新，返回版本号。"""
        version = version_of(sequence)
        raw = json.dumps(make_document(sequence, **changes)).encode()
        contents = {
            "manifest.json": raw,
            "manifest.json.sig": sign_payload(raw, (key or self.key).path),
            **release_files(sequence),
        }
        for name, content in contents.items():
            self.files[f"{RELEASES_URL}/download/{version}/{name}"] = content
        self.releases.insert(0, {"tag_name": version, "draft": False, "prerelease": False})
        self.set_latest(sequence)
        return version

    def set_latest(self, sequence: int) -> None:
        """让 ``latest`` 指向某个已发布的版本。"""
        for name in ("manifest.json", "manifest.json.sig"):
            self.files[f"{RELEASES_URL}/latest/download/{name}"] = self.files[self.url(sequence, name)]

    def withdraw(self, sequence: int) -> None:
        """从版本列表里拿掉一个版本。"""
        self.releases = [item for item in self.releases if item["tag_name"] != version_of(sequence)]

    @staticmethod
    def url(sequence: int, name: str) -> str:
        """某个版本的文件的网址。"""
        return f"{RELEASES_URL}/download/{version_of(sequence)}/{name}"

    def fetch(self, url: str, *, max_bytes: int) -> bytes:
        """与 ``fetch_file`` 的参数与行为一致。"""
        self.requests.append(url)
        if url in self.failing_urls:
            raise FetchError("下载失败：HTTP 503")
        if url.startswith(f"{API_URL}?"):
            page = int(url.rpartition("page=")[2])
            content = json.dumps(self.releases[(page - 1) * RELEASES_PER_PAGE : page * RELEASES_PER_PAGE]).encode()
        elif url in self.files:
            content = self.files[url]
        else:
            raise FetchError("下载失败：HTTP 404")
        if len(content) > max_bytes:
            raise FetchError(f"文件超过 {max_bytes} 字节")
        return content


@dataclass
class FakeRegistry:
    """内存里的常驻仓库。"""

    images: set[ImageKey] = field(default_factory=set)
    copied: list[ImageKey] = field(default_factory=list)
    deleted: list[ImageKey] = field(default_factory=list)
    uncopyable: set[ImageKey] = field(default_factory=set)
    undeletable: set[ImageKey] = field(default_factory=set)
    is_down: bool = False
    on_copy: Callable[[], None] = lambda: None
    on_delete: Callable[[], None] = lambda: None

    def has(self, name: str, digest: str) -> bool:
        """有没有这个镜像。"""
        if self.is_down:
            raise RegistryError("连不上常驻仓库")
        return (name, digest) in self.images

    def copy(self, name: str, digest: str) -> None:
        """复制一个镜像。"""
        self.on_copy()
        if (name, digest) in self.uncopyable:
            raise ImageCopyError("复制失败")
        self.copied.append((name, digest))
        self.images.add((name, digest))

    def delete(self, name: str, digest: str) -> None:
        """删除一个镜像。"""
        self.on_delete()
        if (name, digest) in self.undeletable:
            raise RegistryError("删除失败")
        self.deleted.append((name, digest))
        self.images.discard((name, digest))


@dataclass
class Mirror:
    """一套完整的镜像站：配置、上游与常驻仓库。"""

    config: MirrorConfig
    upstream: FakeUpstream
    registry: FakeRegistry

    def sync(self) -> SyncReport:
        """同步一次。"""
        return run_sync(self.config, fetch=self.upstream.fetch, registry=self.registry)

    @property
    def stored(self) -> set[str]:
        """静态目录里有哪些版本，含没清理的临时目录。"""
        directory = self.config.releases_dir / "download"
        return {path.name for path in directory.iterdir()} if directory.exists() else set()

    @property
    def latest(self) -> str | None:
        """``latest`` 指向的版本。"""
        link = self.config.releases_dir / "latest" / "download"
        return link.resolve().name if link.is_symlink() else None

    @property
    def is_gc_requested(self) -> bool:
        """有没有请求垃圾回收。"""
        return (self.config.state_dir / "gc-requested").exists()


@pytest.fixture
def mirror(tmp_path: Path, signing_key: SigningKey) -> Mirror:
    """刚装好、还没同步过的镜像站。"""
    for name in ("releases", "state"):
        (tmp_path / name).mkdir()
    (tmp_path / "lock").touch()
    (tmp_path / "allowed_signers").write_text(f"# 公钥\n{signing_key.allowed_line}", encoding="utf-8")
    config = replace(
        load_config({"MIRROR_UPSTREAM_RELEASES_URL": RELEASES_URL, "MIRROR_UPSTREAM_API_URL": API_URL}),
        releases_dir=tmp_path / "releases",
        state_dir=tmp_path / "state",
        allowed_signers_path=tmp_path / "allowed_signers",
        lock_path=tmp_path / "lock",
    )
    return Mirror(config, FakeUpstream(signing_key), FakeRegistry())


@dataclass
class RegistryServer:
    """本机的 HTTP 假仓库：按设定的状态码回答，记下请求。"""

    address: str
    status: int = 200
    requests: list[tuple[str, str, str]] = field(default_factory=list)


@pytest.fixture
def registry_server() -> Iterator[RegistryServer]:
    """在随机端口上运行的假仓库。"""

    class Handler(BaseHTTPRequestHandler):
        def _answer(self) -> None:
            state.requests.append((self.command, self.path, self.headers.get("Accept", "")))
            self.send_response(state.status)
            self.send_header("Content-Length", "0")
            self.send_header("Location", "/elsewhere")
            self.end_headers()

        do_HEAD = do_DELETE = do_GET = _answer  # noqa: N815 -- 标准库规定的方法名

        def log_message(self, *_: Any) -> None:
            """不往终端打日志。"""

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    state = RegistryServer(f"127.0.0.1:{server.server_port}")
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield state
    server.shutdown()
    server.server_close()
    thread.join()
