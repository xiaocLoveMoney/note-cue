"""发布工具 ``tools/build_release.py``：打包可复现、模板替换、序号、签名与核对。签名用真的 ``ssh-keygen``。"""

import importlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from note_cue_release.bundle import extract_bundle
from note_cue_release.consts import ARCHITECTURES, IMAGE_NAMES
from note_cue_release.errors import ManifestError, SignatureError
from note_cue_release.manifest import ReleaseManifest, parse_manifest
from tests.release.conftest import SigningKey

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
build_release = importlib.import_module("build_release")
BuildError = build_release.BuildError

COMMIT = "c" * 40
VERSION = "v1.4.0"
CREATED_AT = "2027-01-10T08:00:00Z"
HEX_DIGITS = "0123456789"
IMAGES = {
    name: {arch: f"sha256:{HEX_DIGITS[index * 2 + offset] * 64}" for offset, arch in enumerate(ARCHITECTURES)}
    for index, name in enumerate(IMAGE_NAMES)
}
INPUTS = build_release.ReleaseInputs(
    version=VERSION,
    sequence=12,
    min_sequence=5,
    security_sequence=11,
    commit=COMMIT,
    created_at=datetime(2027, 1, 10, 8, tzinfo=UTC),
    images=IMAGES,
    notes="修复了一个问题\n第二行",
)
TEMPLATE = """#!/usr/bin/env bash
VERSION="@@VERSION@@"
SEQUENCE="@@SEQUENCE@@"
BASE_URL="@@RELEASE_BASE_URL@@"
PREFIX="@@IMAGE_PREFIX@@"
cat <<'SIGNERS'
@@ALLOWED_SIGNERS@@
SIGNERS
echo "$VERSION $SEQUENCE $BASE_URL $PREFIX"
"""
CLI_SOURCE = """import sys


def main(argv):
    print("args", *argv)
    return 0 if argv == ["--self-test"] else 7
"""
COMPOSE = f"""services:
  postgres:
    image: postgres:18.7-alpine@sha256:{"a" * 64}
"""
SUBPROCESS_TIMEOUT_SECONDS = 60


@pytest.fixture(scope="module")
def signing_key(tmp_path_factory: pytest.TempPathFactory) -> SigningKey:
    return SigningKey(tmp_path_factory.mktemp("key"), "current")


@pytest.fixture(scope="module")
def other_key(tmp_path_factory: pytest.TempPathFactory) -> SigningKey:
    return SigningKey(tmp_path_factory.mktemp("key"), "other")


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """最小的仓库替身，只有发布工具要读的文件。"""
    base = tmp_path / "repo"
    files = {
        "compose.yaml": COMPOSE,
        "deploy/deploy.sh": "#!/usr/bin/env bash\n",
        "deploy/llbot-slot/plugins/.npmrc": "registry=https://example.com\n",
        "deploy/node/note-cue-node.service": "[Service]\n",
        "deploy/node/install.template.sh": TEMPLATE,
        "deploy/node/allowed_signers": "# 占位\n",
        "deploy/hub/Dockerfile": "FROM scratch\n",
        "deploy/mirror/setup.sh": "#!/usr/bin/env bash\n",
        "deploy/compose.deploy.yaml": "services: {}\n",
        "deploy/compose.slots.yaml": "services: {}\n",
        "deploy/__pycache__/gen_slots.pyc": "cache",
        "src/note_cue_node/__init__.py": "",
        "src/note_cue_node/cli.py": CLI_SOURCE,
        "src/note_cue_node/__pycache__/cli.pyc": "cache",
        "src/note_cue_release/__init__.py": "",
        "src/note_cue/secret.py": "不该进发布包",
    }
    for name, content in files.items():
        path = base / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    (base / "deploy/deploy.sh").chmod(0o755)
    return base


@pytest.fixture
def release_dir(root: Path, tmp_path: Path, signing_key: SigningKey) -> Path:
    """已生成、还没签名的发布物。"""
    output = tmp_path / "release"
    build_release.build_release(root, INPUTS, signing_key.allowed_line(), output)
    return output


def _bundle_names(path: Path) -> set[str]:
    with tarfile.open(path) as archive:
        return set(archive.getnames())


# ---------- 整套发布物 ----------


def test_build_writes_every_release_file(release_dir: Path, signing_key: SigningKey) -> None:
    assert {path.name for path in release_dir.iterdir()} == {
        "bundle.tar.gz",
        "install.sh",
        "allowed_signers",
        "manifest.json",
    }
    manifest = parse_manifest((release_dir / "manifest.json").read_bytes())
    assert (manifest.version, manifest.sequence, manifest.min_sequence, manifest.security_sequence) == (
        VERSION,
        12,
        5,
        11,
    )
    assert manifest.commit == COMMIT
    assert manifest.notes == INPUTS.notes
    assert {name: dict(digests) for name, digests in manifest.images.items()} == IMAGES
    build_release.check_files(release_dir, manifest, signing_key.allowed_line())


def test_builds_are_byte_identical_across_checkouts(
    root: Path, release_dir: Path, tmp_path: Path, signing_key: SigningKey
) -> None:
    """换目录、换文件时间、换属组写权限、换建文件的先后，结果都不变。"""
    copy = tmp_path / "another-checkout"
    for path in sorted(root.rglob("*"), reverse=True):
        if path.is_file():
            target = copy / path.relative_to(root)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)
            target.chmod(0o775 if os.access(path, os.X_OK) else 0o664)
            os.utime(target, (1_000_000_000, 1_000_000_000))
    output = tmp_path / "second"
    build_release.build_release(copy, INPUTS, signing_key.allowed_line(), output)
    for name in build_release.RELEASE_FILE_NAMES:
        assert (output / name).read_bytes() == (release_dir / name).read_bytes(), name


def test_bundle_contains_only_deployment_files(release_dir: Path) -> None:
    assert _bundle_names(release_dir / "bundle.tar.gz") == {
        "allowed_signers",
        "compose.yaml",
        "deploy",
        "deploy/deploy.sh",
        "deploy/llbot-slot",
        "deploy/llbot-slot/plugins",
        "deploy/llbot-slot/plugins/.npmrc",
        "deploy/node",
        "deploy/node/note-cue-node.service",
        "note-cue-node",
    }


def test_bundle_metadata_is_normalized(release_dir: Path) -> None:
    raw = (release_dir / "bundle.tar.gz").read_bytes()
    # gzip 头：没有文件名（标志位为 0），时间戳为 0
    assert raw[3:8] == bytes(5)
    with tarfile.open(fileobj=io.BytesIO(raw)) as archive:
        members = archive.getmembers()
    assert [member.name for member in members] == sorted(member.name for member in members)
    assert {(member.uid, member.gid, member.uname, member.gname) for member in members} == {(0, 0, "root", "root")}
    assert {member.mtime for member in members} == {build_release.TAR_TIMESTAMP}
    modes = {member.name: member.mode for member in members}
    assert (modes["deploy"], modes["deploy/deploy.sh"], modes["note-cue-node"]) == (0o755, 0o755, 0o755)
    assert modes["compose.yaml"] == 0o644


def test_bundle_is_accepted_by_the_node(release_dir: Path, tmp_path: Path, signing_key: SigningKey) -> None:
    target = tmp_path / "unpacked"
    extract_bundle(release_dir / "bundle.tar.gz", target)
    assert (target / "allowed_signers").read_text(encoding="utf-8") == signing_key.allowed_line()
    assert (target / "compose.yaml").read_text(encoding="utf-8") == COMPOSE


def test_program_is_a_single_executable_file(release_dir: Path, tmp_path: Path) -> None:
    target = tmp_path / "unpacked"
    extract_bundle(release_dir / "bundle.tar.gz", target)
    program = target / "note-cue-node"
    assert program.read_bytes().startswith(b"#!/usr/bin/env -S python3 -I\n")
    completed = subprocess.run(  # noqa: S603
        [sys.executable, "-I", str(program), "update", "--latest"],
        capture_output=True,
        text=True,
        timeout=SUBPROCESS_TIMEOUT_SECONDS,
        check=False,
    )
    assert (completed.stdout, completed.returncode) == ("args update --latest\n", 7)


def test_install_script_embeds_inputs(release_dir: Path, signing_key: SigningKey) -> None:
    script = release_dir / "install.sh"
    text = script.read_text(encoding="utf-8")
    assert "@@" not in text
    assert signing_key.allowed_line() in text
    completed = subprocess.run(  # noqa: S603
        ["bash", str(script)],  # noqa: S607
        capture_output=True,
        text=True,
        timeout=SUBPROCESS_TIMEOUT_SECONDS,
        check=True,
    )
    expected = f"{VERSION} 12 https://github.com/xiaocLoveMoney/note-cue/releases ghcr.io/xiaoclovemoney\n"
    assert completed.stdout == signing_key.allowed_line() + expected


# ---------- 拒绝不合格的输入 ----------


@pytest.mark.parametrize(
    "changes",
    [
        {"version": "1.4.0"},
        {"version": 'v1.4.0"; id #'},
        {"sequence": 0},
        {"min_sequence": 12},
        {"security_sequence": 13},
        {"commit": "abc"},
        {"notes": "\x1b[2J"},
        {"images": {**IMAGES, "extra": IMAGES["caddy"]}},
    ],
)
def test_invalid_manifest_fields_are_rejected(
    root: Path, tmp_path: Path, signing_key: SigningKey, changes: dict[str, object]
) -> None:
    output = tmp_path / "out"
    with pytest.raises(ManifestError):
        build_release.build_release(root, replace(INPUTS, **changes), signing_key.allowed_line(), output)
    assert not output.exists()


@pytest.mark.parametrize(
    "changes",
    [
        {"image_prefix": "ghcr.io/$(id)"},
        {"image_prefix": "ghcr.io/example/"},
        {"release_base_url": "http://example.com/releases"},
        {"release_base_url": "https://example.com/$(id)"},
        {"release_base_url": "https://example.com/releases/"},
    ],
)
def test_unsafe_addresses_are_rejected(
    root: Path, tmp_path: Path, signing_key: SigningKey, changes: dict[str, str]
) -> None:
    with pytest.raises(BuildError):
        build_release.build_release(root, replace(INPUTS, **changes), signing_key.allowed_line(), tmp_path / "out")


def test_output_directory_must_be_empty(root: Path, release_dir: Path, signing_key: SigningKey) -> None:
    with pytest.raises(BuildError, match="不是空的"):
        build_release.build_release(root, INPUTS, signing_key.allowed_line(), release_dir)


def _add_symlink(root: Path) -> None:
    (root / "deploy/link").symlink_to("/etc/passwd")


def _add_env_file(root: Path) -> None:
    (root / "deploy/.env.production").write_text("", encoding="utf-8")


def _add_private_key(root: Path) -> None:
    (root / "deploy/node/id_ed25519").write_text("", encoding="utf-8")


def _add_data_file(root: Path) -> None:
    (root / "src/note_cue_node/data.json").write_text("{}", encoding="utf-8")


def _remove_package(root: Path) -> None:
    shutil.rmtree(root / "src/note_cue_release")


def _remove_compose(root: Path) -> None:
    (root / "compose.yaml").unlink()


def _break_self_test(root: Path) -> None:
    (root / "src/note_cue_node/cli.py").write_text("import not_in_stdlib\n", encoding="utf-8")


@pytest.mark.parametrize(
    ("damage", "message"),
    [
        (_add_symlink, "普通文件"),
        (_add_env_file, "密钥"),
        (_add_private_key, "密钥"),
        (_add_data_file, "只能有 .py"),
        (_remove_package, "缺少源码包"),
        (_remove_compose, "缺少"),
        (_break_self_test, "自检"),
    ],
)
def test_unsuitable_sources_are_rejected(
    root: Path, tmp_path: Path, signing_key: SigningKey, damage: Callable[[Path], None], message: str
) -> None:
    damage(root)
    with pytest.raises(BuildError, match=message):
        build_release.build_release(root, INPUTS, signing_key.allowed_line(), tmp_path / "out")


# ---------- 安装脚本模板与公钥名单 ----------


@pytest.mark.parametrize(
    "template", ["@@VERSION@@ @@UNKNOWN@@", "没有占位符", "@@VERSION@@ @@", "@@VERSION@@ @@lower@@"]
)
def test_template_mismatch_is_rejected(template: str) -> None:
    with pytest.raises(BuildError):
        build_release.render_install_script(template, {"VERSION": VERSION})


def test_replaced_text_is_not_expanded_again() -> None:
    with pytest.raises(BuildError, match="还留有"):
        build_release.render_install_script("@@A@@ @@B@@", {"A": "@@B@@", "B": "b"})


def test_allowed_signers_drop_comments_and_keep_every_key(signing_key: SigningKey, other_key: SigningKey) -> None:
    text = f"# 说明\n\n{signing_key.allowed_line()}  {other_key.allowed_line()}"
    expected = f"{signing_key.allowed_line()}{other_key.allowed_line()}".rstrip("\n")
    assert build_release.normalize_allowed_signers(text) == expected


def test_placeholder_allowed_signers_are_rejected() -> None:
    with pytest.raises(BuildError, match="还没有公钥"):
        build_release.normalize_allowed_signers("# 等用户本人生成公钥后替换\n")


def test_unusual_signer_lines_are_rejected(signing_key: SigningKey) -> None:
    line = signing_key.allowed_line().strip()
    for changed in (
        line.replace("note-cue-release", "*", 1),
        line.replace("release@note-cue", "file", 1),
        f"{line} 注释",
        f"{line}'; id #",
        signing_key.public_key,
    ):
        with pytest.raises(BuildError, match="写法不对"):
            build_release.normalize_allowed_signers(changed)


# ---------- 序号 ----------


@pytest.fixture
def previous(release_dir: Path) -> ReleaseManifest:
    return parse_manifest((release_dir / "manifest.json").read_bytes())


def test_first_release_starts_at_one() -> None:
    assert build_release.plan_release(None, "", is_security=False) == {
        "sequence": 1,
        "min_sequence": 0,
        "security_sequence": 0,
    }


@pytest.mark.parametrize(
    ("min_sequence", "is_security", "expected"),
    [("", False, (13, 5, 11)), ("0", False, (13, 0, 11)), ("12", True, (13, 12, 13))],
)
def test_next_release_follows_the_previous_one(
    previous: ReleaseManifest, min_sequence: str, is_security: bool, expected: tuple[int, int, int]
) -> None:
    plan = build_release.plan_release(previous, min_sequence, is_security=is_security)
    assert (plan["sequence"], plan["min_sequence"], plan["security_sequence"]) == expected


@pytest.mark.parametrize("min_sequence", ["13", "-1", "1.5", "一", "1\nsequence=99"])
def test_bad_min_sequence_is_rejected(previous: ReleaseManifest, min_sequence: str) -> None:
    with pytest.raises(BuildError):
        build_release.plan_release(previous, min_sequence, is_security=False)


# ---------- 镜像 ----------


def _index(*platforms: tuple[str, str, str]) -> bytes:
    manifests = [
        {"digest": f"sha256:{digit * 64}", "platform": {"os": system, "architecture": arch}}
        for system, arch, digit in platforms
    ]
    return json.dumps({"manifests": manifests}).encode()


def test_platform_digests_ignore_other_entries() -> None:
    index = _index(
        ("linux", "arm64", "1"), ("unknown", "unknown", "2"), ("windows", "amd64", "3"), ("linux", "amd64", "4")
    )
    assert build_release.platform_digests(index) == {
        "amd64": f"sha256:{'4' * 64}",
        "arm64": f"sha256:{'1' * 64}",
    }


@pytest.mark.parametrize(
    "index",
    [
        b"",
        b"[]",
        b"{}",
        b'{"manifests": [1]}',
        _index(("linux", "amd64", "1")),
        _index(("linux", "amd64", "1"), ("linux", "amd64", "2"), ("linux", "arm64", "3")),
        _index(("linux", "amd64", "x"), ("linux", "arm64", "3")),
    ],
)
def test_unusable_index_is_rejected(index: bytes) -> None:
    with pytest.raises(BuildError):
        build_release.platform_digests(index)


def test_upstream_images_come_from_real_compose_files() -> None:
    for name in ("caddy", "postgres"):
        reference, tag = build_release.upstream_image(ROOT, name)
        assert reference.startswith(f"{name}:{tag}@sha256:")


def test_upstream_image_must_be_pinned(root: Path) -> None:
    (root / "compose.yaml").write_text("services:\n  postgres:\n    image: postgres:18\n", encoding="utf-8")
    with pytest.raises(BuildError, match="找到 0 个"):
        build_release.upstream_image(root, "postgres")


def _write_images(directory: Path, images: dict[str, dict[str, str]]) -> list[Path]:
    """像流水线那样，每个镜像的每个架构一个文件。"""
    paths = []
    for name, by_arch in images.items():
        for arch, digest in by_arch.items():
            path = directory / f"{name}-{arch}.json"
            path.write_text(json.dumps({name: {arch: digest}}), encoding="utf-8")
            paths.append(path)
    return paths


def test_image_files_are_merged(tmp_path: Path) -> None:
    assert build_release.load_images(_write_images(tmp_path, IMAGES)) == IMAGES


def test_incomplete_duplicate_or_broken_image_files_are_rejected(tmp_path: Path) -> None:
    paths = _write_images(tmp_path, IMAGES)
    broken = tmp_path / "broken.json"
    broken.write_text("[]", encoding="utf-8")
    unknown = tmp_path / "unknown.json"
    unknown.write_text(json.dumps({"other": {"amd64": f"sha256:{'0' * 64}"}}), encoding="utf-8")
    for selected in (paths[1:], [*paths, paths[0]], [*paths, broken], [*paths, unknown]):
        with pytest.raises(BuildError):
            build_release.load_images(selected)


# ---------- 签名与核对 ----------


def test_signed_release_passes_verification(release_dir: Path, signing_key: SigningKey) -> None:
    signers = signing_key.allowed_line()
    assert build_release.sign_release(release_dir, signing_key.path, signers).version == VERSION
    assert build_release.verify_release(release_dir, signers).sequence == 12


def test_wrong_key_leaves_no_signature(release_dir: Path, signing_key: SigningKey, other_key: SigningKey) -> None:
    with pytest.raises(SignatureError):
        build_release.sign_release(release_dir, other_key.path, signing_key.allowed_line())
    assert not (release_dir / "manifest.json.sig").exists()


@pytest.mark.parametrize("name", ["bundle.tar.gz", "install.sh", "allowed_signers"])
def test_changed_file_is_not_signed(release_dir: Path, signing_key: SigningKey, name: str) -> None:
    with (release_dir / name).open("ab") as stream:
        stream.write(b"\n")
    with pytest.raises(BuildError):
        build_release.sign_release(release_dir, signing_key.path, signing_key.allowed_line())


def test_extra_file_is_not_signed(release_dir: Path, signing_key: SigningKey) -> None:
    (release_dir / "extra").write_text("", encoding="utf-8")
    with pytest.raises(BuildError, match="多余"):
        build_release.sign_release(release_dir, signing_key.path, signing_key.allowed_line())


def test_changed_manifest_fails_verification(release_dir: Path, signing_key: SigningKey) -> None:
    signers = signing_key.allowed_line()
    build_release.sign_release(release_dir, signing_key.path, signers)
    path = release_dir / "manifest.json"
    path.write_bytes(path.read_bytes().replace(b'"sequence": 12', b'"sequence": 13'))
    with pytest.raises(SignatureError):
        build_release.verify_release(release_dir, signers)


# ---------- 命令行 ----------


def _signers_file(directory: Path, key: SigningKey) -> Path:
    path = directory / "signers"
    path.write_text(key.allowed_line(), encoding="utf-8")
    return path


def test_command_line_builds_signs_verifies_and_plans(
    root: Path, tmp_path: Path, signing_key: SigningKey, capsys: pytest.CaptureFixture[str]
) -> None:
    signers = ["--allowed-signers", str(_signers_file(tmp_path, signing_key))]
    identity = ["--version", VERSION, "--sequence", "12", "--commit", COMMIT]
    images = [str(path) for path in _write_images(tmp_path, IMAGES)]
    output = str(tmp_path / "out")
    build = ["build", "--root", str(root), "--output", output, "--images", *images, "--created-at", CREATED_AT]
    numbers = ["--min-sequence", "5", "--security-sequence", "11", "--notes=-以减号开头"]
    assert build_release.main([*build, *numbers, *identity, *signers]) == 0
    assert build_release.main(["sign", output, "--key", str(signing_key.path), *identity, *signers]) == 0
    assert build_release.main(["verify", output, *identity, *signers]) == 0
    capsys.readouterr()
    plan = ["plan", "--previous", output, "--min-sequence=", "--security", "true", *signers]
    assert build_release.main(plan) == 0
    assert capsys.readouterr().out == "sequence=13\nmin_sequence=5\nsecurity_sequence=13\n"


@pytest.mark.parametrize("command", ["sign", "verify"])
@pytest.mark.parametrize("changed", [("--version", "v9.9.9"), ("--sequence", "13"), ("--commit", "d" * 40)])
def test_replaced_release_is_refused(
    release_dir: Path, tmp_path: Path, signing_key: SigningKey, command: str, changed: tuple[str, str]
) -> None:
    """前面的任务交来的清单不是这次要发布的那一份。"""
    signers = signing_key.allowed_line()
    if command == "verify":
        build_release.sign_release(release_dir, signing_key.path, signers)
    identity = {"--version": VERSION, "--sequence": "12", "--commit": COMMIT} | dict([changed])
    arguments = [command, str(release_dir), *(item for pair in identity.items() for item in pair)]
    if command == "sign":
        arguments += ["--key", str(signing_key.path)]
    arguments += ["--allowed-signers", str(_signers_file(tmp_path, signing_key))]
    assert build_release.main(arguments) == 1
    assert (release_dir / "manifest.json.sig").exists() == (command == "verify")


def test_unverified_previous_manifest_is_refused(
    release_dir: Path, tmp_path: Path, signing_key: SigningKey, other_key: SigningKey
) -> None:
    build_release.sign_release(release_dir, signing_key.path, signing_key.allowed_line())
    signers = str(_signers_file(tmp_path, other_key))
    assert build_release.main(["plan", "--previous", str(release_dir), "--allowed-signers", signers]) == 1
    assert build_release.main(["plan", "--previous", str(tmp_path / "missing"), "--allowed-signers", signers]) == 1


# ---------- 真实仓库 ----------


def test_real_repository_builds_twice_identically(tmp_path: Path, signing_key: SigningKey) -> None:
    outputs = [tmp_path / name for name in ("first", "second")]
    for output in outputs:
        build_release.build_release(ROOT, INPUTS, signing_key.allowed_line(), output)
    for name in build_release.RELEASE_FILE_NAMES:
        assert outputs[0].joinpath(name).read_bytes() == outputs[1].joinpath(name).read_bytes(), name
    names = _bundle_names(outputs[0] / "bundle.tar.gz")
    assert {"compose.yaml", "deploy/deploy.sh", "deploy/lib.sh", "note-cue-node", "allowed_signers"} <= names
    assert {"deploy/compose.node.yaml", "deploy/node/steps.sh", "deploy/node/note-cue-node.service"} <= names
    assert not [name for name in names if name.startswith(("src", "deploy/hub", "deploy/mirror"))]
    subprocess.run(  # noqa: S603
        ["bash", "-n", str(outputs[0] / "install.sh")],  # noqa: S607
        check=True,
        timeout=SUBPROCESS_TIMEOUT_SECONDS,
    )
