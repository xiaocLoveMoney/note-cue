"""更新与回滚：错误码、防降级、不留痕迹、替换自己。"""

import json
import os
from collections.abc import Callable
from typing import Any

import pytest

from note_cue_node import updater
from note_cue_node.config import load_config
from note_cue_node.consts import UpdateErrorCode, UpdatePolicy, UpdateResult
from note_cue_node.files import operation_lock
from note_cue_release.errors import SignatureToolError

from .conftest import (
    BASE_URL,
    IMAGE_PREFIX,
    Machine,
    ReleaseSite,
    SigningKey,
    commit_of,
    make_program,
    make_tar,
    target_of,
)

Setup = Callable[[Machine, SigningKey], Any]


def bad_signature(machine: Machine, other_key: SigningKey) -> None:
    machine.site.publish(6, key=other_key)


def changed_manifest(machine: Machine, _: SigningKey) -> None:
    machine.site.publish(6)
    url = f"{BASE_URL}/download/v1.6.0/manifest.json"
    machine.site.files[url] = machine.site.files[url].replace(b'"min_sequence": 0', b'"min_sequence": 1')


def malformed_manifest(machine: Machine, _: SigningKey) -> None:
    machine.site.publish(6, extra=1)


def other_version_manifest(machine: Machine, _: SigningKey) -> None:
    """用另一版的合法清单冒充。"""
    machine.site.publish(7)
    for name in ("manifest.json", "manifest.json.sig", "bundle.tar.gz"):
        machine.site.files[f"{BASE_URL}/download/v1.6.0/{name}"] = machine.site.files[
            f"{BASE_URL}/download/v1.7.0/{name}"
        ]


def changed_bundle(machine: Machine, _: SigningKey) -> None:
    machine.site.publish(6)
    url = f"{BASE_URL}/download/v1.6.0/bundle.tar.gz"
    content = machine.site.files[url]
    machine.site.files[url] = content[:-1] + bytes([content[-1] ^ 1])


def short_bundle(machine: Machine, _: SigningKey) -> None:
    machine.site.publish(6)
    url = f"{BASE_URL}/download/v1.6.0/bundle.tar.gz"
    machine.site.files[url] = machine.site.files[url][:-1]


def malicious_bundle(machine: Machine, _: SigningKey) -> None:
    machine.site.publish(6, bundle=make_tar({"compose.yaml": (b"x", 0o644), "../../escaped": (b"x", 0o644)}))


def too_old(machine: Machine, _: SigningKey) -> None:
    machine.site.publish(9, min_sequence=6)


def missing_manifest(machine: Machine, _: SigningKey) -> None:
    del machine


def missing_bundle(machine: Machine, _: SigningKey) -> None:
    machine.site.publish(6)
    del machine.site.files[f"{BASE_URL}/download/v1.6.0/bundle.tar.gz"]


def full_disk(machine: Machine, _: SigningKey) -> None:
    machine.site.publish(6)
    machine.free_gigabytes = 9


def unknown_arch(machine: Machine, _: SigningKey) -> None:
    machine.site.publish(6)
    machine.arch = ""


REFUSALS = [
    (bad_signature, 6, UpdateErrorCode.SIGNATURE_INVALID),
    (changed_manifest, 6, UpdateErrorCode.SIGNATURE_INVALID),
    (malformed_manifest, 6, UpdateErrorCode.MANIFEST_INVALID),
    (other_version_manifest, 6, UpdateErrorCode.MANIFEST_INVALID),
    (changed_bundle, 6, UpdateErrorCode.BUNDLE_INVALID),
    (short_bundle, 6, UpdateErrorCode.BUNDLE_INVALID),
    (malicious_bundle, 6, UpdateErrorCode.BUNDLE_INVALID),
    (too_old, 9, UpdateErrorCode.VERSION_TOO_OLD),
    (missing_manifest, 6, UpdateErrorCode.DOWNLOAD_FAILED),
    (missing_bundle, 6, UpdateErrorCode.DOWNLOAD_FAILED),
    (full_disk, 6, UpdateErrorCode.DISK_FULL),
    (unknown_arch, 6, UpdateErrorCode.ARCH_UNSUPPORTED),
]


def install(machine: Machine, sequence: int) -> Any:
    """绕过推荐，直接安装一个版本，返回结果。"""
    context = machine.context()
    context.prepare_directories()
    config = load_config(machine.paths)
    assert config is not None
    with operation_lock(machine.paths.lock_file, 0) as descriptor:
        return updater.Updater(context, config, machine.state, descriptor).update(target_of(sequence))


@pytest.mark.parametrize(("prepare", "sequence", "code"), REFUSALS, ids=lambda value: getattr(value, "__name__", ""))
def test_refused_update_changes_nothing(
    machine: Machine, other_key: SigningKey, prepare: Setup, sequence: int, code: UpdateErrorCode
) -> None:
    before = machine.snapshot()
    prepare(machine, other_key)
    record = install(machine, sequence)
    assert (record.result, record.error_code) == (UpdateResult.FAILED, code.value)
    assert machine.snapshot() == before
    state = machine.state
    assert (state.current_sequence, state.highest_sequence, state.pending) == (5, 5, None)
    assert machine.status["last_update"]["error_code"] == code.value


@pytest.mark.parametrize("sequence", [4, 5])
def test_downgrade_is_refused(machine: Machine, sequence: int) -> None:
    """旧版本的清单签名是对的，也不能重放。"""
    machine.site.publish(sequence)
    before = machine.snapshot()
    record = install(machine, sequence)
    assert (record.result, record.error_code) == (UpdateResult.FAILED, "downgrade_refused")
    assert machine.snapshot() == before


def test_unavailable_signature_tool_is_a_refusal(machine: Machine, monkeypatch: pytest.MonkeyPatch) -> None:
    """没有验签结论也当作拒绝，但不说成签名不对。"""
    machine.site.publish(6)

    def fail(*_: Any) -> None:
        raise SignatureToolError("没有 ssh-keygen")

    monkeypatch.setattr("note_cue_release.source.load_verified_manifest", fail)
    before = machine.snapshot()
    assert install(machine, 6).error_code == "internal"
    assert machine.snapshot() == before


def test_missing_allowed_signers_is_a_refusal(machine: Machine) -> None:
    machine.site.publish(6)
    machine.paths.allowed_signers.unlink()
    assert install(machine, 6).error_code == "internal"
    assert machine.running == commit_of(5)


def test_disk_filling_up_while_unpacking(machine: Machine, monkeypatch: pytest.MonkeyPatch) -> None:
    machine.site.publish(6)
    before = machine.snapshot()

    def fail(*_: Any) -> None:
        raise OSError(28, os.strerror(28))

    monkeypatch.setattr(updater, "extract_bundle", fail)
    assert install(machine, 6).error_code == "disk_full"
    assert machine.snapshot() == before


@pytest.mark.parametrize(
    ("fault", "result", "code"),
    [
        (("fail", "download"), "failed", "pull_failed"),
        (("fail", "backup"), "rolled_back", "backup_failed"),
        (("fail", "migrate"), "rolled_back", "migrate_failed"),
        (("fail", "start"), "rolled_back", "start_failed"),
        (("fail", "health"), "rolled_back", "health_failed"),
        (("silent", "download"), "failed", "internal"),
        (("silent", "migrate"), "rolled_back", "internal"),
        (("crash", "start"), "rolled_back", "internal"),
        (("crash", "download"), "failed", "internal"),
    ],
    ids=lambda value: "-".join(value) if isinstance(value, tuple) else None,
)
def test_deploy_failures(machine: Machine, fault: tuple[str, str], result: str, code: str) -> None:
    machine.site.publish(6)
    machine.set_fault(*fault)
    record = install(machine, 6)
    assert (record.result.value, record.error_code) == (result, code)
    state = machine.state
    assert (state.current_sequence, state.highest_sequence, state.pending) == (5, 5, None)
    assert state.blocked_sequence == (6 if result == "rolled_back" else 0)
    assert machine.running == commit_of(5)
    assert commit_of(6) not in (machine.deploy_dir / "database").read_text(encoding="utf-8")
    assert machine.paths.program.read_bytes() == make_program("program 5")


def test_every_error_code_is_covered() -> None:
    """每个错误码至少一条用例；``interrupted`` 与 ``restore_failed`` 在 ``test_recovery.py``。"""
    covered = {code.value for _, _, code in REFUSALS}
    marks = [test_deploy_failures.pytestmark[0]]  # type: ignore[attr-defined]
    covered |= {case[2] for mark in marks for case in mark.args[1]}
    covered |= {"downgrade_refused", "interrupted", "restore_failed"}
    assert covered == {code.value for code in UpdateErrorCode}


def test_successful_update(machine: Machine) -> None:
    machine.site.publish(6)
    record = install(machine, 6)
    assert (record.result, record.error_code) == (UpdateResult.SUCCEEDED, "")
    state = machine.state
    assert (state.current_version, state.current_sequence, state.highest_sequence) == ("v1.6.0", 6, 6)
    assert state.previous is not None and state.previous.commit == commit_of(5)
    assert machine.running == commit_of(6)
    program = machine.paths.program
    assert program.read_bytes() == make_program("program 6")
    assert program.with_name("note-cue-node.previous").read_bytes() == make_program("program 5")
    assert program.stat().st_mode & 0o777 == 0o755
    assert not program.with_name("note-cue-node.new").exists()
    names = {path.name for path in machine.paths.releases_dir.iterdir()}
    assert names == {commit_of(5), commit_of(6)}
    assert not machine.paths.bundle_file.exists()


def test_deploy_script_gets_the_agreed_environment(machine: Machine, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LEAKED_VARIABLE", "1")
    monkeypatch.setenv("PATH", "/evil")
    machine.site.publish(6)
    (machine.deploy_dir / "environment.log").unlink()
    install(machine, 6)
    lines = (machine.deploy_dir / "environment.log").read_text(encoding="utf-8").splitlines()
    environment = dict(line.split("=", 1) for line in lines if "=" in line)
    assert environment["NOTE_CUE_DEPLOY_DIR"] == str(machine.deploy_dir)
    assert environment["NOTE_CUE_MANIFEST"] == str(machine.paths.manifest_file(commit_of(6)))
    assert environment["NOTE_CUE_IMAGE_PREFIX"] == IMAGE_PREFIX
    assert environment["PATH"].startswith("/usr/local/sbin:")
    assert "LEAKED_VARIABLE" not in environment
    assert (machine.deploy_dir / "calls.log").read_text(encoding="utf-8").splitlines()[-1] == f"--node {commit_of(6)}"


def test_running_step_is_published(machine: Machine, monkeypatch: pytest.MonkeyPatch) -> None:
    steps = []
    original = updater.NodeContext.publish_status

    def record(self: Any, state: Any, *step: Any) -> None:
        original(self, state, *step)
        steps.append(machine.status["running_step"])

    monkeypatch.setattr(updater.NodeContext, "publish_status", record)
    monkeypatch.setattr("note_cue_node.deployment.DEPLOY_POLL_SECONDS", 0.01)
    machine.site.publish(6)
    install(machine, 6)
    assert steps[0] == "download"
    assert steps[-1] == ""
    assert set(steps) <= {"", "download", "backup", "migrate", "start", "health"}


# ---------- 替换自己 ----------


def test_program_failing_its_self_test_is_not_used(machine: Machine) -> None:
    machine.site.publish(6, members={"note-cue-node": (make_program("broken", exit_code=1), 0o755)})
    assert install(machine, 6).result is UpdateResult.SUCCEEDED
    assert machine.paths.program.read_bytes() == make_program("program 5")
    assert not machine.paths.program.with_name("note-cue-node.new").exists()
    assert machine.state.pending is None


def test_signing_key_rotation(machine: Machine, other_key: SigningKey) -> None:
    """先发带两行公钥的版本，再发新密钥签的版本。"""
    both = f"{machine.site.key.allowed_line}{other_key.allowed_line}".encode()
    machine.site.publish(6, members={"allowed_signers": (both, 0o644)})
    install(machine, 6)
    assert machine.paths.allowed_signers.read_bytes() == both
    machine.site.publish(7, key=other_key)
    assert install(machine, 7).result is UpdateResult.SUCCEEDED
    assert machine.paths.allowed_signers.read_bytes() == other_key.allowed_line.encode()


def test_allowed_signers_that_reject_the_release_are_not_used(machine: Machine, other_key: SigningKey) -> None:
    before = machine.paths.allowed_signers.read_bytes()
    machine.site.publish(6, members={"allowed_signers": (other_key.allowed_line.encode(), 0o644)})
    assert install(machine, 6).result is UpdateResult.SUCCEEDED
    assert machine.paths.allowed_signers.read_bytes() == before


def test_same_commit_released_again(machine: Machine) -> None:
    machine.site.publish(6, commit=commit_of(5))
    assert install(machine, 6).result is UpdateResult.SUCCEEDED
    manifest = json.loads(machine.paths.manifest_file(commit_of(5)).read_text(encoding="utf-8"))
    assert manifest["sequence"] == 6


# ---------- 回滚 ----------


def test_rollback_keeps_the_highest_sequence(machine: Machine) -> None:
    machine.site.publish(6)
    install(machine, 6)
    machine.answers = ["v1.5.0"]
    assert machine.command("rollback") == 0
    assert "数据会丢失" in machine.text and "不能再装回这个版本" in machine.text
    state = machine.state
    assert (state.current_sequence, state.highest_sequence, state.previous) == (5, 6, None)
    assert machine.running == commit_of(5)
    assert install(machine, 6).error_code == "downgrade_refused"
    assert machine.status["history"][1]["operation"] == "rollback"
    machine.site.publish(7)
    assert install(machine, 7).result is UpdateResult.SUCCEEDED


def test_rollback_needs_the_exact_version(machine: Machine) -> None:
    machine.site.publish(6)
    install(machine, 6)
    machine.answers = ["y"]
    assert machine.command("rollback") == 1
    assert machine.running == commit_of(6)


def test_rollback_without_a_previous_version(machine: Machine) -> None:
    assert machine.command("rollback") == 1
    assert machine.questions == []


def test_failed_rollback_leaves_the_current_version(machine: Machine) -> None:
    machine.site.publish(6)
    install(machine, 6)
    machine.set_fault("fail", "health")
    machine.answers = ["v1.5.0"]
    assert machine.command("rollback") == 1
    state = machine.state
    assert machine.running == commit_of(6)
    assert (state.current_sequence, state.blocked_sequence) == (6, 0)
    assert state.previous is not None


def test_blocked_version_is_not_retried_automatically(machine: Machine) -> None:
    machine.set_policy(UpdatePolicy.AUTO)
    machine.hub.recommended = machine.site.publish(6)
    machine.set_fault("fail", "health")
    calls = machine.deploy_dir / "calls.log"
    assert machine.command("run") == 0
    count = len(calls.read_text(encoding="utf-8").splitlines())
    assert machine.state.blocked_sequence == 6
    assert machine.command("run") == 0
    assert len(calls.read_text(encoding="utf-8").splitlines()) == count
    assert machine.status["is_blocked"] is True
    # 用户点「重试」
    machine.request("approve", 6)
    assert machine.command("run") == 0
    assert machine.running == commit_of(6)
    assert machine.state.blocked_sequence == 0


def test_blocked_version_does_not_block_the_next_one(machine: Machine) -> None:
    machine.set_policy(UpdatePolicy.AUTO)
    machine.hub.recommended = machine.site.publish(6)
    machine.set_fault("fail", "health")
    machine.command("run")
    machine.hub.recommended = machine.site.publish(7)
    machine.command("run")
    assert machine.running == commit_of(7)


def test_site_fixture_signs_with_the_given_key(site: ReleaseSite, other_key: SigningKey) -> None:
    """替身自身的核对：两把密钥签出的内容不同，上面的拒绝用例才有意义。"""
    site.publish(6)
    signature = site.files[f"{BASE_URL}/download/v1.6.0/manifest.json.sig"]
    site.publish(6, key=other_key)
    assert site.files[f"{BASE_URL}/download/v1.6.0/manifest.json.sig"] != signature
