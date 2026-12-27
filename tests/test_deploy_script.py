"""服务器部署脚本 ``deploy/deploy.sh`` 与 ``compose.sh``：选项解析、compose 文件组装、缺变量提前失败、备份与回退顺序。

以子进程在临时目录里跑真实脚本；``docker`` / ``curl`` / ``sudo`` 换成只记录参数的假命令，不访问网络与 Docker。
"""

import os
import re
import secrets
import shutil
import subprocess
from dataclasses import dataclass, field
from ipaddress import ip_address, ip_network
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parents[1]
DEPLOY_DIR = ROOT / "deploy"
CI_WORKFLOW_PATH = ROOT / ".github/workflows/ci.yml"
SHELL_SCRIPTS = ("deploy.sh", "compose.sh", "lib.sh", "node/steps.sh", "node/install.template.sh")
NEW_TAG = "a" * 40
OLD_TAG = "b" * 40
SECRET_BYTES = 24
TIMEOUT_SECONDS = 60
EXIT_USAGE = 2
UNBRACED_VARIABLE = re.compile(r"\$[A-Za-z0-9_]+[^\x00-\x7f]")
BARE_RETURN = re.compile(r"(^|[;{]|then|do)\s*return\s*(;|\}|$)")
# 旧通道用过的 Secrets（DEPLOY_HOST 等）与登录命令
OLD_DEPLOY_REFERENCE = re.compile(r"\bDEPLOY_[A-Z_]+|\bssh\b")
SLOTS_FILE = "deploy/compose.slots.yaml"
EXTERNAL_HOST = "db.example.com"

FAKE_DOCKER = r"""#!/usr/bin/env bash
line="[${NOTE_CUE_TAG:0:1}${DEPLOY_JOB_NETWORK:+ $DEPLOY_JOB_NETWORK}] docker"
for argument in "$@"; do
  case "$argument" in *$'\n'*) argument="<script>" ;; esac
  line+=" $argument"
done
echo "$line" >>"$FAKE_LOG"
if [[ -n "$FAKE_FAIL" && "$line" =~ $FAKE_FAIL ]]; then exit 1; fi
case "$line" in
  *"docker ps "*oneoff*) echo app-container ;;
  *"docker inspect "*app-container) echo "$FAKE_IMAGE" ;;
  *"docker ps --quiet"*) echo "$FAKE_POSTGRES" ;;
  *"docker ps "*) printf '%s\n' $FAKE_SERVICES ;;
  *"<script> check") cat "$FAKE_REPORT" ;;
  *"image inspect --format"*) echo "sha256:previous" ;;
  *"image inspect note-cue"*":src-"*) [[ "$FAKE_HAS_CONTENT_IMAGE" == true ]] ;;
esac
"""
FAKE_CURL = "#!/usr/bin/env bash\nprintf 200\n"
FAKE_SUDO = '#!/usr/bin/env bash\necho "sudo $*" >>"$FAKE_LOG"\n'


@dataclass
class Server:
    """临时目录里的「服务器」：部署目录、假命令与运行方法。"""

    root: Path
    bin_dir: Path
    variables: dict[str, str]
    fakes: dict[str, str] = field(default_factory=dict)

    @property
    def log(self) -> list[str]:
        path = self.root.parent / "docker.log"
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

    def write_env(self) -> None:
        lines = [f"{name}={value}" for name, value in self.variables.items()]
        (self.root / ".env").write_text("\n".join(lines) + "\n", encoding="utf-8")

    def set_report(self, state: str, *, backend: str = "sqlite", external: bool = False, revision: str = "r1") -> None:
        database = "note_cue" if backend == "postgresql" else ""
        report = {
            "state": state,
            "revision": revision,
            "backend": backend,
            "is_external": str(external).lower(),
            "database": database,
        }
        text = "".join(f"{key}={value}\n" for key, value in report.items())
        (self.root.parent / "report").write_text(text, encoding="utf-8")

    def run(self, script: str, *arguments: str, **extra: str) -> subprocess.CompletedProcess[str]:
        environment = {
            "PATH": f"{self.bin_dir}:/usr/bin:/bin",
            "HOME": str(self.root.parent),
            "DEPLOY_DIR": str(self.root),
            "HEALTH_TIMEOUT_SECONDS": "0",
            "HEALTH_POLL_SECONDS": "0",
            "FAKE_LOG": str(self.root.parent / "docker.log"),
            "FAKE_REPORT": str(self.root.parent / "report"),
            "FAKE_IMAGE": f"note-cue:{OLD_TAG}",
            "FAKE_SERVICES": "app llbot",
            "FAKE_HAS_CONTENT_IMAGE": "false",
            "FAKE_POSTGRES": "pg-container",
            "FAKE_FAIL": "",
            **self.fakes,
            **extra,
        }
        return subprocess.run(  # noqa: S603 -- 列表参数，固定跑仓库里的脚本
            ["/bin/bash", str(script), *arguments],
            env=environment,
            capture_output=True,
            text=True,
            timeout=TIMEOUT_SECONDS,
            check=False,
        )

    def deploy(self, *arguments: str, **extra: str) -> subprocess.CompletedProcess[str]:
        self.write_env()
        return self.run(f"{self.root}/releases/{NEW_TAG}/deploy/deploy.sh", *(arguments or (NEW_TAG,)), **extra)

    def index(self, needle: str) -> int:
        """第一条含 ``needle`` 的 docker 命令的序号；没有时测试失败。"""
        matches = [number for number, line in enumerate(self.log) if needle in line]
        assert matches, f"没有执行 {needle!r}：\n" + "\n".join(self.log)
        return matches[0]

    def add_slots(self) -> None:
        shutil.copy(DEPLOY_DIR / "compose.slots.example.yaml", self.root / SLOTS_FILE)
        self.variables["SLOT_MANIFEST_PATH"] = "data/llbot-slots/slots.json"


@pytest.fixture
def server(tmp_path: Path) -> Server:
    """旧版本在运行、新版本源码包已上传、``.env`` 齐全的部署目录。"""
    root = tmp_path / "note-cue"
    release = root / "releases" / NEW_TAG
    (root / "releases" / OLD_TAG).mkdir(parents=True)
    release.mkdir()
    shutil.copy(ROOT / "compose.yaml", release)
    shutil.copy(ROOT / "Dockerfile", release)
    shutil.copytree(DEPLOY_DIR, release / "deploy", ignore=shutil.ignore_patterns("__pycache__"))
    (root / "deploy").mkdir()
    (root / "data").mkdir()
    (root / "compose.yaml").write_text("# old compose\n", encoding="utf-8")
    (root / "deploy/compose.deploy.yaml").write_text("# old deploy\n", encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, content in {"docker": FAKE_DOCKER, "curl": FAKE_CURL, "sudo": FAKE_SUDO}.items():
        (bin_dir / name).write_text(content, encoding="utf-8")
        (bin_dir / name).chmod(0o755)
    variables = {
        "SESSION_SECRET": secrets.token_hex(SECRET_BYTES),
        "ONEBOT_TOKEN": secrets.token_hex(SECRET_BYTES),
        "OWNER_USERNAME": "alice",
        "OWNER_EMAIL": "alice@example.com",
        "PUBLIC_BASE_URL": "https://note.example.com",
        "WEB_HTTPS_ONLY": "true",
    }
    result = Server(root, bin_dir, variables)
    result.set_report("current")
    return result


def _plan(server: Server) -> dict[str, str]:
    completed = server.deploy("--dry-run", NEW_TAG)
    assert completed.returncode == 0, completed.stderr
    assert server.log == [], "dry-run 不能调用 docker"
    return dict(line.split("=", 1) for line in completed.stdout.splitlines())


def _enable_pg(server: Server, host: str = "postgres") -> None:
    password = secrets.token_hex(SECRET_BYTES)
    server.variables["POSTGRES_PASSWORD"] = password
    server.variables["DATABASE_URL"] = f"postgresql+asyncpg://note_cue:{password}@{host}:5432/note_cue"
    if host == "postgres":
        server.variables["DEPLOY_PG"] = "true"


# ---------- 静态检查 ----------


def test_shell_scripts_pass_shellcheck() -> None:
    shellcheck = shutil.which("shellcheck")
    if shellcheck is None:
        pytest.skip("没有安装 shellcheck")
    completed = subprocess.run(  # noqa: S603 -- 列表参数，固定检查仓库里的脚本
        [shellcheck, "-x", *(f"deploy/{name}" for name in SHELL_SCRIPTS)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=TIMEOUT_SECONDS,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout


@pytest.mark.parametrize("name", SHELL_SCRIPTS)
def test_variables_before_chinese_text_are_braced(name: str) -> None:
    """部分 bash 版本与区域设置下，``$NAME；`` 会把后面的多字节字符当成变量名的一部分而报 unbound variable。"""
    assert UNBRACED_VARIABLE.findall((DEPLOY_DIR / name).read_text(encoding="utf-8")) == []


@pytest.mark.parametrize("name", SHELL_SCRIPTS)
def test_returns_state_their_status(name: str) -> None:
    """在 EXIT 陷阱里调用的函数，不带值的 ``return`` 在 Linux 的 bash 上返回进入陷阱之前的状态。

    部署失败后的回退就在陷阱里做：恢复数据库成功了，却会被当成失败。macOS 自带的 bash 3.2 没有这个行为，
    所以只能查写法。
    """
    text = (DEPLOY_DIR / name).read_text(encoding="utf-8")
    assert [line for line in text.splitlines() if BARE_RETURN.search(line)] == []


def test_caddy_address_is_outside_the_dynamic_range() -> None:
    """app 先启动，动态地址若能分到 Caddy 的固定地址，Caddy 就起不来。"""
    text = (DEPLOY_DIR / "compose.public.yaml").read_text(encoding="utf-8").replace("!reset ", "")
    compose = yaml.safe_load(text)
    caddy = ip_address(compose["services"]["caddy"]["networks"]["edge"]["ipv4_address"])
    pool = compose["networks"]["edge"]["ipam"]["config"][0]
    assert caddy in ip_network(pool["subnet"])
    assert caddy not in ip_network(pool["ip_range"])
    assert ip_network(pool["ip_range"]).subnet_of(ip_network(pool["subnet"]))


def test_ci_no_longer_deploys_to_the_old_server() -> None:
    """旧服务器改由节点更新程序更新；推送到 ``main`` 再经 SSH 部署，会绕过签名把它直接升级。"""
    text = CI_WORKFLOW_PATH.read_text(encoding="utf-8")
    jobs = yaml.safe_load(text)["jobs"]
    assert "deploy" not in jobs
    assert set(jobs) >= {"test", "test-postgres", "audit"}
    assert "DEPLOY_SSH_KEY" not in text
    assert OLD_DEPLOY_REFERENCE.findall(text) == []


def test_ci_postgres_matches_compose_image() -> None:
    workflow = yaml.safe_load(CI_WORKFLOW_PATH.read_text(encoding="utf-8"))
    compose = yaml.safe_load((ROOT / "compose.yaml").read_text(encoding="utf-8"))
    service = workflow["jobs"]["test-postgres"]["services"]["postgres"]
    assert service["image"] == compose["services"]["postgres"]["image"]


# ---------- 选项与 compose 文件 ----------


def test_default_plan_only_uses_base_files(server: Server) -> None:
    plan = _plan(server)
    release = f"releases/{NEW_TAG}"
    assert plan["compose"] == (
        f"docker compose --project-directory . -f {release}/compose.yaml "
        f"-f {release}/deploy/compose.deploy.yaml --profile llbot"
    )
    assert (plan["slots"], plan["pg"], plan["public"]) == ("false", "false", "false")


def test_all_options_are_taken_from_the_server(server: Server) -> None:
    server.add_slots()
    _enable_pg(server)
    server.variables |= {"DEPLOY_PUBLIC": "true", "NOTE_CUE_DOMAIN": "note.example.com"}
    release = f"releases/{NEW_TAG}"
    assert _plan(server)["compose"] == (
        f"docker compose --project-directory . -f {release}/compose.yaml "
        f"-f {release}/deploy/compose.deploy.yaml -f {release}/deploy/compose.public.yaml "
        f"-f {SLOTS_FILE} --profile llbot --profile pg"
    )


@pytest.mark.parametrize(
    ("options", "extra_services"),
    [
        ((), set()),
        (("pg",), {"postgres"}),
        (("public",), {"caddy"}),
        (("slots",), {"slot1-llbot", "slot1-egress", "slot2-llbot", "slot2-egress"}),
        (
            ("pg", "public", "slots"),
            {"postgres", "caddy", "slot1-llbot", "slot1-egress", "slot2-llbot", "slot2-egress"},
        ),
    ],
    ids=["default", "pg", "public", "slots", "all"],
)
def test_real_compose_accepts_every_combination(
    server: Server, options: tuple[str, ...], extra_services: set[str]
) -> None:
    """用真的 ``docker compose config`` 解析（只在客户端解析文件，不连接也不启动任何容器）。"""
    docker = shutil.which("docker")
    if docker is None:
        pytest.skip("没有安装 docker")
    if "pg" in options:
        _enable_pg(server)
    if "public" in options:
        server.variables |= {"DEPLOY_PUBLIC": "true", "NOTE_CUE_DOMAIN": "note.example.com"}
    if "slots" in options:
        server.add_slots()
    command = [docker, *_plan(server)["compose"].split()[1:], "config", "--services"]
    completed = subprocess.run(  # noqa: S603 -- 列表参数，由部署脚本自己组出
        command,
        cwd=server.root,
        env={"PATH": os.environ["PATH"], "HOME": os.environ["HOME"], "NOTE_CUE_TAG": NEW_TAG},
        capture_output=True,
        text=True,
        timeout=TIMEOUT_SECONDS,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert set(completed.stdout.split()) == {"app", "llbot"} | extra_services


@pytest.mark.parametrize(
    ("raw", "is_enabled"),
    [("true", True), ('"true"', True), ("true # 打开", True), ("'true'\r", True), ("false", False), ("", False)],
)
def test_switch_syntax(server: Server, raw: str, is_enabled: bool) -> None:
    server.variables |= {"DEPLOY_PUBLIC": raw, "NOTE_CUE_DOMAIN": "note.example.com"}
    assert _plan(server)["public"] == str(is_enabled).lower()


def test_unknown_switch_value_is_rejected(server: Server) -> None:
    server.variables["DEPLOY_PG"] = "yes"
    completed = server.deploy("--dry-run", NEW_TAG)
    assert completed.returncode == 1
    assert "DEPLOY_PG" in completed.stderr


def test_last_duplicate_line_wins(server: Server) -> None:
    server.write_env()
    with (server.root / ".env").open("a", encoding="utf-8") as env:
        env.write("OWNER_EMAIL=\n")
    completed = server.run(f"{server.root}/releases/{NEW_TAG}/deploy/deploy.sh", "--dry-run", NEW_TAG)
    assert completed.returncode == 1
    assert "OWNER_EMAIL" in completed.stderr


@pytest.mark.parametrize("arguments", [("latest",), ("--force", NEW_TAG), (NEW_TAG, OLD_TAG), ("--dry-run",)])
def test_bad_arguments(server: Server, arguments: tuple[str, ...]) -> None:
    assert server.deploy(*arguments).returncode == EXIT_USAGE
    assert server.log == []


# ---------- 提前失败 ----------


@pytest.mark.parametrize("name", ["SESSION_SECRET", "OWNER_USERNAME", "OWNER_EMAIL", "PUBLIC_BASE_URL"])
def test_missing_variable_fails_before_docker(server: Server, name: str) -> None:
    del server.variables[name]
    completed = server.deploy()
    assert completed.returncode == 1
    assert name in completed.stderr
    assert server.log == []


def test_all_missing_variables_are_listed_without_values(server: Server) -> None:
    secret = server.variables["SESSION_SECRET"]
    server.variables = {"SESSION_SECRET": secret, "DEPLOY_PG": "true", "DEPLOY_PUBLIC": "true"}
    completed = server.deploy()
    for name in ("OWNER_USERNAME", "OWNER_EMAIL", "PUBLIC_BASE_URL", "POSTGRES_PASSWORD", "NOTE_CUE_DOMAIN"):
        assert name in completed.stderr
    assert "SESSION_SECRET" not in completed.stderr
    assert secret not in completed.stdout + completed.stderr


def test_https_site_must_state_cookie_policy(server: Server) -> None:
    del server.variables["WEB_HTTPS_ONLY"]
    assert "WEB_HTTPS_ONLY" in server.deploy().stderr
    server.variables["PUBLIC_BASE_URL"] = "http://127.0.0.1:8000"
    assert server.deploy("--dry-run", NEW_TAG).returncode == 0


def test_compose_postgres_requires_switch(server: Server) -> None:
    _enable_pg(server)
    del server.variables["DEPLOY_PG"]
    completed = server.deploy()
    assert completed.returncode == 1
    assert "DEPLOY_PG=true" in completed.stderr


def test_manifest_without_slots_file_fails(server: Server) -> None:
    server.variables["SLOT_MANIFEST_PATH"] = "data/llbot-slots/slots.json"
    completed = server.deploy()
    assert completed.returncode == 1
    assert SLOTS_FILE in completed.stderr


@pytest.mark.parametrize("service", ["slot1-llbot", "slot12-egress", "caddy"])
def test_refuses_to_orphan_running_optional_services(server: Server, service: str) -> None:
    completed = server.deploy(FAKE_SERVICES=f"app llbot {service}")
    assert completed.returncode == 1
    assert not any(" up " in line for line in server.log)


@pytest.mark.parametrize("failing", ["build app", "pull --policy", "<script> check", "config --quiet"])
def test_failure_before_switch_keeps_old_version(server: Server, failing: str) -> None:
    completed = server.deploy(FAKE_FAIL=failing)
    assert completed.returncode != 0
    assert not any(" stop app" in line or " up " in line for line in server.log)
    assert (server.root / "compose.yaml").read_text(encoding="utf-8") == "# old compose\n"


# ---------- 切换、备份、回退 ----------


def test_plain_release_does_not_stop_or_back_up(server: Server) -> None:
    completed = server.deploy()
    assert completed.returncode == 0, completed.stderr
    assert not any(" stop app" in line or " backup " in line or "alembic" in line for line in server.log)
    assert (server.root / "compose.yaml").read_bytes() == (ROOT / "compose.yaml").read_bytes()
    assert (server.root / "deploy/llbot-slot/plugins/package.json").exists()
    assert not (server.root / ".deploy-previous").exists()
    assert "up -d --no-build --remove-orphans" in server.log[server.index("--remove-orphans")]


def test_migration_is_backed_up_first(server: Server) -> None:
    server.set_report("single_user")
    completed = server.deploy()
    assert completed.returncode == 0, completed.stderr
    order = [server.index(step) for step in (" stop app", "<script> backup auto-", "alembic upgrade head", " up -d")]
    assert order == sorted(order)
    assert "单用户版" in completed.stdout


def test_backup_failure_restarts_old_version_without_restore(server: Server) -> None:
    server.set_report("upgrade")
    completed = server.deploy(FAKE_FAIL="<script> backup")
    assert completed.returncode != 0
    assert not any("alembic" in line or "<script> restore" in line for line in server.log)
    assert server.log[server.index("--remove-orphans")].startswith("[b")


@pytest.mark.parametrize("failing", [r"alembic upgrade", r"\[a.* up -d", r"\[a.* exec -T app"])
def test_failed_upgrade_restores_database_and_old_version(server: Server, failing: str) -> None:
    server.set_report("single_user")
    completed = server.deploy(FAKE_FAIL=failing)
    assert completed.returncode == 1
    restart = next(n for n, line in enumerate(server.log) if line.startswith("[b") and "--remove-orphans" in line)
    assert server.index("<script> restore auto-") < restart
    assert (server.root / "compose.yaml").read_text(encoding="utf-8") == "# old compose\n"
    assert not (server.root / "deploy/Caddyfile").exists()
    assert f"已回到旧版本 note-cue:{OLD_TAG}" in completed.stderr


def test_old_version_stays_down_when_restore_fails(server: Server) -> None:
    server.set_report("upgrade")
    completed = server.deploy(FAKE_FAIL="alembic|<script> restore")
    assert completed.returncode == 1
    assert not any(line.startswith("[b") and " up " in line for line in server.log)
    assert "没能恢复" in completed.stderr


@pytest.mark.parametrize("image", ["5e1f46e2188b", f"other:{OLD_TAG}"])
def test_foreign_image_is_not_taken_for_a_release(server: Server, image: str) -> None:
    """镜像 ID 也是十六进制，不能当成旧版本号拿去回退。"""
    completed = server.deploy(FAKE_IMAGE=image, FAKE_FAIL=r"\[a.* exec -T app")
    assert completed.returncode == 1
    assert "没有可以回到的旧版本" in completed.stderr


def test_unhealthy_release_without_migration_does_not_touch_database(server: Server) -> None:
    completed = server.deploy(FAKE_FAIL=r"\[a.* exec -T app")
    assert completed.returncode == 1
    assert not any("<script> restore" in line for line in server.log)
    assert f"已回到旧版本 note-cue:{OLD_TAG}" in completed.stderr


def test_postgres_is_dumped_and_finalized(server: Server) -> None:
    _enable_pg(server)
    server.set_report("upgrade", backend="postgresql")
    completed = server.deploy()
    assert completed.returncode == 0, completed.stderr
    order = [server.index(step) for step in (" check", " stop app", "<script> finalize auto-", "alembic")]
    assert order == sorted(order)
    assert any("exec -T postgres" in line for line in server.log)


def test_one_off_containers_stay_off_the_project_network(server: Server) -> None:
    """旧版本还在运行时，``compose run`` 接入项目网络会触发网络重建，把它断开。"""
    server.set_report("upgrade")
    assert server.deploy().returncode == 0
    jobs = [line for line in server.log if " run --rm " in line]
    assert len(jobs) == 3
    assert all("compose.job.yaml run" in line and line.startswith("[a none]") for line in jobs)


@pytest.mark.parametrize(("running", "is_started"), [("pg-container", False), ("", True)])
def test_running_postgres_is_left_alone_before_switch(server: Server, running: str, is_started: bool) -> None:
    _enable_pg(server)
    server.set_report("current", backend="postgresql")
    assert server.deploy(FAKE_POSTGRES=running).returncode == 0
    assert any("--wait postgres" in line for line in server.log) is is_started
    assert server.log[server.index(" check")].startswith(f"[a container:{running}]")


def test_truncated_postgres_dump_stops_the_migration(server: Server) -> None:
    _enable_pg(server)
    server.set_report("upgrade", backend="postgresql")
    completed = server.deploy(FAKE_FAIL="exec -T postgres")
    assert completed.returncode != 0
    assert not any("finalize" in line or "alembic" in line for line in server.log)


def test_external_postgres_needs_confirmation_for_this_release(server: Server) -> None:
    _enable_pg(server, EXTERNAL_HOST)
    server.set_report("upgrade", backend="postgresql", external=True)
    refused = server.deploy(DEPLOY_BACKUP_CONFIRMED=OLD_TAG)
    assert refused.returncode == 1
    assert "pg_dump" in refused.stderr
    assert not any(" stop app" in line for line in server.log)
    assert server.deploy(DEPLOY_BACKUP_CONFIRMED=NEW_TAG).returncode == 0


# ---------- 槽位与公网入口 ----------


def test_slots_are_kept_on_every_deploy(server: Server) -> None:
    server.add_slots()
    before = (server.root / SLOTS_FILE).read_bytes()
    completed = server.deploy(FAKE_SERVICES="app llbot slot1-llbot slot1-egress")
    assert completed.returncode == 0, completed.stderr
    assert f"-f {SLOTS_FILE}" in server.log[server.index("--remove-orphans")]
    assert (server.root / SLOTS_FILE).read_bytes() == before
    builds = [line for line in server.log if " docker build " in line]
    assert len(builds) == 2
    assert "APT_MIRROR=http://mirrors.ustc.edu.cn" in builds[0]
    tags = [line for line in server.log if " docker tag " in line]
    assert [line.split()[-1] for line in tags] == ["note-cue-proxy-slot:local", "note-cue/llbot-slot:9.0.13-p1"]


def test_unchanged_slot_images_are_not_rebuilt(server: Server) -> None:
    server.add_slots()
    assert server.deploy(FAKE_HAS_CONTENT_IMAGE="true").returncode == 0
    assert not any(" docker build " in line for line in server.log)


def test_slot_images_are_restored_on_rollback(server: Server) -> None:
    server.add_slots()
    assert server.deploy(FAKE_FAIL=r"\[a.* exec -T app").returncode == 1
    assert sum("docker tag sha256:previous" in line for line in server.log) == 2


def test_public_entry_skips_host_port_and_reloads_caddyfile(server: Server) -> None:
    server.variables |= {"DEPLOY_PUBLIC": "true", "NOTE_CUE_DOMAIN": "note.example.com"}
    (server.bin_dir / "curl").write_text("#!/usr/bin/env bash\nprintf 000\n", encoding="utf-8")
    completed = server.deploy()
    assert completed.returncode == 0, completed.stderr
    assert (server.root / "deploy/Caddyfile").read_bytes() == (DEPLOY_DIR / "Caddyfile").read_bytes()
    assert any(line.endswith("restart caddy") for line in server.log)


def test_unpublished_host_port_fails_without_public_entry(server: Server) -> None:
    (server.bin_dir / "curl").write_text("#!/usr/bin/env bash\nprintf 000\n", encoding="utf-8")
    assert server.deploy().returncode == 1


def test_old_releases_are_cleaned(server: Server) -> None:
    for number in range(4):
        release = server.root / "releases" / (f"{number}" * 40)
        release.mkdir()
        os.utime(release, (number + 1, number + 1))
    assert server.deploy().returncode == 0
    remaining = {path.name for path in (server.root / "releases").iterdir()}
    assert remaining == {NEW_TAG, OLD_TAG, "3" * 40}


def test_compose_wrapper_uses_running_tag_and_all_files(server: Server) -> None:
    server.add_slots()
    assert server.deploy().returncode == 0
    completed = server.run(f"{server.root}/deploy/compose.sh", "logs", "--tail", "50", "app")
    assert completed.returncode == 0, completed.stderr
    assert server.log[-1] == (
        "[b] docker compose --project-directory . -f ./compose.yaml -f ./deploy/compose.deploy.yaml "
        f"-f {SLOTS_FILE} --profile llbot logs --tail 50 app"
    )
