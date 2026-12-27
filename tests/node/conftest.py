"""更新程序测试的公共夹具。要能在 Python 3.10 下单独运行，只依赖标准库、pytest 与被测的两个包。

发布页用一个「网址 → 内容」的字典代替，管理后台用 ``FakeHub`` 代替，部署脚本用 ``fixtures/`` 里的替身，
签名用真的 ``ssh-keygen``。
"""

import hashlib
import io
import json
import os
import secrets
import signal
import subprocess
import tarfile
import traceback
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from note_cue_node.cli import Application, run_command_line
from note_cue_node.config import NodeConfig, NodePaths, save_config
from note_cue_node.consts import BYTES_PER_GB, MILLIS_PER_DAY, UpdatePolicy
from note_cue_node.context import NodeContext
from note_cue_node.deployment import Deployment
from note_cue_node.errors import HubError, HubRejectedError, InstallCodeError
from note_cue_node.setup import SiteChecks
from note_cue_node.state import NodeState, ReleaseTarget, load_state, save_state
from note_cue_release.consts import ARCHITECTURES, IMAGE_NAMES, SIGNATURE_NAMESPACE, SIGNER_IDENTITY
from note_cue_release.errors import FetchError
from note_cue_release.signature import sign_payload

if TYPE_CHECKING:
    from .adopt_world import AdoptWorld

FIXTURES = Path(__file__).parent / "fixtures"
BASE_URL = "https://releases.test/note-cue"
HUB_URL = "https://hub.test"
IMAGE_PREFIX = "registry.test/note-cue"
TOKEN_BYTES = 32
KEYGEN_TIMEOUT_SECONDS = 30
CREATED_AT = "2027-01-10T08:00:00Z"
CREATED_AT_MILLIS = 1_799_568_000_000
NOW = CREATED_AT_MILLIS + MILLIS_PER_DAY
LOCK_WAIT_SECONDS = 20
CRASHED = -signal.SIGKILL
CHILD_FAILED = 99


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


def commit_of(sequence: int) -> str:
    """每个序号对应一个固定的提交哈希。"""
    return hashlib.sha1(str(sequence).encode(), usedforsecurity=False).hexdigest()


def target_of(sequence: int) -> ReleaseTarget:
    """序号 N 的版本号是 ``v1.N.0``。"""
    return ReleaseTarget(f"v1.{sequence}.0", sequence)


def make_program(label: str, exit_code: int = 0) -> bytes:
    """发布包里的更新程序替身。"""
    return f"#!/bin/bash\n# {label}\nexit {exit_code}\n".encode()


def make_tar(members: Mapping[str, tuple[bytes, int]]) -> bytes:
    """打一个 tar.gz；成员是「路径 → 内容与权限」。"""
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as archive:
        for name, (content, mode) in members.items():
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(content), mode
            archive.addfile(info, io.BytesIO(content))
    return output.getvalue()


class ReleaseSite:
    """发布页的替身。"""

    def __init__(self, key: SigningKey) -> None:
        self.key = key
        self.files: dict[str, bytes] = {}
        self.fetched: list[str] = []

    def fetch(self, url: str, *, max_bytes: int) -> bytes:
        """代替 ``fetch_file``。"""
        self.fetched.append(url)
        if url not in self.files:
            raise FetchError("下载失败：HTTP 404")
        content = self.files[url]
        if len(content) > max_bytes:
            raise FetchError("太大")
        return content

    def publish(
        self,
        sequence: int,
        *,
        key: SigningKey | None = None,
        members: Mapping[str, tuple[bytes, int]] | None = None,
        bundle: bytes | None = None,
        **changes: Any,
    ) -> ReleaseTarget:
        """发布一个版本并让 ``latest`` 指向它。

        Args:
            sequence: 序号，版本号与提交哈希由它推出。
            key: 签名密钥，默认是受信任的那把。
            members: 要增加或替换的发布包成员。
            bundle: 直接指定发布包内容，清单里的校验值仍按它算。
            changes: 要改的清单字段。
        """
        target = target_of(sequence)
        signing_key = key if key is not None else self.key
        content = bundle if bundle is not None else make_tar(self._members(sequence, signing_key, members or {}))
        document = {
            "format": 1,
            "version": target.version,
            "sequence": sequence,
            "min_sequence": 0,
            "security_sequence": 0,
            "commit": commit_of(sequence),
            "created_at": CREATED_AT,
            "images": {name: {arch: f"sha256:{'a' * 64}" for arch in ARCHITECTURES} for name in IMAGE_NAMES},
            "files": {
                "bundle.tar.gz": {"sha256": hashlib.sha256(content).hexdigest(), "size": len(content)},
                "install.sh": {"sha256": "c" * 64, "size": 1},
            },
            "notes": f"第 {sequence} 版",
            **changes,
        }
        raw = json.dumps(document, ensure_ascii=False).encode()
        self.put(target.version, raw, sign_payload(raw, signing_key.path), content)
        return target

    def put(self, version: str, manifest: bytes, signature: bytes, bundle: bytes) -> None:
        """直接放上三个文件。"""
        for prefix in (f"{BASE_URL}/download/{version}", f"{BASE_URL}/latest/download"):
            self.files[f"{prefix}/manifest.json"] = manifest
            self.files[f"{prefix}/manifest.json.sig"] = signature
            self.files[f"{prefix}/bundle.tar.gz"] = bundle

    def _members(
        self, sequence: int, key: SigningKey, extra: Mapping[str, tuple[bytes, int]]
    ) -> dict[str, tuple[bytes, int]]:
        return {
            "compose.yaml": (b"services: {}\n", 0o644),
            "deploy/deploy.sh": ((FIXTURES / "deploy.sh").read_bytes(), 0o755),
            "deploy/compose.sh": ((FIXTURES / "compose.sh").read_bytes(), 0o755),
            "allowed_signers": (key.allowed_line.encode(), 0o644),
            "note-cue-node": (make_program(f"program {sequence}"), 0o755),
            **extra,
        }


@dataclass
class FakeHub:
    """管理后台的替身。"""

    recommended: ReleaseTarget | None = None
    is_down: bool = False
    is_rejecting: bool = False
    install_code: str = field(default_factory=lambda: secrets.token_urlsafe(TOKEN_BYTES))
    node_token: str = field(default_factory=lambda: secrets.token_urlsafe(TOKEN_BYTES))
    reports: list[dict[str, Any]] = field(default_factory=list)

    def register(self, install_code: str, arch: str) -> str:
        """登记；安装码只能用一次。"""
        if self.is_down:
            raise HubError("连不上管理后台")
        if install_code != self.install_code or arch not in ARCHITECTURES:
            raise InstallCodeError("安装码无效、过期或已经用过")
        self.install_code = ""
        return self.node_token

    def heartbeat(self, node_token: str, report: Mapping[str, Any]) -> ReleaseTarget | None:
        """上报。"""
        if self.is_down:
            raise HubError("连不上管理后台")
        if self.is_rejecting or node_token != self.node_token:
            raise HubRejectedError("管理后台不再认识这台服务器")
        self.reports.append(json.loads(json.dumps(report)))
        return self.recommended


@dataclass
class Clock:
    """可以拨动的时钟。"""

    now: int = NOW

    def __call__(self) -> int:
        """当前毫秒时间戳。"""
        return self.now


@dataclass
class Machine:
    """一台装在临时目录里的节点。"""

    paths: NodePaths
    site: ReleaseSite
    hub: FakeHub
    clock: Clock = field(default_factory=Clock)
    answers: list[str] = field(default_factory=list)
    questions: list[str] = field(default_factory=list)
    output: list[str] = field(default_factory=list)
    stdin: str = ""
    free_gigabytes: int = 100
    arch: str = "arm64"
    uid: int = 0
    checks: SiteChecks = field(
        default_factory=lambda: SiteChecks(
            detect_public_ip=lambda: "203.0.113.7",
            resolve_domain=lambda _: ("203.0.113.7",),
            site_problem=lambda _: "",
        )
    )
    lock_wait_seconds: float = 0

    @property
    def deploy_dir(self) -> Path:
        """部署目录。"""
        return self.paths.deploy_dir

    @property
    def state(self) -> NodeState:
        """落盘的状态。"""
        return load_state(self.paths.state_file)

    @property
    def status(self) -> dict[str, Any]:
        """前台看到的状态。"""
        return json.loads((self.paths.public_dir / "status.json").read_text(encoding="utf-8"))

    @property
    def text(self) -> str:
        """终端上显示过的全部文字。"""
        return "\n".join(self.output)

    @property
    def running(self) -> str:
        """正在运行的版本的提交哈希。"""
        path = self.deploy_dir / "running"
        return path.read_text(encoding="utf-8").strip() if path.exists() else ""

    def context(self) -> NodeContext:
        """用替身组装依赖。"""
        return NodeContext(
            paths=self.paths,
            deployment=Deployment(self.paths, sleep=lambda _: None),
            fetch=self.site.fetch,
            create_hub_client=lambda _: self.hub,  # type: ignore[arg-type, return-value]
            arch=self.arch,
            free_bytes=lambda _: self.free_gigabytes * BYTES_PER_GB,
            now=self.clock,
            sleep=lambda _: None,
        )

    def application(self) -> Application:
        """用替身组装命令行。"""
        return Application(
            context=self.context(),
            ask=self._answer,
            say=self.output.append,
            stdin=io.StringIO(self.stdin),
            checks=self.checks,
            effective_uid=lambda: self.uid,
            lock_wait_seconds=self.lock_wait_seconds,
        )

    def command(self, *argv: str) -> int:
        """执行一条命令，返回退出码。"""
        return run_command_line(argv, self.application)

    def command_in_child(self, *argv: str, before: Callable[[], None] = lambda: None) -> int:
        """在子进程里执行，可以被 ``SIGKILL``；返回退出码，被信号终止时是负数。"""
        pid = os.fork()
        if pid == 0:
            try:
                before()
                os._exit(self.command(*argv))
            except BaseException:
                traceback.print_exc()
                os._exit(CHILD_FAILED)
        return os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])

    def _answer(self, question: str) -> str:
        self.questions.append(question)
        return self.answers.pop(0)

    def request(self, action: str, sequence: int | None = None, policy: str | None = None) -> None:
        """像前台那样写一个请求。"""
        document = {"protocol": 1, "action": action, "sequence": sequence, "policy": policy}
        (self.paths.requests_dir / "request.json").write_text(json.dumps(document), encoding="utf-8")

    def set_fault(self, kind: str, step: str) -> None:
        """让部署脚本的替身在某一步出故障，见 ``fixtures/deploy.sh``。"""
        (self.deploy_dir / "fault").write_text(f"{kind} {step}\n", encoding="utf-8")

    def set_policy(self, policy: UpdatePolicy) -> None:
        """直接改更新方式。"""
        state = self.state
        state.update_policy = policy
        save_state(self.paths.state_file, state)

    def snapshot(self) -> dict[str, bytes]:
        """部署目录、更新程序与公钥的全部内容，用来核对有没有被改动。"""
        roots = (self.deploy_dir, self.paths.program.parent, self.paths.config_dir)
        return {
            str(path): path.read_bytes() if path.is_file() else b""
            for root in roots
            for path in sorted(root.rglob("*"))
            if path.name not in {"compose.log"}
        }


@pytest.fixture(scope="session")
def signing_key(tmp_path_factory: pytest.TempPathFactory) -> SigningKey:
    """受信任的签名密钥。"""
    return SigningKey(tmp_path_factory.mktemp("key"), "current")


@pytest.fixture(scope="session")
def other_key(tmp_path_factory: pytest.TempPathFactory) -> SigningKey:
    """另一把签名密钥。"""
    return SigningKey(tmp_path_factory.mktemp("key"), "other")


@pytest.fixture
def site(signing_key: SigningKey) -> ReleaseSite:
    """空的发布页。"""
    return ReleaseSite(signing_key)


def create_machine(root: Path, site: ReleaseSite) -> Machine:
    """在 ``root`` 下建一台机器，见 ``fresh``。"""
    paths = NodePaths(
        deploy_dir=root / "opt",
        config_dir=root / "etc",
        state_dir=root / "var",
        log_dir=root / "log",
        program=root / "sbin" / "note-cue-node",
    )
    for directory in (paths.deploy_dir, paths.config_dir, paths.program.parent, paths.state_dir):
        directory.mkdir()
    paths.requests_dir.mkdir()
    paths.program.write_bytes(make_program("program 0"))
    paths.program.chmod(0o755)
    paths.allowed_signers.write_text(site.key.allowed_line, encoding="utf-8")
    paths.env_file.write_text("# 由安装脚本生成\nDEPLOY_PG=false\n", encoding="utf-8")
    return Machine(paths, site, FakeHub())


@pytest.fixture
def fresh(tmp_path: Path, site: ReleaseSite) -> Machine:
    """安装脚本刚跑完前几步的机器：有更新程序、公钥与 ``.env``，还没登记。"""
    return create_machine(tmp_path, site)


@pytest.fixture
def machine(fresh: Machine) -> Machine:
    """已登记、已装好序号 5 的机器。"""
    save_config(fresh.paths, NodeConfig(HUB_URL, fresh.hub.node_token, IMAGE_PREFIX, BASE_URL))
    save_state(fresh.paths.state_file, NodeState(install_target=fresh.site.publish(5)))
    fresh.answers = ["note.example.com"]
    assert fresh.command("setup") == 0, fresh.text
    assert fresh.running == commit_of(5)
    fresh.output.clear()
    fresh.questions.clear()
    fresh.hub.reports.clear()
    fresh.site.fetched.clear()
    return fresh


@pytest.fixture
def world(tmp_path: Path, site: ReleaseSite, monkeypatch: pytest.MonkeyPatch) -> "Iterator[AdoptWorld]":
    """装着旧部署的服务器，用来测试接管；失败时不真的等。"""
    # adopt_world 要用这个文件里的替身，只能在这里导入
    from .adopt_world import TRAIL, create_world

    for module, name in (
        ("adopt", "HEALTH_WAIT_SECONDS"),
        ("adopt", "SITE_WAIT_SECONDS"),
        ("adopt_undo", "OLD_SITE_WAIT_SECONDS"),
        ("adopt_rehearsal", "HEALTH_WAIT_SECONDS"),
    ):
        monkeypatch.setattr(f"note_cue_node.{module}.{name}", 0)
    yield create_world(site, tmp_path / "server")
    TRAIL.reset()
