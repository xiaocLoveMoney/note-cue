#!/usr/bin/env python3
"""发布工具：生成发布页上的全部文件，并签名、核对。用法见 ``docs/release.md``。

只用标准库，不访问网络，可以在本机离线运行。同样的输入总得到同样的字节。子命令：

- ``plan``：根据上一版的清单算出这一版的序号，输出 ``键=值``，供流水线写进 ``GITHUB_OUTPUT``。
- ``upstream-image``：从 compose 文件取出要复制的官方镜像（带固定摘要）。
- ``platform-digests``：从多架构索引取出每个架构的摘要。
- ``build``：生成 ``bundle.tar.gz``、``install.sh``、``allowed_signers`` 与 ``manifest.json``。
- ``sign``：核对上面的文件，用私钥签清单，再用公钥名单验一遍。
- ``verify``：核对已签名的一整套文件。
"""

import argparse
import gzip
import hashlib
import io
import json
import re
import subprocess
import sys
import tarfile
import tempfile
import zipapp
import zipfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from note_cue_node.consts import (  # noqa: E402 -- 要先把 src 放进搜索路径，发布时不安装本项目
    DEFAULT_IMAGE_PREFIX,
    DEFAULT_RELEASE_BASE_URL,
    PROGRAM_NAME,
    SELF_TEST_OPTION,
    SELF_TEST_TIMEOUT_SECONDS,
)
from note_cue_release.bundle import extract_bundle  # noqa: E402
from note_cue_release.consts import (  # noqa: E402
    ARCHITECTURES,
    BUNDLE_FILE_NAME,
    FILE_NAMES,
    IMAGE_NAMES,
    INSTALL_SCRIPT_FILE_NAME,
    MANIFEST_FILE_NAME,
    MANIFEST_FORMAT,
    SIGNATURE_FILE_NAME,
    SIGNATURE_NAMESPACE,
    SIGNER_IDENTITY,
)
from note_cue_release.errors import ReleaseError  # noqa: E402
from note_cue_release.manifest import (  # noqa: E402
    ReleaseFile,
    ReleaseManifest,
    dump_manifest,
    image_reference,
    parse_manifest,
)
from note_cue_release.patterns import CREATED_AT_FORMAT, IMAGE_DIGEST_PATTERN  # noqa: E402
from note_cue_release.signature import load_verified_manifest, sign_payload  # noqa: E402

EXIT_OK = 0
EXIT_FAILED = 1

ALLOWED_SIGNERS_FILE_NAME = "allowed_signers"
RELEASE_FILE_NAMES = (*FILE_NAMES, ALLOWED_SIGNERS_FILE_NAME, MANIFEST_FILE_NAME)
"""``build`` 生成的文件；签名后再多一个 ``manifest.json.sig``。"""

BASE_COMPOSE = "compose.yaml"
DEPLOY_DIRECTORY = "deploy"
INSTALL_TEMPLATE = "deploy/node/install.template.sh"
ALLOWED_SIGNERS_SOURCE = "deploy/node/allowed_signers"
PROGRAM_PACKAGES = ("note_cue_node", "note_cue_release")
UPSTREAM_COMPOSE_FILES = {"caddy": "deploy/compose.public.yaml", "postgres": BASE_COMPOSE}
"""要复制到发布仓库的官方镜像，以及固定它的摘要的 compose 文件。"""

EXCLUDED_DEPLOY_PATHS = frozenset(
    PurePosixPath(path)
    for path in (
        "deploy/hub",  # 管理后台自己的部署文件
        "deploy/mirror",  # 发布镜像站自己的部署文件，节点用不到
        "deploy/compose.deploy.yaml",  # 在服务器上从源码构建时才用
        "deploy/compose.slots.yaml",  # 由 gen_slots.py 在各台服务器上生成
        ALLOWED_SIGNERS_SOURCE,  # 放在包的最外层
        INSTALL_TEMPLATE,  # 已生成 install.sh
    )
)
IGNORED_NAMES = frozenset({"__pycache__", ".DS_Store"})
SECRET_NAME_PATTERN = re.compile(r"\.env(\..*)?|.*\.(pem|key|p12|pfx|db|sqlite3?)|id_(rsa|ecdsa|ed25519)")

INTERPRETER = "/usr/bin/env -S python3 -I"
PROGRAM_MAIN = "import sys\n\nfrom note_cue_node.cli import main\n\nsys.exit(main(sys.argv[1:]))\n"

# 可复现：时间戳取 zip 能表示的最早时刻，属主一律为 root，权限只分可执行与不可执行
ZIP_TIMESTAMP = (1980, 1, 1, 0, 0, 0)
TAR_TIMESTAMP = int(datetime(*ZIP_TIMESTAMP, tzinfo=UTC).timestamp())
ZIP_UNIX_SYSTEM = 3
ZIP_MODE_SHIFT = 16
GZIP_LEVEL = 9
FILE_MODE = 0o644
EXECUTABLE_MODE = 0o755
EXECUTABLE_BITS = 0o111

PLACEHOLDER_PATTERN = re.compile(r"@@([A-Z_]+)@@")
PLACEHOLDER_MARK = "@@"
BASE_URL_PATTERN = re.compile(r"https://[A-Za-z0-9.-]+(:[0-9]{1,5})?(/[A-Za-z0-9._-]+)*")
"""会写进安装脚本，只放行在 shell 里没有特殊含义的字符。"""
SIGNER_LINE_PATTERN = re.compile(
    re.escape(f'{SIGNER_IDENTITY} namespaces="{SIGNATURE_NAMESPACE}" ') + r"ssh-ed25519 [A-Za-z0-9+/]{68}"
)
UPSTREAM_IMAGE_PATTERN = re.compile(
    r"^ +image: (?P<reference>(?P<name>[a-z0-9]+):(?P<tag>[A-Za-z0-9._-]+)@sha256:[0-9a-f]{64})$", re.MULTILINE
)
SEQUENCE_PATTERN = re.compile(r"[0-9]{1,7}")
TARGET_OS = "linux"
_EMPTY_FILE = ReleaseFile(sha256="0" * hashlib.sha256().digest_size * 2, size=1)


class BuildError(Exception):
    """输入不合格，不能生成发布物。"""


@dataclass(frozen=True)
class BundleMember:
    """发布包里的一个文件。"""

    content: bytes
    is_executable: bool = False


@dataclass(frozen=True)
class ReleaseInputs:
    """生成一次发布所需的全部输入。"""

    version: str
    sequence: int
    min_sequence: int
    security_sequence: int
    commit: str
    created_at: datetime
    images: Mapping[str, Mapping[str, str]]
    """镜像名 → 架构 → 摘要。"""
    notes: str = ""
    image_prefix: str = DEFAULT_IMAGE_PREFIX
    release_base_url: str = DEFAULT_RELEASE_BASE_URL


# ---------- 序号 ----------


def plan_release(previous: ReleaseManifest | None, min_sequence: str, *, is_security: bool) -> dict[str, int]:
    """算出这一版的三个序号。

    Args:
        previous: 上一版的清单，已验签；第一版为 ``None``。
        min_sequence: 最低可升级版本的序号；空串表示沿用上一版的，第一版为 0。
        is_security: 这一版是否包含安全更新。

    Returns:
        ``sequence``、``min_sequence``、``security_sequence``。

    Raises:
        BuildError: ``min_sequence`` 不是数字，或不小于这一版的序号。
    """
    sequence = 1 if previous is None else previous.sequence + 1
    inherited_min = 0 if previous is None else previous.min_sequence
    inherited_security = 0 if previous is None else previous.security_sequence
    if min_sequence and not SEQUENCE_PATTERN.fullmatch(min_sequence):
        raise BuildError("min_sequence 必须是非负整数，或留空")
    minimum = int(min_sequence) if min_sequence else inherited_min
    if minimum >= sequence:
        raise BuildError(f"min_sequence（{minimum}）必须小于这一版的序号（{sequence}）")
    return {
        "sequence": sequence,
        "min_sequence": minimum,
        "security_sequence": sequence if is_security else inherited_security,
    }


# ---------- 镜像 ----------


def upstream_image(root: Path, name: str) -> tuple[str, str]:
    """从 compose 文件取出官方镜像的完整引用与标签。

    Raises:
        BuildError: 文件里没有固定摘要的这个镜像，或有多个不同的。
    """
    path = root / UPSTREAM_COMPOSE_FILES[name]
    found = {
        (match["reference"], match["tag"])
        for match in UPSTREAM_IMAGE_PATTERN.finditer(path.read_text(encoding="utf-8"))
        if match["name"] == name
    }
    if len(found) != 1:
        raise BuildError(f"{path} 里应当恰好有一个固定了摘要的 {name} 镜像，找到 {len(found)} 个")
    return found.pop()


def platform_digests(index: bytes) -> dict[str, str]:
    """从多架构索引（``imagetools inspect --raw`` 的输出）取出每个架构的镜像摘要。

    Raises:
        BuildError: 不是索引，或某个架构没有、有多个镜像。
    """
    digests: dict[str, str] = {}
    try:
        for entry in json.loads(index)["manifests"]:
            platform = entry.get("platform", {})
            arch = platform.get("architecture")
            if platform.get("os") != TARGET_OS or arch not in ARCHITECTURES:
                continue
            if arch in digests:
                raise BuildError(f"索引里有多个 {arch} 镜像")
            digests[arch] = entry["digest"]
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        raise BuildError(f"不是多架构镜像索引：{type(error).__name__}") from error
    missing = [arch for arch in ARCHITECTURES if not IMAGE_DIGEST_PATTERN.fullmatch(str(digests.get(arch)))]
    if missing:
        raise BuildError(f"索引里没有这些架构的镜像：{'、'.join(missing)}")
    return digests


def load_images(paths: Sequence[Path]) -> dict[str, dict[str, str]]:
    """合并若干 ``{"镜像名": {"架构": "摘要"}}`` 文件。

    Raises:
        BuildError: 读不懂、同一个镜像的同一架构出现两次，或缺镜像、缺架构、多出不认识的。
    """
    images: dict[str, dict[str, str]] = {}
    for path in paths:
        try:
            document = json.loads(path.read_bytes())
            entries = [(name, arch, digest) for name, by_arch in document.items() for arch, digest in by_arch.items()]
        except (ValueError, AttributeError) as error:
            raise BuildError(f"镜像摘要文件读不懂：{path}") from error
        for name, arch, digest in entries:
            if arch in images.setdefault(name, {}):
                raise BuildError(f"{name} 的 {arch} 摘要出现了两次")
            images[name][arch] = digest
    expected = {(name, arch) for name in IMAGE_NAMES for arch in ARCHITECTURES}
    actual = {(name, arch) for name, by_arch in images.items() for arch in by_arch}
    if actual != expected:
        difference = "、".join(f"{name}/{arch}" for name, arch in sorted(actual ^ expected))
        raise BuildError(f"镜像摘要不齐或有多余的：{difference}")
    return images


# ---------- 公钥名单与安装脚本 ----------


def normalize_allowed_signers(text: str) -> str:
    """去掉注释与空行，逐行核对格式。

    结果会写进安装脚本，所以只放行固定的写法，不接受 OpenSSH 允许的其他选项与行尾注释。

    Raises:
        BuildError: 一把公钥都没有，或某一行不是约定的写法。
    """
    lines = [line.strip() for line in text.splitlines()]
    lines = [line for line in lines if line and not line.startswith("#")]
    if not lines:
        raise BuildError(f"{ALLOWED_SIGNERS_FILE_NAME} 里还没有公钥，见 docs/release.md")
    for number, line in enumerate(lines, start=1):
        if not SIGNER_LINE_PATTERN.fullmatch(line):
            raise BuildError(f"{ALLOWED_SIGNERS_FILE_NAME} 第 {number} 把公钥的写法不对，见 docs/release.md")
    return "\n".join(lines)


def render_install_script(template: str, values: Mapping[str, str]) -> bytes:
    """把模板里的占位符换成实际内容，每个占位符都必须出现。

    Raises:
        BuildError: 模板缺少占位符、有不认识的占位符，或换完还留有 ``@@``。
    """
    names = set(PLACEHOLDER_PATTERN.findall(template))
    if names != set(values):
        raise BuildError(f"安装脚本模板的占位符对不上：{'、'.join(sorted(names ^ set(values)))}")
    # 一次替换完，换进去的内容不会再被当成占位符
    script = PLACEHOLDER_PATTERN.sub(lambda match: values[match[1]], template)
    if PLACEHOLDER_MARK in script:
        raise BuildError(f"安装脚本里还留有 {PLACEHOLDER_MARK}")
    return script.encode()


# ---------- 更新程序与发布包 ----------


def build_program(source: Path) -> bytes:
    """把更新程序打成单个可执行文件。

    Args:
        source: 含 ``PROGRAM_PACKAGES`` 的源码目录。

    Raises:
        BuildError: 缺少某个包，或包里有 ``.py`` 以外的文件。
    """
    archive = io.BytesIO()
    # 不压缩：外层的发布包会压缩，而且结果不随 zlib 版本变化
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_STORED) as output:
        _write_zip_member(output, "__main__.py", PROGRAM_MAIN.encode())
        for package in PROGRAM_PACKAGES:
            if not (source / package / "__init__.py").is_file():
                raise BuildError(f"缺少源码包：{source / package}")
            for name, member in _collect_files(source, package).items():
                if PurePosixPath(name).suffix != ".py":
                    raise BuildError(f"更新程序里只能有 .py 文件：{name}")
                _write_zip_member(output, name, member.content)
    archive.seek(0)
    program = io.BytesIO()
    zipapp.create_archive(archive, program, interpreter=INTERPRETER)
    return program.getvalue()


def self_test(program: bytes) -> None:
    """运行一次 ``--self-test``，确认打出来的文件能用。

    Raises:
        BuildError: 没有通过，或超时。
    """
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / PROGRAM_NAME
        path.write_bytes(program)
        try:
            subprocess.run(  # noqa: S603 -- 参数列表，不经 shell
                [sys.executable, "-I", str(path), SELF_TEST_OPTION],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=SELF_TEST_TIMEOUT_SECONDS,
                check=True,
            )
        except subprocess.CalledProcessError as error:
            raise BuildError(f"更新程序自检没有通过：{error.stderr.decode(errors='replace').strip()}") from error
        except subprocess.TimeoutExpired as error:
            raise BuildError("更新程序自检超时") from error


def bundle_members(root: Path, allowed_signers: str) -> dict[str, BundleMember]:
    """收集发布包的全部文件：``compose.yaml``、``deploy/``、更新程序与公钥名单。

    Args:
        root: 仓库根目录。
        allowed_signers: 整理过的公钥名单。

    Raises:
        BuildError: 有符号链接、看起来是密钥或数据库的文件，或缺少必需的文件。
    """
    compose = root / BASE_COMPOSE
    if not compose.is_file():
        raise BuildError(f"缺少 {compose}")
    program = build_program(root / "src")
    self_test(program)
    return {
        BASE_COMPOSE: BundleMember(compose.read_bytes()),
        **_collect_files(root, DEPLOY_DIRECTORY, EXCLUDED_DEPLOY_PATHS),
        PROGRAM_NAME: BundleMember(program, is_executable=True),
        ALLOWED_SIGNERS_FILE_NAME: BundleMember(f"{allowed_signers}\n".encode()),
    }


def build_bundle(members: Mapping[str, BundleMember]) -> bytes:
    """打成 ``bundle.tar.gz``：成员排序，时间戳、属主、权限与 gzip 头固定。"""
    directories = {parent for name in members for parent in PurePosixPath(name).parents if parent.name}
    output = io.BytesIO()
    with (
        gzip.GzipFile(filename="", mode="wb", compresslevel=GZIP_LEVEL, fileobj=output, mtime=0) as compressed,
        tarfile.open(fileobj=compressed, mode="w", format=tarfile.USTAR_FORMAT) as archive,
    ):
        for name in sorted({*members, *map(str, directories)}):
            info = tarfile.TarInfo(name)
            info.mtime = TAR_TIMESTAMP
            info.uname = info.gname = "root"
            member = members.get(name)
            if member is None:
                info.type = tarfile.DIRTYPE
                info.mode = EXECUTABLE_MODE
                archive.addfile(info)
                continue
            info.size = len(member.content)
            info.mode = EXECUTABLE_MODE if member.is_executable else FILE_MODE
            archive.addfile(info, io.BytesIO(member.content))
    return output.getvalue()


def _collect_files(
    root: Path, directory: str, excluded: frozenset[PurePosixPath] = frozenset()
) -> dict[str, BundleMember]:
    """读出 ``root/directory`` 下的全部文件，键是相对 ``root`` 的路径，已排序。"""
    base = root / directory
    if not base.is_dir():
        raise BuildError(f"缺少目录 {base}")
    files: dict[str, BundleMember] = {}
    for path in sorted(base.rglob("*")):
        name = PurePosixPath(path.relative_to(root).as_posix())
        if IGNORED_NAMES.intersection(name.parts) or excluded.intersection((name, *name.parents)):
            continue
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise BuildError(f"发布包里只能有普通文件与目录：{name}")
        if path.is_dir():
            continue
        if SECRET_NAME_PATTERN.fullmatch(path.name):
            raise BuildError(f"看起来是密钥或数据库，不能放进发布包：{name}")
        files[str(name)] = BundleMember(path.read_bytes(), bool(path.stat().st_mode & EXECUTABLE_BITS))
    return files


def _write_zip_member(archive: zipfile.ZipFile, name: str, content: bytes) -> None:
    info = zipfile.ZipInfo(name, date_time=ZIP_TIMESTAMP)
    info.create_system = ZIP_UNIX_SYSTEM
    info.external_attr = FILE_MODE << ZIP_MODE_SHIFT
    archive.writestr(info, content)


# ---------- 整套发布物 ----------


def build_release(root: Path, inputs: ReleaseInputs, allowed_signers: str, output: Path) -> ReleaseManifest:
    """生成发布页上除签名以外的全部文件。

    Args:
        root: 仓库根目录。
        inputs: 版本、序号、镜像摘要等。
        allowed_signers: ``deploy/node/allowed_signers`` 的内容。
        output: 输出目录，不存在就新建，存在时必须是空的。

    Returns:
        写进 ``manifest.json`` 的清单。

    Raises:
        BuildError: 输入不合格。
        ReleaseError: 清单格式不对，或生成的发布包通不过节点上的解包检查。
        OSError: 读写文件失败。
    """
    signers = normalize_allowed_signers(allowed_signers)
    if not BASE_URL_PATTERN.fullmatch(inputs.release_base_url):
        raise BuildError("发布页网址要以 https:// 开头，末尾不带斜杠")
    draft = _draft_manifest(inputs)
    script = render_install_script(
        (root / INSTALL_TEMPLATE).read_text(encoding="utf-8"),
        {
            "VERSION": inputs.version,
            "SEQUENCE": str(inputs.sequence),
            "RELEASE_BASE_URL": inputs.release_base_url,
            "IMAGE_PREFIX": inputs.image_prefix,
            "ALLOWED_SIGNERS": signers,
        },
    )
    contents = {
        BUNDLE_FILE_NAME: build_bundle(bundle_members(root, signers)),
        INSTALL_SCRIPT_FILE_NAME: script,
    }
    manifest = replace(draft, files=MappingProxyType({name: _describe(contents[name]) for name in FILE_NAMES}))
    contents[ALLOWED_SIGNERS_FILE_NAME] = f"{signers}\n".encode()
    contents[MANIFEST_FILE_NAME] = dump_manifest(manifest)

    output.mkdir(parents=True, exist_ok=True)
    if any(output.iterdir()):
        raise BuildError(f"输出目录不是空的：{output}")
    for name, content in contents.items():
        (output / name).write_bytes(content)
    with tempfile.TemporaryDirectory() as directory:
        extract_bundle(output / BUNDLE_FILE_NAME, Path(directory) / "bundle")
    return manifest


def _draft_manifest(inputs: ReleaseInputs) -> ReleaseManifest:
    """先用占位的文件信息生成清单，借它的规则核对全部输入，再把输入写进安装脚本。"""
    draft = ReleaseManifest(
        format=MANIFEST_FORMAT,
        version=inputs.version,
        sequence=inputs.sequence,
        min_sequence=inputs.min_sequence,
        security_sequence=inputs.security_sequence,
        commit=inputs.commit,
        created_at=inputs.created_at,
        images=inputs.images,
        files=dict.fromkeys(FILE_NAMES, _EMPTY_FILE),
        notes=inputs.notes,
    )
    dump_manifest(draft)
    try:
        for name in IMAGE_NAMES:
            image_reference(draft, name, ARCHITECTURES[0], inputs.image_prefix)
    except ValueError as error:
        raise BuildError(str(error)) from error
    return draft


def _describe(content: bytes) -> ReleaseFile:
    return ReleaseFile(sha256=hashlib.sha256(content).hexdigest(), size=len(content))


def check_files(directory: Path, manifest: ReleaseManifest, allowed_signers: str) -> None:
    """核对目录里的文件与清单、与仓库里的公钥名单一致，没有多余的文件。

    Raises:
        BuildError: 有一项不一致。
    """
    names = {path.name for path in directory.iterdir()}
    if names - {SIGNATURE_FILE_NAME} != set(RELEASE_FILE_NAMES):
        raise BuildError(f"{directory} 里的文件不齐或有多余的：{'、'.join(sorted(names))}")
    for name, expected in manifest.files.items():
        if _describe((directory / name).read_bytes()) != expected:
            raise BuildError(f"{name} 与清单里的校验值不符")
    signers = f"{normalize_allowed_signers(allowed_signers)}\n".encode()
    if (directory / ALLOWED_SIGNERS_FILE_NAME).read_bytes() != signers:
        raise BuildError(f"{ALLOWED_SIGNERS_FILE_NAME} 与仓库里的不一致")


def sign_release(directory: Path, key_path: Path, allowed_signers: str) -> ReleaseManifest:
    """签清单并立即验一遍，通过后写出 ``manifest.json.sig``。

    Raises:
        BuildError: 文件与清单不一致。
        ReleaseError: 私钥不可用，或与公钥名单对不上；此时不写签名文件。
    """
    raw = (directory / MANIFEST_FILE_NAME).read_bytes()
    check_files(directory, parse_manifest(raw), allowed_signers)
    signature = sign_payload(raw, key_path)
    manifest = load_verified_manifest(raw, signature, normalize_allowed_signers(allowed_signers))
    (directory / SIGNATURE_FILE_NAME).write_bytes(signature)
    return manifest


def verify_release(directory: Path, allowed_signers: str) -> ReleaseManifest:
    """核对一整套已签名的发布物。

    Raises:
        BuildError: 文件与清单不一致。
        ReleaseError: 签名不对，或清单格式不对。
        OSError: 缺少清单或签名。
    """
    manifest = load_verified_manifest(
        (directory / MANIFEST_FILE_NAME).read_bytes(),
        (directory / SIGNATURE_FILE_NAME).read_bytes(),
        normalize_allowed_signers(allowed_signers),
    )
    check_files(directory, manifest, allowed_signers)
    return manifest


# ---------- 命令行 ----------


def _boolean(value: str) -> bool:
    choices = {"true": True, "false": False}
    if value not in choices:
        raise argparse.ArgumentTypeError("只能是 true 或 false")
    return choices[value]


def _timestamp(value: str) -> datetime:
    try:
        return datetime.strptime(value, CREATED_AT_FORMAT).replace(tzinfo=UTC)
    except ValueError as error:
        raise argparse.ArgumentTypeError("时间要写成 2027-01-10T08:00:00Z") from error


def _run_plan(arguments: argparse.Namespace) -> None:
    previous = None
    if arguments.previous is not None:
        previous = load_verified_manifest(
            (arguments.previous / MANIFEST_FILE_NAME).read_bytes(),
            (arguments.previous / SIGNATURE_FILE_NAME).read_bytes(),
            normalize_allowed_signers(arguments.allowed_signers.read_text(encoding="utf-8")),
        )
    plan = plan_release(previous, arguments.min_sequence, is_security=arguments.security)
    for key, value in plan.items():
        print(f"{key}={value}")  # rule-ignore 命令行工具的标准输出，由发布流水线读取


def _run_upstream_image(arguments: argparse.Namespace) -> None:
    reference, tag = upstream_image(arguments.root, arguments.name)
    print(f"reference={reference}")  # rule-ignore 命令行工具的输出
    print(f"tag={tag}")  # rule-ignore 命令行工具的输出


def _run_platform_digests(arguments: argparse.Namespace) -> None:
    print(json.dumps({arguments.name: platform_digests(sys.stdin.buffer.read())}))  # rule-ignore 命令行工具的输出


def _run_build(arguments: argparse.Namespace) -> None:
    inputs = ReleaseInputs(
        version=arguments.version,
        sequence=arguments.sequence,
        min_sequence=arguments.min_sequence,
        security_sequence=arguments.security_sequence,
        commit=arguments.commit,
        created_at=arguments.created_at,
        images=load_images(arguments.images),
        notes=arguments.notes,
        image_prefix=arguments.image_prefix,
        release_base_url=arguments.release_base_url,
    )
    signers = arguments.allowed_signers.read_text(encoding="utf-8")
    _print_summary(build_release(arguments.root, inputs, signers, arguments.output))


def _run_sign(arguments: argparse.Namespace) -> None:
    _require_expected(parse_manifest((arguments.directory / MANIFEST_FILE_NAME).read_bytes()), arguments)
    signers = arguments.allowed_signers.read_text(encoding="utf-8")
    _print_summary(sign_release(arguments.directory, arguments.key, signers))


def _run_verify(arguments: argparse.Namespace) -> None:
    manifest = verify_release(arguments.directory, arguments.allowed_signers.read_text(encoding="utf-8"))
    _require_expected(manifest, arguments)
    _print_summary(manifest)


def _require_expected(manifest: ReleaseManifest, arguments: argparse.Namespace) -> None:
    """清单由前面的任务生成，核对它确实是这次要发布的版本。"""
    expected = (arguments.version, arguments.sequence, arguments.commit)
    if (manifest.version, manifest.sequence, manifest.commit) != expected:
        raise BuildError("清单里的版本、序号或提交与这次发布不一致")


def _print_summary(manifest: ReleaseManifest) -> None:
    print(f"版本 {manifest.version}，序号 {manifest.sequence}，提交 {manifest.commit}")  # rule-ignore 命令行工具的输出
    print(  # rule-ignore 命令行工具的输出
        f"最低可升级序号 {manifest.min_sequence}，最近一次安全更新的序号 {manifest.security_sequence}"
    )
    for name, file in manifest.files.items():
        print(f"{file.sha256}  {name}（{file.size} 字节）")  # rule-ignore 命令行工具的输出


def _create_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="生成、签名、核对 note-cue 的发布物")
    commands = parser.add_subparsers(required=True, metavar="<命令>")

    def add_command(name: str, handler: Any, description: str) -> argparse.ArgumentParser:
        command = commands.add_parser(name, help=description, description=description)
        command.set_defaults(handler=handler)
        command.add_argument("--root", type=Path, default=ROOT, help="仓库根目录")
        return command

    def add_signers(command: argparse.ArgumentParser) -> None:
        command.add_argument("--allowed-signers", type=Path, default=ROOT / ALLOWED_SIGNERS_SOURCE, help="公钥名单")

    def add_identity(command: argparse.ArgumentParser) -> None:
        command.add_argument("--version", required=True, help="版本号，如 v1.4.0")
        command.add_argument("--sequence", type=int, required=True, help="这一版的序号")
        command.add_argument("--commit", required=True, help="40 位提交哈希")

    plan = add_command("plan", _run_plan, "算出这一版的序号")
    plan.add_argument("--previous", type=Path, help="上一版的 manifest.json 与签名所在目录；第一版不传")
    plan.add_argument("--min-sequence", default="", help="最低可升级版本的序号，留空沿用上一版")
    plan.add_argument("--security", type=_boolean, default=False, help="是否包含安全更新：true 或 false")
    add_signers(plan)

    upstream = add_command("upstream-image", _run_upstream_image, "取出要复制的官方镜像")
    upstream.add_argument("name", choices=sorted(UPSTREAM_COMPOSE_FILES))

    digests = add_command("platform-digests", _run_platform_digests, "从标准输入的多架构索引取出各架构的摘要")
    digests.add_argument("name", choices=IMAGE_NAMES)

    build = add_command("build", _run_build, "生成发布页上除签名以外的文件")
    add_identity(build)
    build.add_argument("--min-sequence", type=int, required=True, help="最低可升级版本的序号")
    build.add_argument("--security-sequence", type=int, required=True, help="最近一次安全更新的序号")
    build.add_argument("--created-at", type=_timestamp, required=True, help="发布时间，如 2027-01-10T08:00:00Z")
    build.add_argument("--images", type=Path, nargs="+", required=True, help="镜像摘要文件（JSON），可以有多个")
    build.add_argument("--notes", default="", help="给用户看的更新说明，纯文本")
    build.add_argument("--image-prefix", default=DEFAULT_IMAGE_PREFIX, help="镜像仓库前缀")
    build.add_argument("--release-base-url", default=DEFAULT_RELEASE_BASE_URL, help="发布页网址")
    build.add_argument("--output", type=Path, required=True, help="输出目录，必须是空的")
    add_signers(build)

    sign = add_command("sign", _run_sign, "签清单并验一遍")
    sign.add_argument("directory", type=Path, help="build 的输出目录")
    sign.add_argument("--key", type=Path, required=True, help="不带口令的 OpenSSH 私钥文件")
    add_identity(sign)
    add_signers(sign)

    verify = add_command("verify", _run_verify, "核对已签名的发布物")
    verify.add_argument("directory", type=Path, help="发布物所在目录")
    add_identity(verify)
    add_signers(verify)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """命令行入口，返回退出码：0 成功，1 失败；用法错误由 ``argparse`` 以 2 退出。"""
    arguments = _create_parser().parse_args(argv)
    try:
        arguments.handler(arguments)
    except (BuildError, ReleaseError, OSError, UnicodeDecodeError) as error:
        print(f"build_release: {error}", file=sys.stderr)  # rule-ignore 命令行工具的输出
        return EXIT_FAILED
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
