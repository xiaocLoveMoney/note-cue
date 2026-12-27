"""管理后台的服务器初始化脚本 ``deploy/hub/setup-server.sh`` 与 runner 的 systemd 单元。

以 ``DESTDIR`` 把文件写到临时目录，系统命令换成记录参数的假命令。不访问网络，不改本机的账号与服务。
"""

import configparser
import hashlib
import io
import os
import re
import secrets
import shutil
import stat
import subprocess
import tarfile
from dataclasses import dataclass
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HUB_DEPLOY = ROOT / "deploy" / "hub"
SETUP = HUB_DEPLOY / "setup-server.sh"
UNIT = HUB_DEPLOY / "note-cue-runner.service"
TIMEOUT_SECONDS = 60
EXIT_USAGE = 2
TOKEN_BYTES = 16
RUNNER = "note-cue-runner"
OWNER = ("--owner-username", "alice", "--owner-email", "alice@example.com")
HEX_SECRET = re.compile(r"[0-9a-f]{64}")
RUNNER_VERSION = "2.339.1"
RUNNER_SHA256 = "54f810059f43463d2caf9d57fec2fc04fab8f57fd207c6d77be57ff7f07ba11f"

# 所有假命令共用：先记下命令与参数，再按名字应答
FAKE_COMMAND = r"""#!/bin/bash
base="@BASE@"
name="${0##*/}"
echo "$name $*" >>"$base/calls"
reply="$base/replies/$name"
case "$name $*" in
  "id -u") echo 0 ;;
  "id -u @RUNNER@") [[ -e "$base/account" ]] ;;
  "id -Gn @RUNNER@") cat "$base/account" ;;
  "uname -s") echo Linux ;;
  "uname -m") cat "$reply" 2>/dev/null || echo x86_64 ;;
  "uname -n") echo server ;;
  "useradd "*) echo @RUNNER@ >"$base/account" ;;
  "ss "*) cat "$reply" 2>/dev/null || true ;;
  "ip "*) cat "$reply" 2>/dev/null || true ;;
  "docker ps "*) cat "$base/replies/own-container" 2>/dev/null || true ;;
  "docker network ls --quiet") echo id1 ;;
  "docker network inspect --format "*) cat "$base/replies/networks" ;;
  "docker network inspect note-cue-mirror") grep -q '^note-cue-mirror ' "$base/replies/networks" ;;
  "docker network create "*) echo "note-cue-mirror 172.30.252.0/28" >>"$base/replies/networks" ;;
  "visudo "*) [[ ! -e "$base/visudo-fails" ]] ;;
  "curl "*)
    while [[ "$1" != --output ]]; do shift; done
    cp "$base/runner.tar.gz" "$2"
    ;;
  "runuser "*)
    env >"$base/runner-environment"
    pwd >"$base/runner-directory"
    [[ ! -e "$base/config-fails" ]] || exit 1
    touch .runner
    ;;
esac
"""
FAKE_NAMES = (
    *("id", "uname", "useradd", "ss", "ip", "docker", "visudo", "curl", "runuser", "chown", "systemctl"),
    *("flock", "timeout", "sudo"),
)
FAKE_INSTALL_DEPENDENCIES = """#!/bin/bash
echo "installdependencies in $PWD" >>"@BASE@/calls"
"""


@dataclass
class SetupServer:
    base: Path

    @property
    def root(self) -> Path:
        return self.base / "root"

    @property
    def hub(self) -> Path:
        return self.root / "opt/note-cue-hub"

    @property
    def runner(self) -> Path:
        return self.root / "var/lib/note-cue-runner/actions-runner"

    @property
    def calls(self) -> list[str]:
        path = self.base / "calls"
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

    def reply(self, name: str, content: str) -> None:
        (self.base / "replies" / name).write_text(content, encoding="utf-8")

    def run(self, *arguments: str, stdin: str = "", script: Path = SETUP) -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # noqa: S603 -- 固定跑仓库里的脚本
            ["/bin/bash", str(script), *arguments],
            input=stdin,
            env={
                "PATH": f"{self.base}/bin:/usr/bin:/bin",
                "HOME": str(self.base),
                "DESTDIR": str(self.root),
                "ROOT_ONLY_VALUE": "keep",
            },
            capture_output=True,
            text=True,
            timeout=TIMEOUT_SECONDS,
            check=False,
        )

    def install(self, *extra: str) -> subprocess.CompletedProcess[str]:
        completed = self.run("install", *OWNER, *extra)
        assert completed.returncode == 0, completed.stdout + completed.stderr
        return completed

    def env(self, name: str) -> dict[str, str]:
        lines = (self.hub / name).read_text(encoding="utf-8").splitlines()
        return dict(line.split("=", 1) for line in lines if line and not line.startswith("#"))

    def snapshot(self) -> dict[str, tuple[int, int, bytes]]:
        """每个路径的权限、inode 与内容；inode 变了说明文件被重写过。"""
        return {
            str(path.relative_to(self.root)): (
                stat.S_IMODE(path.stat().st_mode),
                path.stat().st_ino,
                path.read_bytes() if path.is_file() else b"",
            )
            for path in self.root.rglob("*")
        }


@pytest.fixture
def server(tmp_path: Path) -> SetupServer:
    for name in ("bin", "replies", "root/etc/sudoers.d", "root/etc/systemd/system", "root/usr/local/sbin"):
        (tmp_path / name).mkdir(parents=True)
    text = FAKE_COMMAND.replace("@BASE@", str(tmp_path)).replace("@RUNNER@", RUNNER)
    for name in FAKE_NAMES:
        (tmp_path / "bin" / name).write_text(text, encoding="utf-8")
        (tmp_path / "bin" / name).chmod(0o755)
    result = SetupServer(tmp_path)
    result.reply("networks", "bridge 172.17.0.0/16\nhost\nv2-hub_default 172.18.0.0/16 fd00::/64\n")
    result.reply("ip", "default via 10.0.0.1 dev eth0\n10.0.0.0/22 dev eth0 proto kernel\n172.17.0.0/16 dev docker0\n")
    return result


@pytest.fixture
def runner_setup(server: SetupServer) -> Path:
    """校验值换成假压缩包的初始化脚本，与其余文件放在一起；其他内容不变。"""
    archive = server.base / "runner.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        for name, content in {
            "bin/installdependencies.sh": FAKE_INSTALL_DEPENDENCIES.replace("@BASE@", str(server.base)),
            "bin/runsvc.sh": "#!/bin/bash\n",
            "config.sh": "#!/bin/bash\n",
        }.items():
            data = content.encode()
            member = tarfile.TarInfo(name)
            member.size, member.mode = len(data), 0o755
            tar.addfile(member, io.BytesIO(data))
    directory = server.base / "hub"
    shutil.copytree(HUB_DEPLOY, directory)
    script = directory / SETUP.name
    text = script.read_text(encoding="utf-8")
    assert text.count(RUNNER_SHA256) == 1
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    script.write_text(text.replace(RUNNER_SHA256, digest), encoding="utf-8")
    return script


def _token() -> str:
    return secrets.token_hex(TOKEN_BYTES).upper()


# ---------- install ----------


def test_layout(server: SetupServer) -> None:
    server.install()
    modes = {
        "opt/note-cue-hub": 0o755,
        "opt/note-cue-hub/releases": 0o755,
        "opt/note-cue-hub/deploy/hub": 0o755,
        "opt/note-cue-hub/data/hub/app": 0o700,
        "opt/note-cue-hub/data/hub/gateway/data": 0o700,
        "opt/note-cue-hub/data/hub/gateway/config": 0o700,
        "opt/note-cue-hub/backups": 0o700,
        "opt/note-cue-hub/.env.hub": 0o600,
        "opt/note-cue-hub/.env.gateway": 0o600,
        "opt/note-cue-mirror/releases": 0o755,
        "etc/note-cue-hub/deploy.conf": 0o644,
        "etc/sudoers.d/note-cue-runner": 0o440,
        "usr/local/sbin/note-cue-hub-deploy": 0o755,
        "usr/local/libexec/note-cue-hub/runner-job-guard.sh": 0o755,
        "var/lib/note-cue-hub": 0o755,
        "var/lib/note-cue-runner": 0o700,
        "var/log/note-cue-hub": 0o700,
    }
    assert {path: stat.S_IMODE((server.root / path).stat().st_mode) for path in modes} == modes
    assert f"chown 1000:1000 {server.hub}/data/hub/app" in server.calls
    assert f"chown {RUNNER}:{RUNNER} {server.root}/var/lib/note-cue-runner" in server.calls
    leftovers = [path for path in server.root.rglob("*") if path.suffix in {".new", ".check"}]
    assert leftovers == []


def test_installed_programs_are_the_repository_files(server: SetupServer) -> None:
    server.install()
    for installed, source in {
        "usr/local/sbin/note-cue-hub-deploy": "deploy-entry.sh",
        "usr/local/libexec/note-cue-hub/runner-job-guard.sh": "runner-job-guard.sh",
        "etc/note-cue-hub/deploy.conf": "deploy.conf.example",
    }.items():
        assert (server.root / installed).read_bytes() == (HUB_DEPLOY / source).read_bytes()


def test_account_has_no_shell_and_no_extra_groups(server: SetupServer) -> None:
    server.install()
    (command,) = [line for line in server.calls if line.startswith("useradd ")]
    assert "--shell /usr/sbin/nologin" in command
    assert "--system" in command
    assert not re.search(r"--groups|-G\b", command)


def test_account_with_extra_groups_is_refused(server: SetupServer) -> None:
    (server.base / "account").write_text(f"{RUNNER} docker\n", encoding="utf-8")
    completed = server.run("install", *OWNER)
    assert completed.returncode == 1
    assert "附加组" in completed.stderr
    assert not (server.root / "etc/sudoers.d/note-cue-runner").exists()


def test_only_one_sudo_rule(server: SetupServer) -> None:
    server.install()
    text = (server.root / "etc/sudoers.d/note-cue-runner").read_text(encoding="utf-8")
    tag = "NOPASSWD"
    assert text == f"{RUNNER} ALL=(root) {tag}: /usr/local/sbin/note-cue-hub-deploy\n"
    assert [line for line in server.calls if line.startswith("visudo -c -f ")]


def test_rejected_sudo_rule_is_not_installed(server: SetupServer) -> None:
    (server.base / "visudo-fails").touch()
    assert server.run("install", *OWNER).returncode == 1
    assert list((server.root / "etc/sudoers.d").iterdir()) == []


def test_real_visudo_accepts_the_rule(server: SetupServer) -> None:
    visudo = shutil.which("visudo", path="/usr/sbin:/usr/bin")
    if visudo is None:
        pytest.skip("没有 visudo")
    server.install()
    copy = server.base / "rule"
    copy.write_bytes((server.root / "etc/sudoers.d/note-cue-runner").read_bytes())
    completed = subprocess.run(  # noqa: S603 -- 只检查语法
        [visudo, "-c", "-f", str(copy)], capture_output=True, text=True, timeout=TIMEOUT_SECONDS, check=False
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr


def test_generated_settings(server: SetupServer) -> None:
    server.install("--domain", "hub.example.com", "--port", "9443")
    hub = server.env(".env.hub")
    assert hub["PUBLIC_BASE_URL"] == "https://hub.example.com"
    assert (hub["OWNER_USERNAME"], hub["OWNER_EMAIL"]) == ("alice", "alice@example.com")
    assert HEX_SECRET.fullmatch(hub["SESSION_SECRET"])
    assert len(hub["DASHBOARD_PASSWORD"]) >= 16
    gateway = server.env(".env.gateway")
    assert (gateway["GATEWAY_DOMAIN"], gateway["GATEWAY_PORT"]) == ("hub.example.com", "9443")
    assert HEX_SECRET.fullmatch(gateway["GATEWAY_ORIGIN_SECRET"])
    assert gateway["GATEWAY_ORIGIN_SECRET"] not in (server.hub / ".env.hub").read_text(encoding="utf-8")


def test_generated_secrets_are_not_shown(server: SetupServer) -> None:
    completed = server.install()
    values = [
        server.env(".env.hub")["SESSION_SECRET"],
        server.env(".env.hub")["DASHBOARD_PASSWORD"],
        server.env(".env.gateway")["GATEWAY_ORIGIN_SECRET"],
    ]
    seen = completed.stdout + completed.stderr + "\n".join(server.calls)
    assert [value for value in values if value in seen] == []
    assert len(set(values)) == len(values)


def test_second_run_changes_nothing(server: SetupServer) -> None:
    server.install()
    before = server.snapshot()
    completed = server.install("--domain", "other.example.com")
    assert server.snapshot() == before
    assert len([line for line in server.calls if line.startswith(("useradd", "docker network create"))]) == 2
    assert "已存在，跳过" in completed.stdout


def test_existing_settings_are_kept(server: SetupServer) -> None:
    server.hub.mkdir(parents=True)
    (server.root / "etc/note-cue-hub").mkdir()
    files = {
        server.hub / ".env.hub": "# mine\nOWNER_USERNAME=bob",
        server.hub / ".env.gateway": "GATEWAY_PORT=9443\n",
        server.root / "etc/note-cue-hub/deploy.conf": "ALLOWED_BRANCHES=main\n",
    }
    for path, content in files.items():
        path.write_text(content, encoding="utf-8")
    server.install()
    assert {path: path.read_text(encoding="utf-8") for path in files} == files
    assert [line for line in server.calls if line.startswith("ss ")][0].endswith(":9443")


def test_mirror_directory_is_not_taken_back(server: SetupServer) -> None:
    """镜像站接管之后，重新运行不能把属主改回 root。"""
    server.install()
    (server.base / "calls").unlink()
    server.install()
    assert [line for line in server.calls if line.startswith("chown") and "mirror/releases" in line] == []


def test_shared_network(server: SetupServer) -> None:
    server.install()
    assert "docker network create --driver bridge --subnet 172.30.252.0/28 note-cue-mirror" in server.calls


@pytest.mark.parametrize(
    ("name", "content"),
    [
        ("networks", "other 172.30.0.0/16\n"),
        ("networks", "other 172.30.251.8/29\n"),
        ("networks", "note-cue-mirror 172.31.0.0/28\n"),
        ("ip", "172.30.252.0/24 dev eth1\n"),
    ],
)
def test_overlapping_networks_are_refused(server: SetupServer, name: str, content: str) -> None:
    server.reply(name, content)
    completed = server.run("install", *OWNER)
    assert completed.returncode == 1
    assert "网段冲突" in completed.stderr
    assert not server.hub.exists()


def test_occupied_port_is_refused_unless_it_is_ours(server: SetupServer) -> None:
    server.reply("ss", "LISTEN 0 4096 0.0.0.0:8443 0.0.0.0:*\n")
    completed = server.run("install", *OWNER)
    assert completed.returncode == 1
    assert "8443" in completed.stderr
    server.reply("own-container", "container-id\n")
    server.install()


def test_unsupported_architecture_is_refused(server: SetupServer) -> None:
    server.reply("uname", "aarch64\n")
    assert server.run("install", *OWNER).returncode == 1


@pytest.mark.parametrize(
    "arguments",
    [
        (),
        ("unknown",),
        ("install",),
        ("install", "--owner-username", "alice"),
        ("install", *OWNER, "--port"),
        ("install", *OWNER, "--port", "0"),
        ("install", *OWNER, "--port", "65536"),
        ("install", *OWNER, "--port", "443"),
        ("install", *OWNER, "--domain", "https://example.com"),
        ("install", *OWNER, "--domain", "example"),
        ("install", "--owner-username", "Alice", "--owner-email", "alice@example.com"),
        ("install", "--owner-username", "alice", "--owner-email", "alice@example.com\nX=1"),
        ("install", "--owner-username", "alice", "--owner-email", "$HOME@example.com"),
        ("register-runner", "extra"),
    ],
)
def test_bad_arguments(server: SetupServer, arguments: tuple[str, ...]) -> None:
    assert server.run(*arguments).returncode == EXIT_USAGE
    assert not server.hub.exists()


def test_must_be_root(server: SetupServer) -> None:
    (server.base / "bin/id").write_text("#!/bin/sh\necho 1000\n", encoding="utf-8")
    assert server.run("install", *OWNER).returncode == 1
    assert not server.hub.exists()


# ---------- register-runner ----------


def test_runner_registration(server: SetupServer, runner_setup: Path) -> None:
    server.install()
    token = _token()
    completed = server.run("register-runner", stdin=f"{token}\n", script=runner_setup)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    # 令牌只经环境变量传给 config.sh
    assert token not in completed.stdout + completed.stderr + "\n".join(server.calls)
    environment = (server.base / "runner-environment").read_text(encoding="utf-8").splitlines()
    assert f"ACTIONS_RUNNER_INPUT_TOKEN={token}" in environment
    assert "HOME=/var/lib/note-cue-runner" in environment
    assert "ROOT_ONLY_VALUE=keep" not in environment
    (command,) = [line for line in server.calls if line.startswith("runuser ")]
    assert command == (
        f"runuser -u {RUNNER} -- ./config.sh --unattended --url https://github.com/xiaocLoveMoney/note-cue "
        "--name server-note-cue-hub --labels note-cue-hub --work _work --replace"
    )
    working_directory = (server.base / "runner-directory").read_text(encoding="utf-8").strip()
    assert Path(working_directory).resolve() == server.runner.resolve()
    assert (server.root / "etc/systemd/system" / UNIT.name).read_bytes() == UNIT.read_bytes()
    assert f"systemctl enable --now {UNIT.name}" in server.calls
    assert not list((server.root / "var/lib/note-cue-hub").glob("runner-install.*"))


def test_dependencies_are_installed_before_the_owner_changes(server: SetupServer, runner_setup: Path) -> None:
    """改属主之后，root 就不能再执行里面的文件。"""
    server.install()
    assert server.run("register-runner", stdin=_token(), script=runner_setup).returncode == 0
    dependencies = next(index for index, line in enumerate(server.calls) if line.startswith("installdependencies"))
    owner = next(index for index, line in enumerate(server.calls) if line.startswith("chown -Rh"))
    assert dependencies < owner
    assert "var/lib/note-cue-hub/runner-install." in server.calls[dependencies]


def test_wrong_checksum_is_never_unpacked(server: SetupServer, runner_setup: Path) -> None:
    server.install()
    with (server.base / "runner.tar.gz").open("ab") as archive:
        archive.write(b"tampered")
    completed = server.run("register-runner", stdin=_token(), script=runner_setup)
    assert completed.returncode == 1
    assert "校验值不符" in completed.stderr
    assert not server.runner.exists()
    assert [line for line in server.calls if line.startswith(("installdependencies", "runuser", "systemctl"))] == []
    assert not list((server.root / "var/lib/note-cue-hub").glob("runner-install.*"))


def test_registered_runner_is_left_alone(server: SetupServer, runner_setup: Path) -> None:
    server.install()
    assert server.run("register-runner", stdin=_token(), script=runner_setup).returncode == 0
    before = server.snapshot()
    completed = server.run("register-runner", script=runner_setup)
    assert completed.returncode == 0, completed.stderr
    assert server.snapshot() == before
    assert len([line for line in server.calls if line.startswith(("curl", "runuser"))]) == 2


def test_failed_registration_can_be_repeated(server: SetupServer, runner_setup: Path) -> None:
    server.install()
    (server.base / "config-fails").touch()
    assert server.run("register-runner", stdin=_token(), script=runner_setup).returncode == 1
    assert [line for line in server.calls if line.startswith("systemctl")] == []
    # 留下的目录已经归 runner 账号，不能再执行里面的文件
    planted = server.runner / "bin/installdependencies.sh"
    planted.write_text(f"#!/bin/bash\ntouch {server.base}/planted\n", encoding="utf-8")
    (server.base / "config-fails").unlink()
    assert server.run("register-runner", stdin=_token(), script=runner_setup).returncode == 0
    assert not (server.base / "planted").exists()


@pytest.mark.parametrize("text", ["", "\n", "short\n", "has space in it\n"])
def test_bad_token_is_refused(server: SetupServer, runner_setup: Path, text: str) -> None:
    server.install()
    assert server.run("register-runner", stdin=text, script=runner_setup).returncode == 1
    assert [line for line in server.calls if line.startswith("curl")] == []


def test_registration_needs_install_first(server: SetupServer) -> None:
    completed = server.run("register-runner", stdin=_token())
    assert completed.returncode == 1
    assert "install" in completed.stderr


def test_pinned_runner_release() -> None:
    text = SETUP.read_text(encoding="utf-8")
    assert f'readonly RUNNER_VERSION="{RUNNER_VERSION}"' in text
    assert f'readonly RUNNER_SHA256="{RUNNER_SHA256}"' in text


# ---------- systemd 单元 ----------


def _unit_options() -> dict[str, str]:
    parser = configparser.ConfigParser(interpolation=None)
    parser.optionxform = str  # type: ignore[assignment,method-assign]
    parser.read(UNIT, encoding="utf-8")
    return dict(parser["Service"])


def test_unit_does_not_disable_sudo() -> None:
    """这些选项会隐含 ``NoNewPrivileges``，sudo 随之失效；只允许列出来的选项，新增时要先核对。"""
    assert set(_unit_options()) == {
        *("User", "WorkingDirectory", "ExecStart", "Environment", "KillMode", "KillSignal", "TimeoutStopSec"),
        *("IPAddressAllow", "IPAddressDeny", "InaccessiblePaths", "MemoryMax"),
    }


def test_unit_settings() -> None:
    options = _unit_options()
    assert options["User"] == RUNNER
    assert options["ExecStart"] == f"{options['WorkingDirectory']}/bin/runsvc.sh"
    assert (options["KillMode"], options["KillSignal"], options["TimeoutStopSec"]) == ("process", "SIGTERM", "5min")
    assert options["IPAddressAllow"] == "127.0.0.53"
    assert set(options["IPAddressDeny"].split()) == {
        *("127.0.0.0/8", "::1/128", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"),
        *("169.254.0.0/16", "fc00::/7", "fe80::/10"),
    }
    assert {path.lstrip("-") for path in options["InaccessiblePaths"].split()} == {"/opt/v2-hub", "/home"}
    assert options["MemoryMax"] == "512M"


def test_unit_uses_the_installed_guard() -> None:
    match = re.search(r'^readonly GUARD_DIR="(.+)"$', SETUP.read_text(encoding="utf-8"), re.MULTILINE)
    assert match is not None
    name, _, path = _unit_options()["Environment"].partition("=")
    assert name == "ACTIONS_RUNNER_HOOK_JOB_STARTED"
    assert path == os.path.join(match.group(1), "runner-job-guard.sh")
