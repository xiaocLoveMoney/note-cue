"""接管的预检、参数与演练：没过时什么都不能变。"""

import json
import sqlite3
from collections.abc import Callable
from contextlib import closing

import pytest

from note_cue_node.doctor import Doctor
from note_cue_node.errors import NoTerminalError
from note_cue_node.files import operation_lock
from note_cue_node.setup import SiteChecks

from .adopt_world import DOMAIN, EMAIL, OWNER, TABLES, AdoptWorld
from .conftest import BASE_URL, HUB_URL, IMAGE_PREFIX
from .test_adopt import before

Change = Callable[[AdoptWorld], object]


def edit_system(**changes: object) -> Change:
    return lambda world: world.system.edit(lambda state: state.update(changes))


def edit_container(name: str, /, **changes: object) -> Change:
    def change(state: dict[str, list[dict[str, object]]]) -> None:
        next(item for item in state["containers"] if item["service"] == name).update(changes)

    return lambda world: world.system.edit(change)


def edit_network(**changes: object) -> Change:
    return lambda world: world.system.edit(lambda state: state["networks"]["note-cue_default"].update(changes))


def set_field(name: str, value: object) -> Change:
    return lambda world: setattr(world, name, value)


def add_env(line: str) -> Change:
    def change(world: AdoptWorld) -> None:
        with open(world.source / ".env", "a", encoding="utf-8") as output:
            output.write(f"{line}\n")

    return change


def execute(statement: str) -> Change:
    def change(world: AdoptWorld) -> None:
        """改完仍像正在使用的库一样留着 ``-wal``；正常关闭会把它合并掉。"""
        paths = [world.source / f"data/note_cue.db{suffix}" for suffix in ("", "-wal", "-shm")]
        with closing(sqlite3.connect(paths[0])) as connection:
            connection.execute(statement)
            connection.commit()
            contents = [path.read_bytes() for path in paths]
        for path, content in zip(paths, contents, strict=True):
            path.write_bytes(content)

    return change


def replace_with_link(name: str) -> Change:
    def change(world: AdoptWorld) -> None:
        path = world.source / name
        path.rename(path.with_name(f"{path.name}.real"))
        path.symlink_to(f"{path.name}.real")

    return change


def create(name: str) -> Change:
    return lambda world: (world.source / name).write_text("", encoding="utf-8")


def forget_password(world: AdoptWorld) -> None:
    add_env("DASHBOARD_PASSWORD=")(world)
    execute("DELETE FROM app_setting")(world)


def site_fails(world: AdoptWorld) -> None:
    world.machine.checks = SiteChecks(site_problem=lambda _: "网站打不开")


def damage_signature(world: AdoptWorld) -> None:
    for url in world.machine.site.files:
        if url.endswith(".sig"):
            world.machine.site.files[url] = b"x"


PROBLEMS: list[tuple[str, Change]] = [
    ("系统", set_field("has_systemd", False)),
    ("系统", edit_system(docker_version="24.0.9")),
    ("系统", edit_system(compose_version="v2.24.3")),
    ("系统", lambda world: setattr(world.machine, "arch", "")),
    ("旧目录", replace_with_link("config")),
    ("旧目录", replace_with_link(".env")),
    ("旧目录", replace_with_link("data")),
    ("旧目录", replace_with_link("data/note_cue.db")),
    ("旧目录", replace_with_link("data/note_cue.db-wal")),
    ("旧目录", replace_with_link("data/note_cue.db-shm")),
    ("旧目录", replace_with_link("data/llbot")),
    ("旧目录", replace_with_link(".env.save")),
    ("旧目录", lambda world: world.owners.set(world.source / "data", 1001, 1001)),
    ("旧部署形态", create("deploy/compose.node.yaml")),
    ("旧部署形态", create(".deploy-journal")),
    ("旧部署形态", lambda world: (world.source / "deploy/compose.deploy.yaml").unlink()),
    ("目标目录", lambda world: world.machine.deploy_dir.mkdir()),
    ("容器", edit_container("llbot", is_running=False)),
    ("容器", edit_container("llbot", service="recorder")),
    ("容器", edit_container("app", working_dir="/elsewhere")),
    ("容器", edit_container("app", image="note-cue:latest")),
    ("容器", edit_container("app", image="note-cue:0123456789")),
    ("端口", edit_container("app", bindings=[["8000/tcp", "", "8000"]])),
    ("端口", edit_container("llbot", bindings=[["3080/tcp", "0.0.0.0", "3080"]])),  # noqa: S104
    ("网络", edit_network(subnet="172.20.0.0/16")),
    ("网络", edit_network(strangers=["f" * 64])),
    ("配置取值", add_env("SESSION_SECRET=short")),
    ("配置取值", add_env("CALENDAR_TOKEN=short")),
    ("配置冲突", add_env("DEPLOY_PG=true")),
    ("配置冲突", add_env("COMPOSE_PROJECT_NAME=other")),
    ("配置冲突", add_env("DATABASE_URL=sqlite+aiosqlite:///data/other.db")),
    ("数据库", execute("UPDATE alembic_version SET version_num = 'x'")),
    ("数据库", execute("CREATE TABLE app_user (id INTEGER)")),
    ("数据库", lambda world: (world.source / "data/note_cue.db").write_bytes(b"x" * 5000)),
    ("看板口令", forget_password),
    ("源站校验", set_field("origin", 200)),
    ("源站校验", set_field("origin", 0)),
    ("公网", site_fails),
    ("内存", set_field("memory_mb", 599)),
    ("硬盘", lambda world: setattr(world.machine, "free_gigabytes", 15)),
    ("发布页与管理后台", damage_signature),
    ("发布页与管理后台", set_field("is_hub_up", False)),
]


@pytest.mark.parametrize(("name", "change"), PROBLEMS, ids=[f"{index}" for index in range(len(PROBLEMS))])
def test_problem_is_found_and_nothing_changes(world: AdoptWorld, name: str, change: Change) -> None:
    change(world)
    expected, state = before(world), world.system.state
    assert world.check() == 3
    lines = dict(line.split("：", 1) for line in world.text.splitlines())
    assert lines[name].startswith("没过："), world.text
    assert len(lines) == 17
    assert world.adopt() == 3
    assert before(world) == expected
    current = world.system.state
    assert {**current, "log": []} == {**state, "log": []}
    assert world.stage == ""
    assert not any(secret in world.text for secret in world.secrets)


def test_every_check_passes(world: AdoptWorld) -> None:
    expected = before(world)
    assert world.check() == 0
    assert world.text.count("：通过") == 17
    assert before(world) == expected


@pytest.mark.parametrize(
    ("option", "value", "word"),
    [
        ("--domain", "not a domain", "域名"),
        ("--owner-username", "Bad Name", "用户名"),
        ("--owner-email", "a%b@example.com", "邮箱"),
        ("--owner-email", "owner@localhost.invalid", "邮箱"),
    ],
)
def test_wrong_inputs(world: AdoptWorld, option: str, value: str, word: str) -> None:
    options = {"--from": str(world.source), "--domain": DOMAIN, option: value}
    assert world.command("adopt", "--check", *(text for pair in options.items() for text in pair)) == 3
    assert f"输入：没过：格式不对：{word}" in world.text


@pytest.mark.parametrize("path", ["note-cue", "{source}/../note-cue", "/nonexistent/note-cue"])
def test_wrong_source(world: AdoptWorld, path: str) -> None:
    source = path.format(source=world.source)
    assert world.command("adopt", "--check", "--from", source, "--domain", DOMAIN) == 3
    assert "旧目录：没过" in world.text


# ---------- 参数 ----------


@pytest.mark.parametrize(
    "argv",
    [
        ("--check", "--rehearse"),
        ("--check",),
        ("--check", "--confirm", DOMAIN),
        ("--status", "--from", "/x"),
        ("--undo", "--domain", DOMAIN),
        ("--finish", "--version", "v1.5.0", "--sequence", "5"),
        ("--from", "/x", "--domain", DOMAIN, "--owner-username", OWNER, "--owner-email", EMAIL),
        ("--from", "/x", "--version", "v1.5.0"),
        ("--from", "/x", "--release-base-url", BASE_URL),
        ("--rehearse", "--clean", "--from", "/x"),
        ("--keep", "--from", "/x"),
        (),
    ],
)
def test_usage(world: AdoptWorld, argv: tuple[str, ...]) -> None:
    assert world.command("adopt", *argv) == 64
    assert world.stage == ""


def test_missing_values_are_asked_for(world: AdoptWorld) -> None:
    world.machine.answers = [DOMAIN.upper(), OWNER, EMAIL]
    target = ("--version", world.target.version, "--sequence", str(world.target.sequence))
    assert world.command("adopt", "--from", f"{world.source}/", *target) == 0
    assert len(world.machine.questions) == 3


def test_missing_values_without_a_terminal(world: AdoptWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    def no_terminal(_: str) -> str:
        raise NoTerminalError("没有终端")

    monkeypatch.setattr(world.machine, "_answer", no_terminal)
    assert world.command("adopt", "--check", "--from", str(world.source)) == 64
    assert world.adopt() == 0
    assert world.command("adopt", "--undo") == 64
    assert world.stage == "done"


def test_check_before_enrolling_needs_addresses(world: AdoptWorld) -> None:
    world.machine.paths.config_file.unlink()
    assert world.check() == 64
    addresses = ("--release-base-url", BASE_URL, "--image-prefix", IMAGE_PREFIX, "--hub-url", HUB_URL)
    options = ("adopt", "--check", "--from", str(world.source), "--domain", DOMAIN)
    assert world.command(*options, "--release-base-url", "http://plain.test", "--image-prefix", IMAGE_PREFIX) == 64
    assert world.command(*options, *addresses) == 0


def test_busy(world: AdoptWorld) -> None:
    world.context().prepare_directories()
    with operation_lock(world.machine.paths.lock_file, 0):
        assert world.adopt() == 75
        assert world.check() == 75
        assert world.undo() == 75
        assert world.command("adopt", "--status") == 0


def test_status_writes_nothing(world: AdoptWorld) -> None:
    files = sorted(world.machine.paths.state_dir.rglob("*"))
    assert world.command("adopt", "--status") == 0
    assert "没有接管过" in world.text
    assert sorted(world.machine.paths.state_dir.rglob("*")) == files
    assert not world.machine.paths.log_dir.exists()


# ---------- 演练 ----------


def rehearse(world: AdoptWorld, *extra: str) -> int:
    return world.command("adopt", "--rehearse", *world.adopt_options, *extra)


def report_of(world: AdoptWorld) -> dict[str, object]:
    document: dict[str, object] = json.loads(world.machine.paths.rehearsal_report.read_text(encoding="utf-8"))
    return document


def test_rehearsal(world: AdoptWorld) -> None:
    expected, containers = before(world), world.system.containers()
    assert rehearse(world) == 0
    assert before(world) == expected
    assert world.system.containers() == containers
    report = report_of(world)
    assert report["is_passed"] is True
    assert report["rows_before"] == report["rows_after"] == dict.fromkeys(TABLES, 3)
    assert set(report["pull_seconds"]) == {"note-cue", "llbot-slot", "proxy-slot"}  # type: ignore[call-overload]
    assert report["memory_peak_mb"] == 200
    # 应用镜像按摘要引用
    assert "@sha256:" in world.system.state["rehearsal_image"]
    assert_no_leftovers(world)
    assert world.violations == []
    # 演练不影响正式接管
    assert world.adopt() == 0


def assert_no_leftovers(world: AdoptWorld) -> None:
    assert world.system.containers("note-cue-rehearsal") == {}
    assert "note-cue-rehearsal_default" not in world.system.state["networks"]
    assert not world.machine.paths.rehearsal_dir.exists()
    assert not world.machine.paths.adopt_work_dir.exists()


def test_rehearsal_copy_is_isolated(world: AdoptWorld) -> None:
    assert rehearse(world, "--keep") == 0
    directory = world.machine.paths.rehearsal_dir
    text = (directory / ".env").read_text(encoding="utf-8")
    assert "PUBLIC_BASE_URL=http://127.0.0.1:18000\n" in text
    assert "WEB_HTTPS_ONLY=false\n" in text
    assert "SLOT_MANIFEST_PATH" not in text
    assert (directory / ".env").stat().st_mode & 0o777 == 0o600
    assert directory.stat().st_mode & 0o777 == 0o700
    for name in ("data", "data/note_cue.db", "config/profile.yaml", "node/requests"):
        assert world.owners.get(directory / name) == (1000, 1000)
    assert "app" in world.system.containers("note-cue-rehearsal")
    assert world.command("adopt", "--rehearse", "--clean") == 0
    assert_no_leftovers(world)
    assert world.command("adopt", "--rehearse", "--clean") == 0


def test_kept_rehearsal_is_removed_before_adopting(world: AdoptWorld) -> None:
    """留着的演练占内存，副本里还有全部密钥。"""
    assert rehearse(world, "--keep") == 0
    assert world.adopt() == 0
    assert_no_leftovers(world)
    assert world.violations == []


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        (edit_system(shrinking_tables=["feedback"]), "feedback"),
        (edit_system(memory={"peak": 2**29, "limit": 2**29, "oom": 0}), "内存"),
        (edit_system(memory={"peak": 1, "limit": 2**29, "oom": 1}), "内存"),
        (lambda world: setattr(world.system, "failing", "docker pull"), "镜像"),
        (lambda world: setattr(world.system, "failing", "migrate"), "升级失败"),
        (lambda world: setattr(world.system, "failing", "healthz"), "没有就绪"),
    ],
)
def test_failed_rehearsal(world: AdoptWorld, change: Change, problem: str) -> None:
    change(world)
    expected, containers = before(world), world.system.containers()
    assert rehearse(world) == 1
    report = report_of(world)
    assert report["is_passed"] is False
    assert problem in str(report["problems"])
    assert before(world) == expected
    assert world.system.containers() == containers
    assert_no_leftovers(world)


@pytest.mark.parametrize("route", ["172.29.253.0/24 dev br-x", "172.29.0.0/16 via 10.0.0.1"])
def test_rehearsal_needs_a_free_subnet(world: AdoptWorld, route: str) -> None:
    edit_system(routes=[route])(world)
    assert rehearse(world) == 3
    assert not world.machine.paths.rehearsal_dir.exists()


def test_rehearsal_notices_production_changes(world: AdoptWorld) -> None:
    answers = iter(["", "", "网站打不开"])
    world.machine.checks = SiteChecks(site_problem=lambda _: next(answers, ""))
    assert rehearse(world) == 1
    assert "生产网站不正常" in str(report_of(world)["problems"])


# ---------- 接管之后的自检 ----------


def test_doctor_behind_an_external_proxy(world: AdoptWorld) -> None:
    assert world.adopt() == 0
    world.machine.checks = SiteChecks(
        detect_public_ip=lambda: "203.0.113.7",
        resolve_domain=lambda _: ("198.51.100.1",),
        site_problem=lambda _: "打不开",
    )

    def results() -> dict[str, str]:
        doctor = Doctor(world.context(), world.machine.checks, lambda _: True, lambda _: True, world.host())
        return {result.name: result.problem for result in doctor.run()}

    found = results()
    assert found["域名"] == "" and found["应用端口"] == ""
    assert "反向代理与 CDN" in found["网址与证书"] and "80" not in found["网址与证书"]
    edit_container("app", bindings=[["8000/tcp", "0.0.0.0", "8000"]])(world)  # noqa: S104
    assert "只绑定" in results()["应用端口"]
