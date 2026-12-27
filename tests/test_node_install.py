"""节点安装脚本 ``deploy/node/install.template.sh`` 与 systemd 单元。

不需要 root 的部分在这里测：把渲染后的脚本去掉最后一行 ``main "$@"``，再单独调用其中的函数。
需要 root 与 apt 的部分在容器里演练，见 ``docs/design/multi-user/D4-p4b-report.md``。
"""

import hashlib
import io
import json
import re
import secrets
import shlex
import shutil
import subprocess
import tarfile
from configparser import ConfigParser
from dataclasses import dataclass
from pathlib import Path

import pytest

from note_cue_node.consts import (
    CHECK_INTERVAL_MINUTES,
    CHECK_JITTER_MINUTES,
    DEPLOY_STOP_GRACE_SECONDS,
    DEPLOY_TIMEOUT_SECONDS,
    PROGRAM_PATH,
    STATE_DIR,
)
from note_cue_release.consts import (
    BUNDLE_FILE_NAME,
    MAX_BUNDLE_BYTES,
    MAX_MANIFEST_BYTES,
    MAX_SIGNATURE_BYTES,
    SIGNATURE_NAMESPACE,
    SIGNER_IDENTITY,
)
from note_cue_release.manifest import is_image_prefix
from note_cue_release.signature import sign_payload

ROOT = Path(__file__).parents[1]
NODE_DIR = ROOT / "deploy/node"
TEMPLATE = (NODE_DIR / "install.template.sh").read_text(encoding="utf-8")
LAST_LINE = '\nmain "$@"\n'
PLACEHOLDERS = {"VERSION", "SEQUENCE", "RELEASE_BASE_URL", "IMAGE_PREFIX", "ALLOWED_SIGNERS"}
VERSION, SEQUENCE = "v0.0.1", 7
HUB_URL = "https://hub.example.com"
RELEASE_BASE_URL = "https://example.com/releases"
IMAGE_PREFIX = "registry.example.com/notecue"
TOKEN_BYTES = 32
TIMEOUT_SECONDS = 60
EXIT_USAGE = 64
NODE_DEPLOY_DIR = "/opt/note-cue"
WATCHDOG = "note-cue-slot-watchdog"
PRIVATE_FILE_MODE = 0o600
OLD_DIR = "/srv/old-note-cue"
MIRROR_URL = "https://mirror.example.com/releases"
MIRROR_PREFIX = "mirror.example.com:5000/notecue"
# 有的测试机在 /usr/bin 里就有 docker，去不掉，只能让脚本看不见它
WITHOUT_DOCKER = 'command() { [[ "$2" != docker ]] && builtin command "$@"; }'
UNBRACED_VARIABLE = re.compile(r"\$[A-Za-z0-9_]+[^\x00-\x7f]")


def _run(command: list[str], *, stdin: str = "", **options: object) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 -- 列表参数，固定跑仓库里的脚本
        command, input=stdin, capture_output=True, text=True, timeout=TIMEOUT_SECONDS, check=False, **options
    )


@dataclass
class Installer:
    """渲染好的安装脚本，路径常量都指向临时目录。"""

    base: Path
    key: Path

    @property
    def work(self) -> Path:
        """脚本的临时目录，下载的文件放在这里。"""
        return self.base / "work"

    def source(self) -> str:
        """渲染后的脚本全文。"""
        public_key = self.key.with_suffix(".pub").read_text(encoding="utf-8").split()
        signer = f'{SIGNER_IDENTITY} namespaces="{SIGNATURE_NAMESPACE}" {public_key[0]} {public_key[1]}'
        values = {
            "VERSION": VERSION,
            "SEQUENCE": str(SEQUENCE),
            "RELEASE_BASE_URL": RELEASE_BASE_URL,
            "IMAGE_PREFIX": IMAGE_PREFIX,
            "ALLOWED_SIGNERS": signer,
        }
        return re.sub("@@([A-Z_]+)@@", lambda match: values[match[1]], TEMPLATE)

    def call(self, commands: str, *, stdin: str = "") -> subprocess.CompletedProcess[str]:
        """载入全部函数后执行 ``commands``。"""
        text = self.source().removesuffix(LAST_LINE)
        for name, path in {
            "DEPLOY_DIR": "deploy",
            "STATE_DIR": "state",
            "LOG_DIR": ".",
            "PROGRAM": "program",
            "OS_RELEASE_FILE": "os-release",
            "MEMINFO_FILE": "meminfo",
            "SYSTEMD_MARK": "systemd",
            "UNIT_DIR": "units",
            "CONFIG_DIR": "config",
            "CA_FILE": "ca.crt",
        }.items():
            text, count = re.subn(rf'readonly {name}="[^"]*"', f'readonly {name}="{self.base / path}"', text)
            assert count == 1, name
        text = text.replace("(/proc/net/tcp /proc/net/tcp6)", f'("{self.base}/tcp" "{self.base}/tcp6")')
        script = self.base / "functions.sh"
        script.write_text(f'{text}\nwork_dir="{self.work}"\nhub_url="{HUB_URL}"\n{commands}\n', encoding="utf-8")
        environment = {"PATH": f"{self.base}/bin:/usr/bin:/bin:/usr/sbin:/sbin"}
        return _run(["/bin/bash", str(script)], stdin=stdin, env=environment)

    def write_release(self, members: dict[str, bytes | None], **changes: object) -> None:
        """在临时目录里放好已签名的清单与发布包；成员内容为空值时写成符号链接。"""
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
            for name, content in members.items():
                member = tarfile.TarInfo(name)
                if content is None:
                    member.type, member.linkname = tarfile.SYMTYPE, "/etc/passwd"
                    archive.addfile(member)
                    continue
                member.size = len(content)
                archive.addfile(member, io.BytesIO(content))
        bundle = buffer.getvalue()
        manifest = {
            "version": VERSION,
            "sequence": SEQUENCE,
            "files": {BUNDLE_FILE_NAME: {"sha256": hashlib.sha256(bundle).hexdigest(), "size": len(bundle)}},
            **changes,
        }
        raw = json.dumps(manifest).encode()
        (self.work / "bundle.tar.gz").write_bytes(bundle)
        (self.work / "manifest.json").write_bytes(raw)
        (self.work / "manifest.json.sig").write_bytes(sign_payload(raw, self.key))


@pytest.fixture(scope="module")
def signing_key(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """运行时生成的签名密钥。"""
    tool = shutil.which("ssh-keygen")
    assert tool is not None
    key = tmp_path_factory.mktemp("key") / "release"
    completed = _run([tool, "-q", "-t", "ed25519", "-N", "", "-C", "", "-f", str(key)])
    assert completed.returncode == 0, completed.stderr
    return key


@pytest.fixture
def installer(tmp_path: Path, signing_key: Path) -> Installer:
    """一台合格的服务器：Debian 13、内存够、没有程序占用端口。"""
    for name in ("work", "deploy", "state", "systemd", "bin"):
        (tmp_path / name).mkdir()
    (tmp_path / "os-release").write_text('ID=debian\nVERSION_ID="13"\nVERSION_CODENAME=trixie\n', encoding="utf-8")
    (tmp_path / "meminfo").write_text("MemTotal:        2000000 kB\nMemFree: 1 kB\n", encoding="utf-8")
    header = "  sl  local_address rem_address   st\n"
    (tmp_path / "tcp").write_text(f"{header}   0: 0100007F:1F90 00000000:0000 0A\n", encoding="utf-8")
    (tmp_path / "tcp6").write_text(header, encoding="utf-8")
    uname = tmp_path / "bin/uname"
    uname.write_text("#!/bin/sh\necho ${FAKE_ARCH:-aarch64}\n", encoding="utf-8")
    uname.chmod(0o755)
    return Installer(tmp_path, signing_key)


def _assert_failure(completed: subprocess.CompletedProcess[str], reason: str) -> None:
    assert completed.returncode == 1, completed.stderr
    assert re.search(rf"失败：.*{reason}.*。下一步：.+", completed.stderr), completed.stderr


# ---------- 模板 ----------


def test_placeholders_match_the_agreement() -> None:
    assert set(re.findall("@@([A-Z_]+)@@", TEMPLATE)) == PLACEHOLDERS
    assert TEMPLATE.endswith(LAST_LINE), "只有最后一行会执行，下载不完整时什么都不做"
    assert UNBRACED_VARIABLE.findall(TEMPLATE) == []


def test_limits_match_the_release_format() -> None:
    assert f"MAX_MANIFEST_BYTES={MAX_MANIFEST_BYTES}\n" in TEMPLATE
    assert f"MAX_SIGNATURE_BYTES={MAX_SIGNATURE_BYTES}\n" in TEMPLATE
    assert f"MAX_BUNDLE_BYTES=$(({MAX_BUNDLE_BYTES // 1024 // 1024} * 1024 * 1024))\n" in TEMPLATE
    assert f'SIGNER_IDENTITY="{SIGNER_IDENTITY}"' in TEMPLATE
    assert f'SIGNATURE_NAMESPACE="{SIGNATURE_NAMESPACE}"' in TEMPLATE


def test_rendered_script_passes_shellcheck(installer: Installer) -> None:
    shellcheck = shutil.which("shellcheck")
    if shellcheck is None:
        pytest.skip("没有安装 shellcheck")
    completed = _run([shellcheck, "-"], stdin=installer.source())
    assert completed.returncode == 0, completed.stdout


@pytest.mark.parametrize(
    "arguments",
    [
        [],
        ["http://hub.example.com"],
        ["https://a b"],
        [HUB_URL, "extra"],
        [HUB_URL, "--unknown", "x"],
        [HUB_URL, "--release-base-url"],
        [HUB_URL, "--release-base-url", "http://mirror.example.com"],
        [HUB_URL, "--image-prefix", "Registry.example.com/x"],
        [HUB_URL, "--image-prefix", ""],
        [HUB_URL, "--adopt", "relative/path"],
        [HUB_URL, "--check"],
        [HUB_URL, "--rehearse"],
        [HUB_URL, "--owner-username", "someone"],
        [HUB_URL, "--adopt", "/srv/old", "--check", "--rehearse"],
    ],
)
def test_usage(installer: Installer, arguments: list[str]) -> None:
    script = installer.base / "install.sh"
    script.write_text(installer.source(), encoding="utf-8")
    completed = _run(["/bin/bash", str(script), *arguments])
    assert completed.returncode == EXIT_USAGE
    assert "用法" in completed.stderr


# ---------- 检查服务器 ----------


def test_supported_server_passes(installer: Installer) -> None:
    completed = installer.call("check_system; check_memory; check_ports")
    assert (completed.returncode, completed.stderr) == (0, "")


@pytest.mark.parametrize(
    ("system", "version", "is_supported"),
    [
        ("ubuntu", "22.04", True),
        ("ubuntu", "24.04", True),
        ("debian", "12", True),
        ("ubuntu", "20.04", False),
        ("debian", "11", False),
        ("ubuntu", "25.10", False),
        ("centos", "9", False),
    ],
)
def test_operating_systems(installer: Installer, system: str, version: str, is_supported: bool) -> None:
    (installer.base / "os-release").write_text(f'ID={system}\nVERSION_ID="{version}"\n', encoding="utf-8")
    completed = installer.call("check_system")
    if is_supported:
        assert completed.returncode == 0, completed.stderr
    else:
        _assert_failure(completed, "不支持这个系统")


@pytest.mark.parametrize("has_docker", [True, False])
def test_ubuntu_26_needs_an_installed_docker(installer: Installer, has_docker: bool) -> None:
    (installer.base / "os-release").write_text('ID=ubuntu\nVERSION_ID="26.04"\n', encoding="utf-8")
    if has_docker:
        completed = installer.call("docker() { :; }; check_system")
        assert completed.returncode == 0, completed.stderr
        return
    _assert_failure(installer.call(f"{WITHOUT_DOCKER}; check_system"), "先自己装好 Docker")


def test_unsupported_servers(installer: Installer) -> None:
    _assert_failure(installer.call("export FAKE_ARCH=riscv64; check_system"), "不支持这种 CPU")
    (installer.base / "systemd").rmdir()
    _assert_failure(installer.call("check_system"), "systemd")
    (installer.base / "meminfo").write_text("MemTotal: 1000000 kB\n", encoding="utf-8")
    _assert_failure(installer.call("check_memory"), "内存只有 976 MB")


@pytest.mark.parametrize(
    ("line", "is_used"),
    [
        ("0: 00000000:0050 00000000:0000 0A", True),
        ("0: 00000000000000000000000000000000:01BB 00000000000000000000000000000000:0000 0A", True),
        ("0: 0100007F:0050 0100007F:9C40 01", False),
        ("0: 00000000:0051 00000000:0000 0A", False),
    ],
)
def test_occupied_ports(installer: Installer, line: str, is_used: bool) -> None:
    with (installer.base / "tcp6").open("a", encoding="utf-8") as table:
        table.write(f"   {line}\n")
    completed = installer.call("check_ports")
    if is_used:
        _assert_failure(completed, "端口已经被别的程序占用")
    else:
        assert completed.returncode == 0, completed.stderr


@pytest.mark.parametrize(
    ("version", "is_enough"),
    [("2.24.4", True), ("2.24.10", True), ("5.4.0", True), ("2.24.3", False), ("2.9.0", False), ("", False)],
)
def test_version_comparison(installer: Installer, version: str, is_enough: bool) -> None:
    completed = installer.call(f'is_version_at_least "{version}" "$MIN_COMPOSE_VERSION"')
    assert (completed.returncode == 0) is is_enough


@pytest.mark.parametrize(("highest", "is_accepted"), [(SEQUENCE, True), (SEQUENCE + 1, False)])
def test_older_script_does_not_replace_newer_program(installer: Installer, highest: int, is_accepted: bool) -> None:
    (installer.base / "state/state.json").write_text(json.dumps({"highest_sequence": highest}), encoding="utf-8")
    completed = installer.call("check_not_older")
    if is_accepted:
        assert completed.returncode == 0, completed.stderr
    else:
        _assert_failure(completed, "装过更新的版本")


# ---------- 核对发布包 ----------


def test_verified_bundle_is_unpacked(installer: Installer) -> None:
    installer.write_release({"compose.yaml": b"services: {}\n", "deploy/deploy.sh": b"#!/bin/sh\n"})
    completed = installer.call("verify_release")
    assert completed.returncode == 0, completed.stderr
    assert (installer.work / "bundle/deploy/deploy.sh").read_bytes() == b"#!/bin/sh\n"


@pytest.mark.parametrize("change", ["manifest", "bundle", "signature", "version", "sequence"])
def test_tampered_release_is_refused(installer: Installer, change: str) -> None:
    changes = {"version": {"version": "v9.9.9"}, "sequence": {"sequence": SEQUENCE - 1}}.get(change, {})
    installer.write_release({"compose.yaml": b"services: {}\n"}, **changes)
    path = {
        "manifest": installer.work / "manifest.json",
        "bundle": installer.work / "bundle.tar.gz",
        "signature": installer.work / "manifest.json.sig",
    }.get(change)
    if path is not None:
        path.write_bytes(path.read_bytes() + b" " if change != "signature" else b"broken")
    _assert_failure(installer.call("verify_release"), "核对不通过")
    assert not (installer.work / "bundle").exists()


@pytest.mark.parametrize("members", [{"../evil": b"x"}, {"/evil": b"x"}, {"link": None}])
def test_unsafe_bundle_is_refused(installer: Installer, members: dict[str, bytes | None]) -> None:
    installer.write_release(members)
    _assert_failure(installer.call("verify_release"), "核对不通过")
    assert not (installer.work / "evil").exists()


# ---------- 设置与登记 ----------


def _read_env(installer: Installer) -> dict[str, str]:
    path = installer.base / "deploy/.env"
    assert path.stat().st_mode & 0o777 == PRIVATE_FILE_MODE
    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if not line.startswith("#")]
    return dict(line.split("=", 1) for line in lines)


@pytest.mark.parametrize("answers", ["\n", "1\n", "3\nx\n 1 \n"])
def test_light_database_is_the_default(installer: Installer, answers: str) -> None:
    completed = installer.call("choose_database; write_env_file", stdin=answers)
    assert completed.returncode == 0, completed.stderr
    values = _read_env(installer)
    assert re.fullmatch("[0-9a-f]{64}", values["SESSION_SECRET"])
    assert values["NODE_MODE"] == values["WEB_HTTPS_ONLY"] == "true"
    assert not {"DEPLOY_PG", "DATABASE_URL", "POSTGRES_PASSWORD"} & set(values)
    assert values["SESSION_SECRET"] not in completed.stdout + completed.stderr


def test_heavy_database(installer: Installer) -> None:
    assert installer.call("choose_database; write_env_file", stdin="2\n").returncode == 0
    values = _read_env(installer)
    password = values["POSTGRES_PASSWORD"]
    assert values["DEPLOY_PG"] == "true"
    assert password != values["SESSION_SECRET"]
    assert values["DATABASE_URL"] == f"postgresql+asyncpg://note_cue:{password}@postgres:5432/note_cue"


def test_missing_answer_fails(installer: Installer) -> None:
    _assert_failure(installer.call("choose_database"), "没有读到回答")


def test_failed_random_source_leaves_no_settings(installer: Installer) -> None:
    completed = installer.call("random_hex() { return 1; }; database=sqlite; write_env_file")
    assert completed.returncode != 0
    assert not (installer.base / "deploy/.env").exists()


def test_install_code_goes_through_standard_input(installer: Installer) -> None:
    program = installer.base / "program"
    program.write_text(f'#!/bin/sh\necho "$*" >"{installer.base}/args"\ncat >"{installer.base}/stdin"\n', "utf-8")
    program.chmod(0o755)
    code = secrets.token_urlsafe(TOKEN_BYTES)
    completed = installer.call("register_node", stdin=f"not a code\n {code} \n")
    assert completed.returncode == 0, completed.stderr
    assert (installer.base / "stdin").read_text(encoding="utf-8") == f"{code}\n"
    assert (installer.base / "args").read_text(encoding="utf-8").strip() == (
        f"enroll {HUB_URL} --release-base-url {RELEASE_BASE_URL} --image-prefix {IMAGE_PREFIX}"
    )
    assert code not in completed.stdout + completed.stderr


def test_refused_install_code(installer: Installer) -> None:
    program = installer.base / "program"
    program.write_text("#!/bin/sh\ncat >/dev/null\nexit 1\n", encoding="utf-8")
    program.chmod(0o755)
    code = secrets.token_urlsafe(TOKEN_BYTES)
    _assert_failure(installer.call("register_node", stdin=f"{code}\n"), "登记没有成功")
    _assert_failure(installer.call("register_node", stdin="x\n" * 5), "没有收到安装码")


# ---------- systemd 单元与公钥占位 ----------


def _unit(kind: str, name: str = "note-cue-node") -> ConfigParser:
    parser = ConfigParser(interpolation=None, strict=False)
    parser.optionxform = str  # type: ignore[assignment,method-assign]
    parser.read_string((NODE_DIR / f"{name}.{kind}").read_text(encoding="utf-8"))
    return parser


def test_timer_matches_the_updater() -> None:
    timer = _unit("timer")["Timer"]
    assert timer["OnUnitInactiveSec"] == f"{CHECK_INTERVAL_MINUTES}min"
    assert timer["RandomizedDelaySec"] == f"{CHECK_JITTER_MINUTES}min"


@pytest.mark.parametrize(
    ("unit", "command"),
    [
        ("note-cue-node", f"{PROGRAM_PATH} run"),
        (WATCHDOG, f"/usr/bin/python3 -B {NODE_DEPLOY_DIR}/deploy/slot_watchdog.py --project-dir {NODE_DEPLOY_DIR}"),
    ],
)
def test_service_uses_fixed_paths(unit: str, command: str) -> None:
    service = _unit("service", unit)["Service"]
    assert service["ExecStart"] == command
    name, _, directories = service["Environment"].partition("=")
    assert name == "PATH"
    assert all(directory.startswith(("/usr/", "/sbin", "/bin")) for directory in directories.split(":"))


def test_watchdog_interval_matches_the_cron_example() -> None:
    cron = (ROOT / "deploy/slot-watchdog.cron").read_text(encoding="utf-8").splitlines()
    (job,) = [line for line in cron if line and not line.startswith("#")]
    assert job.split()[:5] == ["*"] * 5, "cron 的间隔变了，timer 也要改"
    timer = _unit("timer", WATCHDOG)["Timer"]
    assert timer["OnCalendar"] == "*-*-* *:*:00"
    assert not any(key.startswith("OnUnit") for key in timer), "服务被跳过时不能停掉定时"


def test_watchdog_is_skipped_before_setup_and_during_a_deploy() -> None:
    text = (NODE_DIR / f"{WATCHDOG}.service").read_text(encoding="utf-8")
    conditions = re.findall(r"^ConditionPathExists=(.+)$", text, re.MULTILINE)
    steps = (NODE_DIR / "steps.sh").read_text(encoding="utf-8")
    journal = re.search(r'^readonly JOURNAL="([^"]+)"$', steps, re.MULTILINE)
    assert journal is not None
    assert conditions == [f"{NODE_DEPLOY_DIR}/deploy/slot_watchdog.py", f"!{NODE_DEPLOY_DIR}/{journal[1]}"]
    assert f'DEFAULT_NODE_DEPLOY_DIR="{NODE_DEPLOY_DIR}"' in steps
    assert f'readonly DEPLOY_DIR="{NODE_DEPLOY_DIR}"' in TEMPLATE


def _fake_systemctl(installer: Installer, script: str = "") -> Path:
    log = installer.base / "systemctl.log"
    fake = installer.base / "bin/systemctl"
    fake.write_text(f'#!/bin/sh\necho "$*" >>"{log}"\n{script}\n', encoding="utf-8")
    fake.chmod(0o755)
    return log


def test_every_unit_is_installed_and_started(installer: Installer) -> None:
    bundle = installer.work / "bundle"
    shutil.copytree(NODE_DIR, bundle / "deploy/node")
    (bundle / "note-cue-node").write_text("", encoding="utf-8")
    (installer.work / "allowed_signers").write_text("", encoding="utf-8")
    (installer.base / "units").mkdir()
    (installer.base / "config").mkdir()
    log = _fake_systemctl(installer)

    completed = installer.call("install_program\nenable_units")

    assert completed.returncode == 0, completed.stderr
    units = {path.name for path in NODE_DIR.glob("note-cue-*.*")}
    assert {path.name for path in (installer.base / "units").iterdir()} == units
    reload, *enabled = log.read_text(encoding="utf-8").splitlines()
    assert reload == "daemon-reload"
    started = {name for line in enabled for name in line.removeprefix("enable --now ").split()}
    assert started == {name for name in units if not name.endswith(".service")}


def test_watchdog_timer_failure_stops_the_install(installer: Installer) -> None:
    _fake_systemctl(installer, 'case "$*" in *slot-watchdog*) exit 1;; esac')
    _assert_failure(installer.call("enable_units"), "断网检查")


def test_path_unit_watches_the_request_file() -> None:
    path = _unit("path")["Path"]
    assert path["PathExists"] == f"{STATE_DIR}/requests/request.json"
    assert path["Unit"] == "note-cue-node.service"


def test_committed_allowed_signers_is_valid_or_an_obvious_placeholder() -> None:
    """在用户提交真正的公钥之前，文件里只能有注释。"""
    lines = (NODE_DIR / "allowed_signers").read_text(encoding="utf-8").splitlines()
    keys = [line for line in lines if line and not line.startswith("#")]
    prefix = f'{SIGNER_IDENTITY} namespaces="{SIGNATURE_NAMESPACE}" ssh-ed25519 '
    assert keys or "占位" in lines[0]
    assert all(line.startswith(prefix) for line in keys)


def test_docker_key_from_a_mirror_is_checked(installer: Installer) -> None:
    """镜像站给出的公钥不对时，不写进系统，也不安装。"""
    commands = f"""
DOWNLOAD_LOG="{installer.base}/download"
download() {{ printf 'not the key' >"$2"; echo "$1" >>"$DOWNLOAD_LOG"; }}
apt_get() {{ echo "$*" >>"{installer.base}/apt.log"; }}
export NOTE_CUE_DOCKER_APT_URL="https://mirror.example.com/docker-ce/linux"
install_docker
"""
    sha256sum = installer.base / "bin/sha256sum"
    sha256sum.write_text(
        '#!/bin/sh\nexec python3 -c \'import hashlib, sys; print(hashlib.sha256(open(sys.argv[1], "rb")'
        '.read()).hexdigest(), sys.argv[1])\' "$1"\n',
        encoding="utf-8",
    )
    sha256sum.chmod(0o755)
    _assert_failure(installer.call(commands), "公钥不是 Docker 官方的")
    assert (installer.base / "download").read_text() == "https://mirror.example.com/docker-ce/linux/debian/gpg\n"
    assert not (installer.base / "apt.log").exists()


def test_service_time_limit_is_longer_than_any_operation() -> None:
    """卡住时要能停下，但不能打断正常的恢复与更新。"""
    text = (NODE_DIR / "note-cue-node.service").read_text(encoding="utf-8")
    match = re.search(r"^TimeoutStartSec=(\d+)h$", text, re.MULTILINE)
    assert match is not None
    assert int(match[1]) * 3600 > 2 * (DEPLOY_TIMEOUT_SECONDS + DEPLOY_STOP_GRACE_SECONDS) + 3600


# ---------- 参数 ----------


@pytest.mark.parametrize(
    "prefix",
    [
        "registry.example.com",
        "registry.example.com:5000/a/b_c.d",
        "a",
        "",
        "-a",
        "a-",
        "a/",
        "a//b",
        "a:123456",
        "A/b",
        "a b",
        "a\nb",
        "a" * 255,
        "a" * 256,
    ],
)
def test_image_prefix_rule_matches_the_release_format(installer: Installer, prefix: str) -> None:
    completed = installer.call(f"parse_arguments {HUB_URL} --image-prefix {shlex.quote(prefix)}")
    assert (completed.returncode == 0) is is_image_prefix(prefix), completed.stderr


def test_addresses_can_be_overridden(installer: Installer) -> None:
    show = 'echo "$hub_url $release_base_url $image_prefix"'
    assert installer.call(f"parse_arguments {HUB_URL}/; {show}").stdout.split() == [
        HUB_URL,
        RELEASE_BASE_URL,
        IMAGE_PREFIX,
    ]
    completed = installer.call(
        f"parse_arguments {HUB_URL} --release-base-url {MIRROR_URL}/ --image-prefix {MIRROR_PREFIX}; {show}"
    )
    assert completed.stdout.split() == [HUB_URL, MIRROR_URL, MIRROR_PREFIX]


# ---------- 外部入口与旧部署 ----------


@pytest.mark.parametrize(("value", "is_skipped"), [("true", True), ("false", False)])
def test_external_proxy_node_skips_the_port_check(installer: Installer, value: str, is_skipped: bool) -> None:
    (installer.base / "deploy/.env").write_text(f"DEPLOY_EXTERNAL_PROXY={value}\n", encoding="utf-8")
    completed = installer.call(f"{WITHOUT_DOCKER}; is_port_used() {{ return 0; }}; check_ports")
    if is_skipped:
        assert completed.returncode == 0, completed.stderr
    else:
        _assert_failure(completed, "端口已经被别的程序占用")


@dataclass
class Server:
    """跑整个流程用的假服务器：外部命令只记账，发布文件是真签名的。"""

    installer: Installer

    @property
    def base(self) -> Path:
        """临时目录。"""
        return self.installer.base

    def add_command(self, name: str, script: str) -> None:
        """放一条假命令，每次调用都记进 ``commands.log``。"""
        path = self.base / "bin" / name
        path.write_text(f'#!/bin/bash\necho "{name} $*" >>"{self.base}/commands.log"\n{script}\n', encoding="utf-8")
        path.chmod(0o755)

    def commands(self, name: str) -> list[str]:
        """某条命令每次收到的参数。"""
        log = self.base / "commands.log"
        lines = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
        return [line.removeprefix(f"{name} ") for line in lines if line.startswith(f"{name} ")]

    def run(self, *arguments: str, stdin: str = "") -> subprocess.CompletedProcess[str]:
        """按给定参数跑完整的 ``main``；只替换要 root 与要联网的两处。"""
        return self.installer.call(
            f"""prepare_environment() {{ :; }}
download_release_file() {{ echo "$release_base_url/$1" >>"{self.base}/downloads"
  cp "{self.base}/work/$1" "$work_dir/$1"; }}
work_dir=""
main {shlex.join([HUB_URL, *arguments])}""",
            stdin=stdin,
        )

    def snapshot(self) -> set[str]:
        """服务器上除假命令与记账文件之外的全部路径。"""
        ignored = {"functions.sh", "commands.log", "downloads"}
        return {str(path.relative_to(self.base)) for path in self.base.rglob("*") if path.name not in ignored}


@pytest.fixture
def server(installer: Installer) -> Server:
    """装着 Docker、旧部署在别处、还没有 /opt/note-cue 的服务器。"""
    server = Server(installer)
    base = installer.base
    (base / "deploy").rmdir()
    (base / "units").mkdir()
    (base / "ca.crt").write_text("", encoding="utf-8")
    (base / "containers").write_text(f"{OLD_DIR}\n{OLD_DIR}\n", encoding="utf-8")
    server.add_command("systemctl", "")
    server.add_command("apt-get", "")
    server.add_command("mktemp", f'mkdir "{base}/scratch" && echo "{base}/scratch"')
    server.add_command(
        "docker",
        f"""case "$1" in
  version) echo 29.1.0 ;;
  compose) echo 5.1.0 ;;
  ps) cat "{base}/containers" ;;
esac""",
    )
    # 测试不以 root 运行，不能改属主
    server.add_command(
        "install",
        """arguments=()
while (($# > 0)); do
  case "$1" in -o | -g) shift 2 ;; *) arguments+=("$1"); shift ;; esac
done
exec /usr/bin/install "${arguments[@]}\"""",
    )
    program = f"""#!/usr/bin/env python3
import os, sys
if sys.argv[1:] == ["--self-test"]:
    sys.exit(0)
with open({str(base / "commands.log")!r}, "a", encoding="utf-8") as log:
    print("program", *sys.argv[1:], file=log)
if sys.argv[1] == "enroll":
    sys.stdin.read()
    open({str(base / "config/config.json")!r}, "w").close()
name = "check" if "--check" in sys.argv else sys.argv[1]
status = {str(base)!r} + "/status-" + name
sys.exit(int(open(status).read()) if os.path.exists(status) else 0)
"""
    units = {f"deploy/node/{path.name}": path.read_bytes() for path in NODE_DIR.glob("note-cue-*.*")}
    installer.write_release({"note-cue-node": program.encode(), **units})
    return server


ADDRESSES = f"--release-base-url {RELEASE_BASE_URL} --image-prefix {IMAGE_PREFIX} --hub-url {HUB_URL}"
SOURCE = f"--from {OLD_DIR} --version {VERSION} --sequence {SEQUENCE}"


def _install_program(server: Server) -> None:
    """上次已经装好了更新程序。"""
    completed = server.run("--adopt", OLD_DIR, "--check")
    assert completed.returncode == 0, completed.stderr
    (server.base / "commands.log").unlink()


def _write_stage(server: Server, stage: str) -> None:
    (server.base / "state/adopt.json").write_text(json.dumps({"stage": stage}), encoding="utf-8")


def test_old_deployment_elsewhere_is_refused_before_any_change(server: Server) -> None:
    before = server.snapshot()
    completed = server.run()
    _assert_failure(completed, f"已经有一份 note-cue，在 {OLD_DIR}")
    assert f"--adopt {OLD_DIR}" in completed.stderr
    assert "--check" in completed.stderr
    assert server.snapshot() == before
    assert server.commands("apt-get") == server.commands("systemctl") == []


@pytest.mark.parametrize("has_containers", [True, False])
def test_own_deployment_is_not_mistaken_for_an_old_one(server: Server, has_containers: bool) -> None:
    text = f"{server.base / 'deploy'}\n" if has_containers else ""
    (server.base / "containers").write_text(text, encoding="utf-8")
    completed = server.installer.call("refuse_other_deployment; echo passed")
    assert completed.stdout == "passed\n", completed.stderr


def test_adoption_changes_no_software_and_starts_nothing(server: Server) -> None:
    code = secrets.token_urlsafe(TOKEN_BYTES)
    completed = server.run("--adopt", OLD_DIR, "--owner-username", "someone", stdin=f"{code}\n")
    assert completed.returncode == 0, completed.stderr
    options = f"{SOURCE} --owner-username someone"
    assert server.commands("program") == [
        f"adopt --check {ADDRESSES} {options}",
        f"enroll {HUB_URL} --release-base-url {RELEASE_BASE_URL} --image-prefix {IMAGE_PREFIX}",
        f"adopt {options}",
    ]
    assert server.commands("apt-get") == []
    assert server.commands("systemctl") == ["daemon-reload"], "不启用、不启动任何东西"
    assert not (server.base / "deploy").exists(), "部署目录由 note-cue-node 移动过来"
    assert not (server.base / "scratch").exists(), "临时目录要清理"
    assert code not in completed.stdout + completed.stderr


@pytest.mark.parametrize("mode", ["check", "rehearse"])
@pytest.mark.parametrize("status", [0, 1, 4])
def test_trial_ends_with_the_exit_code_and_needs_no_code(server: Server, mode: str, status: int) -> None:
    name = "check" if mode == "check" else "adopt"
    (server.base / f"status-{name}").write_text(str(status), encoding="utf-8")
    completed = server.run("--adopt", OLD_DIR, f"--{mode}", "--release-base-url", MIRROR_URL)
    assert completed.returncode == status, completed.stderr
    assert "意外中断" not in completed.stderr
    addresses = ADDRESSES.replace(RELEASE_BASE_URL, MIRROR_URL)
    assert server.commands("program") == [f"adopt --{mode} {addresses} {SOURCE}"]
    assert (server.base / "downloads").read_text(encoding="utf-8").startswith(f"{MIRROR_URL}/")
    assert server.commands("systemctl") == ["daemon-reload"]
    assert not (server.base / "scratch").exists()


def test_failed_check_does_not_ask_for_the_install_code(server: Server) -> None:
    (server.base / "status-check").write_text("1", encoding="utf-8")
    completed = server.run("--adopt", OLD_DIR)
    assert completed.returncode == 1
    assert len(server.commands("program")) == 1
    assert "安装码" not in completed.stdout + completed.stderr


@pytest.mark.parametrize("status", [3, 4, 5, 75])
def test_adoption_exit_code_is_passed_on(server: Server, status: int) -> None:
    (server.base / "config").mkdir()
    (server.base / "config/config.json").write_text("{}", encoding="utf-8")
    (server.base / "status-adopt").write_text(str(status), encoding="utf-8")
    completed = server.run("--adopt", OLD_DIR)
    assert completed.returncode == status
    assert "意外中断" not in completed.stderr
    assert server.commands("program") == [f"adopt {SOURCE}"], "登记过就不再读安装码"


@pytest.mark.parametrize("stage", ["moving", "done", "undoing"])
def test_started_adoption_goes_straight_to_the_program(server: Server, stage: str) -> None:
    _install_program(server)
    _write_stage(server, stage)
    (server.base / "deploy").mkdir()
    completed = server.run("--adopt", OLD_DIR)
    assert completed.returncode == 0, completed.stderr
    assert server.commands("program") == [f"adopt {SOURCE}"]
    assert server.commands("systemctl") == server.commands("mktemp") == []


@pytest.mark.parametrize("stage", ["", "undone"])
def test_existing_deploy_directory_blocks_adoption(server: Server, stage: str) -> None:
    if stage:
        _write_stage(server, stage)
    (server.base / "deploy").mkdir()
    _assert_failure(server.run("--adopt", OLD_DIR), "已经存在，不能接管")
    assert server.commands("program") == []


def test_plain_install_is_refused_during_an_unfinished_adoption(server: Server) -> None:
    (server.base / "containers").write_text("", encoding="utf-8")
    _write_stage(server, "moving")
    completed = server.run()
    _assert_failure(completed, "没有做完")
    assert "adopt --undo" in completed.stderr
    assert not (server.base / "deploy").exists()


@pytest.mark.parametrize("missing", ["ca", "docker-stopped", "compose-old"])
def test_adoption_only_reports_missing_software(server: Server, missing: str) -> None:
    if missing == "ca":
        (server.base / "ca.crt").unlink()
    elif missing == "docker-stopped":
        server.add_command("docker", '[ "$1" = compose ] && echo 5.1.0 || exit 1')
    else:
        server.add_command("docker", '[ "$1" = compose ] && echo 2.9.0 || echo 29.1.0')
    reason = {"ca": "根证书", "docker-stopped": "Docker 没有运行", "compose-old": "Compose 版本太旧"}[missing]
    _assert_failure(server.run("--adopt", OLD_DIR), reason)
    assert server.commands("apt-get") == server.commands("systemctl") == server.commands("program") == []
