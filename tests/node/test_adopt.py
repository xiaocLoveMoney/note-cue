"""接管与撤回。直接作用于生产数据：无论在哪里失败、断电，最后都要回到停机那一刻的样子。"""

import hashlib
import json
import os
import re
import signal
import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

import pytest

from note_cue_node import consts
from note_cue_node.adopt import Adoption
from note_cue_node.adopt_backup import AdoptBackup
from note_cue_node.adopt_files import AdoptFiles
from note_cue_node.adopt_state import AdoptRecord
from note_cue_node.adopt_undo import AdoptUndo, writable_paths
from note_cue_node.config import NodeConfig, NodePaths, save_config
from note_cue_node.patterns import EMAIL_PATTERN, USERNAME_PATTERN

from .adopt_world import (
    DOMAIN,
    EMAIL,
    OLD_TAG,
    OWNER,
    ROOT,
    TRAIL,
    AdoptWorld,
    bundle_members,
    create_world,
    is_temporary,
    spread,
)
from .conftest import BASE_URL, CRASHED, HUB_URL, IMAGE_PREFIX, Machine, ReleaseSite

STEPS = ("_stop_old_site", "_back_up", "_move", "_configure", "_install", "_verify")
KILL_SAMPLES = 14
UNDO_KILL_SAMPLES = 8
ALL_KILL_POINTS = "ADOPT_ALL_KILL_POINTS"
"""设了这个环境变量就在每一次改动处都断电一遍，要几分钟。"""
MANY_EVENTS = 10**9


Before = tuple[dict[str, tuple[int, tuple[int, int], bytes]], dict[str, tuple[object, ...]]]


def before(world: AdoptWorld) -> Before:
    return world.snapshot(), world.startup()


def assert_restored(world: AdoptWorld, expected: Before) -> None:
    """旧部署与接管之前一模一样，并且在运行。"""
    snapshot, startup = expected
    current = world.snapshot()
    assert current.keys() == snapshot.keys()
    assert {name for name in snapshot if current[name] != snapshot[name]} == set()
    assert world.startup() == startup
    assert not os.path.lexists(world.machine.deploy_dir)
    assert world.stage == "undone"
    state = world.machine.state
    assert (state.current, state.previous, state.pending) == (None, None, None)
    assert state.highest_sequence == world.target.sequence - 1
    assert world.system.state["units"] == []
    assert world.violations == []
    assert not world.machine.paths.adopt_work_dir.exists()


# ---------- 成功 ----------


def test_adopt(world: AdoptWorld) -> None:
    data = world.source / "data/records/day.jsonl"
    inode, neighbours = data.stat().st_ino, world.neighbours()
    assert world.adopt() == 0, world.text
    deploy_dir = world.machine.deploy_dir
    assert world.stage == "done"
    assert not world.source.exists()
    assert (deploy_dir / "data/records/day.jsonl").stat().st_ino == inode
    assert sorted(world.system.containers()) == ["app", "slot1-egress", "slot1-llbot"]
    assert world.machine.state.current_sequence == 5
    assert set(world.system.state["units"]) == set(consts.NODE_UNITS)
    assert world.neighbours() == neighbours
    assert world.violations == []
    assert OWNER in world.text and "原来的 QQ" in world.text


def test_settings_after_adoption(world: AdoptWorld) -> None:
    old = (world.source / ".env").read_text(encoding="utf-8")
    assert world.adopt() == 0
    text = (world.machine.deploy_dir / ".env").read_text(encoding="utf-8")
    assert text.startswith(old)
    added = dict(line.split("=", 1) for line in text.removeprefix(old).splitlines())
    assert re.fullmatch(r"[0-9a-f]{64}", added.pop("SETUP_CODE_HASH"))
    assert added == {
        "NODE_MODE": "true",
        "WEB_HTTPS_ONLY": "true",
        "DEPLOY_EXTERNAL_PROXY": "true",
        "DEPLOY_PUBLIC": "false",
        "SLOT_MANIFEST_PATH": "data/llbot-slots/slots.json",
        "NOTE_CUE_DOMAIN": DOMAIN,
        "PUBLIC_BASE_URL": f"https://{DOMAIN}",
        "OWNER_USERNAME": OWNER,
        "OWNER_EMAIL": EMAIL,
    }
    slots = json.loads((world.machine.deploy_dir / "data/llbot-slots/slots.json").read_text(encoding="utf-8"))
    assert len(slots["slots"]) == consts.ADOPT_SLOT_COUNT


def test_root_takes_over_everything_but_data(world: AdoptWorld) -> None:
    """root 会执行部署目录里的脚本，普通用户不能再改它们。"""
    assert world.adopt() == 0
    deploy_dir = world.machine.deploy_dir
    for path in [deploy_dir, *deploy_dir.rglob("*")]:
        name = path.relative_to(deploy_dir).as_posix()
        if name.split("/")[0] == "data":
            continue
        assert world.owners.get(path) == (0, 0), name
        assert path.is_symlink() or path.stat().st_mode & 0o022 == 0, name
    for name in ("data", "data/note_cue.db", "data/llbot-slots", "data/llbot-slots/1", "data/proxy-slots/1"):
        assert world.owners.get(deploy_dir / name) == (1000, 1000), name
    assert (deploy_dir / ".env").stat().st_mode & 0o777 == 0o600
    assert (deploy_dir / ".env.save").stat().st_mode & 0o777 == 0o600
    # 容器里的 uid 1000 还要读得到
    assert (deploy_dir / "config/profile.yaml").stat().st_mode & 0o004


def test_backup_contents(world: AdoptWorld) -> None:
    old = {name: (world.source / name).read_bytes() for name in ("data/note_cue.db", "data/note_cue.db-wal", ".env")}
    assert world.adopt() == 0
    [backup] = world.machine.paths.adopt_backup_root.iterdir()
    for name, content in old.items():
        assert (backup / name).read_bytes() == content
    for name in (
        "data/llbot/webui_token.txt",
        "compose.yaml",
        "config/profile.yaml",
        f"releases/{OLD_TAG}/compose.yaml",
    ):
        assert (backup / name).is_file()
    assert (backup / "COMPLETE").is_file()
    assert not (backup / "data/records").exists() and not (backup / "data/backups").exists()
    for path in [backup.parent, backup, *backup.rglob("*")]:
        assert path.stat().st_mode & 0o077 == 0, path


def test_adopt_again_after_done(world: AdoptWorld) -> None:
    assert world.adopt() == 0
    # 写完进度、还没打开定时器时断电
    world.system.edit(lambda state: state.update(units=[]))
    containers = world.system.containers()
    assert world.command("adopt") == 0
    assert "已经接管完成" in world.text
    assert world.system.containers() == containers
    assert set(world.system.state["units"]) == set(consts.NODE_UNITS)


# ---------- 停机之前失败 ----------


def break_manifest(world: AdoptWorld) -> None:
    world.machine.site.files[f"{BASE_URL}/download/{world.target.version}/bundle.tar.gz"] = b"x"


def break_pull(world: AdoptWorld) -> None:
    world.system.failing = "docker pull"


def forget_enrollment(world: AdoptWorld) -> None:
    world.machine.paths.config_file.unlink()


def lose_exchange_directory(world: AdoptWorld) -> None:
    world.machine.paths.requests_dir.rmdir()


@pytest.mark.parametrize("fault", [break_manifest, break_pull, forget_enrollment, lose_exchange_directory])
def test_failure_before_stopping_changes_nothing(world: AdoptWorld, fault: Callable[[AdoptWorld], None]) -> None:
    fault(world)
    expected, containers = before(world), world.system.containers()
    assert world.adopt() == 1
    assert before(world) == expected
    assert world.system.containers() == containers
    assert world.stage == ""
    assert not any(line.startswith(("docker stop", "docker rm")) for line in world.log)


def test_older_release_is_refused_before_stopping(world: AdoptWorld) -> None:
    assert world.adopt() == 0
    assert world.undo() == 0
    containers = world.system.containers()
    world.target = world.machine.site.publish(4, members=bundle_members())
    assert world.adopt() == 1
    assert world.system.containers() == containers


# ---------- 停机之后失败：自动撤回 ----------


@pytest.mark.parametrize("is_done", [False, True], ids=["before", "after"])
@pytest.mark.parametrize("step", STEPS)
def test_failure_in_any_step_restores(
    world: AdoptWorld, monkeypatch: pytest.MonkeyPatch, step: str, is_done: bool
) -> None:
    original, expected = getattr(Adoption, step), before(world)

    def fail(self: Adoption, *arguments: object) -> None:
        if is_done:
            original(self, *arguments)
        raise OSError("注入的失败")

    monkeypatch.setattr(Adoption, step, fail)
    assert world.adopt() == 4
    assert_restored(world, expected)


@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM])
@pytest.mark.parametrize("step", STEPS)
def test_stop_signal_restores(
    world: AdoptWorld, monkeypatch: pytest.MonkeyPatch, step: str, number: signal.Signals
) -> None:
    original, expected = getattr(Adoption, step), before(world)
    handlers = [signal.getsignal(item) for item in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM)]

    def interrupt(self: Adoption, *arguments: object) -> None:
        # 连接断开不算失败
        os.kill(os.getpid(), signal.SIGHUP)
        original(self, *arguments)
        os.kill(os.getpid(), number)

    monkeypatch.setattr(Adoption, step, interrupt)
    assert world.adopt() == 4
    assert_restored(world, expected)
    assert [signal.getsignal(item) for item in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM)] == handlers


@pytest.mark.parametrize("fault", ["fail", "silent", "crash"])
def test_failed_deployment_restores(world: AdoptWorld, fault: str) -> None:
    expected = before(world)
    world.deploy_fault = fault
    assert world.adopt() == 4
    assert_restored(world, expected)


@pytest.mark.parametrize(
    "containers",
    [
        {"app": {"bindings": [["8000/tcp", "0.0.0.0", "8000"]]}},  # noqa: S104 -- 正是要拒绝的
        {"slot1-llbot": {"bindings": [["3080/tcp", "127.0.0.1", "3080"]]}},
        {"slot1-egress": {"is_running": False}},
        {"slot1-egress": {"service": "caddy"}},
    ],
)
def test_wrong_containers_after_installing_restore(world: AdoptWorld, containers: dict[str, dict[str, object]]) -> None:
    expected = before(world)
    world.new_containers = containers
    assert world.adopt() == 4
    assert_restored(world, expected)


def test_unprotected_origin_after_installing_restores(world: AdoptWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    expected, original = before(world), Adoption._verify

    def verify(self: Adoption) -> None:
        world.origin = 200
        original(self)

    monkeypatch.setattr(Adoption, "_verify", verify)
    assert world.adopt() == 4
    assert_restored(world, expected)


def test_damaged_database_restores(world: AdoptWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    """备份之后才发现数据库坏了：不继续，旧部署照旧启动。"""
    original = Adoption._back_up

    def back_up(self: Adoption, record: object) -> None:
        monkeypatch.setattr("note_cue_node.adopt_backup.sqlite3.connect", broken_connect)
        original(self, record)  # type: ignore[arg-type]

    def broken_connect(*_: object, **__: object) -> sqlite3.Connection:
        raise sqlite3.DatabaseError("malformed")

    expected = before(world)
    monkeypatch.setattr(Adoption, "_back_up", back_up)
    # 假 Docker 启动旧部署时也要读库
    monkeypatch.setattr(type(world.system), "start_old_site", start_without_reading)
    assert world.adopt() == 4
    monkeypatch.undo()
    assert before(world)[0] == expected[0]
    assert not list(world.machine.paths.adopt_backup_root.glob("*/COMPLETE"))


def backups_marked_complete(world: AdoptWorld) -> list[Path]:
    return list(world.machine.paths.adopt_backup_root.glob("*/COMPLETE"))


def test_backup_without_the_database_is_not_complete(world: AdoptWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    """预检之后库被换成了符号链接：不写完成标记，恢复原来的部署。"""
    original, database = Adoption._back_up, world.source / "data/note_cue.db"

    def back_up(self: Adoption, record: AdoptRecord) -> None:
        for suffix in ("", "-wal", "-shm"):
            database.with_name(f"note_cue.db{suffix}").rename(database.with_name(f"note_cue.real{suffix}"))
        database.symlink_to("note_cue.real")
        original(self, record)

    monkeypatch.setattr(Adoption, "_back_up", back_up)
    assert world.adopt() == 4
    assert backups_marked_complete(world) == []
    assert database.is_symlink() and sorted(world.system.containers()) == ["app", "llbot"]


@pytest.mark.parametrize("suffix", ["", "-wal"])
@pytest.mark.parametrize("is_lost", [True, False], ids=["lost", "different"])
def test_database_copy_is_compared(
    world: AdoptWorld, monkeypatch: pytest.MonkeyPatch, suffix: str, is_lost: bool
) -> None:
    """备份里少了库文件，或与原来的不一样，都不写完成标记。"""
    expected, original, name = before(world), AdoptFiles.copy, f"note_cue.db{suffix}"

    def copy(self: AdoptFiles, source: Path, target: Path) -> None:
        if source != world.source / "data" / name:
            original(self, source, target)
        elif not is_lost:
            original(self, source, target)
            target.write_bytes(target.read_bytes() + bytes(4096))

    monkeypatch.setattr(AdoptFiles, "copy", copy)
    assert world.adopt() == 4
    assert backups_marked_complete(world) == []
    monkeypatch.undo()
    assert_restored(world, expected)


def test_backup_is_checked_again_after_it_is_made(world: AdoptWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    """做完之后马上再读一遍核对，坏了就不移动目录。"""
    expected, original = before(world), AdoptBackup.create

    def create(self: AdoptBackup, *arguments: Path) -> None:
        original(self, *arguments)
        [mark] = backups_marked_complete(world)
        (mark.parent / "compose.yaml").write_bytes(b"damaged")

    monkeypatch.setattr(AdoptBackup, "create", create)
    assert world.adopt() == 4
    assert_restored(world, expected)


@pytest.mark.parametrize("name", ["a\u2028b", "a\nb", "a  b", "a\\b", os.fsdecode(b"\xff\xfe")], ids=ascii)
def test_unusual_file_names(world: AdoptWorld, name: str) -> None:
    """备份能装下任何文件名，不会停机之后才发现不行。"""
    try:
        (world.source / "config" / name).write_text("x", encoding="utf-8")
    except OSError:
        pytest.skip("这个文件系统不接受这样的名字")
    world.owners.set(world.source / "config" / name, 1000, 1000)
    expected = before(world)
    assert world.adopt() == 0
    assert world.undo() == 0
    assert_restored(world, expected)


def start_without_reading(self: object, *_: object) -> None:
    system = self
    system.edit(lambda state: system.create(state, "app", params="x"))  # type: ignore[attr-defined]


def test_closed_terminal_does_not_stop_the_adoption(world: AdoptWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    application = world.application

    def broken_say(_: str) -> None:
        raise BrokenPipeError

    def broken_application() -> object:
        result = application()
        result.say = broken_say
        return result

    monkeypatch.setattr(world, "application", broken_application)
    assert world.adopt() == 0
    assert world.stage == "done"


# ---------- 断电 ----------


def kill_points(total: int, samples: int) -> list[int]:
    return list(range(1, total + 1)) if os.environ.get(ALL_KILL_POINTS) else list(spread(total, samples))


def count_changes(world: AdoptWorld, *argv: str) -> tuple[int, int]:
    """跑一遍，返回有多少次改动与退出码。"""
    TRAIL.count, TRAIL.kill_at = 0, MANY_EVENTS
    try:
        exit_code = world.command(*argv)
        return TRAIL.count, exit_code
    finally:
        TRAIL.kill_at = None


@pytest.mark.usefixtures("world")
def test_power_loss_at_any_moment(site: ReleaseSite, tmp_path: Path) -> None:
    """断电之后再运行一次 ``adopt``：先撤回，返回 4；旧部署与接管之前一模一样。"""
    rehearsal = create_world(site, tmp_path / "count")
    total, exit_code = count_changes(rehearsal, "adopt", *rehearsal.adopt_options)
    assert exit_code == 0
    seen = set()
    for point in kill_points(total, KILL_SAMPLES):
        world = create_world(site, tmp_path / f"at-{point}")
        expected = before(world)
        assert world.command_killed_at(point, "adopt", *world.adopt_options) == CRASHED, point
        stage = world.stage
        seen.add(stage)
        if stage == "":
            # 还没停机：旧部署没有动过
            assert before(world) == expected, point
        elif stage == "done":
            assert world.adopt() == 0, point
        else:
            assert world.adopt() == 4, (point, stage, world.text)
            assert_restored(world, expected)
    assert {"backing_up", "installing"} <= seen


@pytest.mark.parametrize("stage", ["stopping", "backing_up", "moving", "configuring", "installing", "verifying"])
def test_power_loss_in_every_step(world: AdoptWorld, monkeypatch: pytest.MonkeyPatch, stage: str) -> None:
    """每一步做完、下一步还没写入时断电。"""
    step = dict(zip(("stopping", "backing_up", "moving", "configuring", "installing", "verifying"), STEPS, strict=True))
    original, expected = getattr(Adoption, step[stage]), before(world)

    def die(self: Adoption, *arguments: object) -> None:
        original(self, *arguments)
        os.kill(os.getpid(), signal.SIGKILL)

    with monkeypatch.context() as patch:
        patch.setattr(Adoption, step[stage], die)
        assert world.command_killed_at(MANY_EVENTS, "adopt", *world.adopt_options) == CRASHED
    assert world.stage == stage
    assert world.command("adopt", "--status") == 0
    assert "中断" in world.text
    assert world.adopt() == 4
    assert_restored(world, expected)


def interrupted_or_done(site: ReleaseSite, root: Path, stage: str) -> tuple[AdoptWorld, Before]:
    """要撤回的服务器：刚装完新版本就断电，或早已接管完成。"""
    world = create_world(site, root)
    expected = before(world)
    if stage == "done":
        assert world.adopt() == 0
    else:
        world.deploy_fault = "power"
        assert world.command_killed_at(MANY_EVENTS, "adopt", *world.adopt_options) == CRASHED
    assert world.stage == stage
    return world, expected


@pytest.mark.parametrize("stage", ["installing", "done"])
@pytest.mark.usefixtures("world")
def test_power_loss_while_undoing(site: ReleaseSite, tmp_path: Path, stage: str) -> None:
    """撤回途中再断电，接着撤回仍能回到原样，新版本的数据也还留着。"""
    counted, _ = interrupted_or_done(site, tmp_path / "count", stage)
    total, exit_code = count_changes(counted, "adopt", "--undo", "--confirm", DOMAIN)
    assert exit_code == 0
    for point in kill_points(total, UNDO_KILL_SAMPLES):
        world, expected = interrupted_or_done(site, tmp_path / f"at-{point}", stage)
        assert world.command_killed_at(point, "adopt", "--undo", "--confirm", DOMAIN) == CRASHED, point
        assert world.undo() == 0, (point, world.text)
        assert_restored(world, expected)
        assert has_new_data(world), point


def after_adopt(world: AdoptWorld) -> Path:
    [backup] = world.machine.paths.adopt_backup_root.iterdir()
    return backup / "after-adopt"


def has_new_data(world: AdoptWorld) -> bool:
    """移走的是升级过的库，不是恢复到一半的旧库。"""
    with closing(sqlite3.connect(after_adopt(world) / "data/note_cue.db")) as connection:
        return connection.execute("SELECT 1 FROM sqlite_master WHERE name = 'app_user'").fetchone() is not None


# ---------- 撤回 ----------


def test_undo(world: AdoptWorld) -> None:
    expected = before(world)
    assert world.adopt() == 0
    assert world.undo() == 0
    assert_restored(world, expected)
    assert has_new_data(world)
    assert (after_adopt(world) / "data/llbot-slots/slots.json").is_file()
    containers = world.system.containers()
    assert world.undo() == 0
    assert world.system.containers() == containers


def test_undo_after_an_update(world: AdoptWorld) -> None:
    """接管之后更新过，恢复的仍是接管之前的数据库；旧版本的源码与镜像被清理过也能找回。"""
    expected = before(world)
    assert world.adopt() == 0
    world.machine.hub.recommended = world.machine.site.publish(6, members=bundle_members())
    assert world.command("update") == 0
    deploy_dir = world.machine.deploy_dir
    for path in sorted((deploy_dir / f"releases/{OLD_TAG}").rglob("*"), reverse=True):
        path.rmdir() if path.is_dir() else path.unlink()
    (deploy_dir / f"releases/{OLD_TAG}").rmdir()
    world.system.edit(lambda state: state["images"].pop(f"note-cue:{OLD_TAG}"))
    assert world.undo() == 0
    assert_restored(world, expected)


def test_same_release_can_be_adopted_again_but_not_an_older_one(world: AdoptWorld) -> None:
    expected = before(world)
    assert world.adopt() == 0
    assert world.undo() == 0
    world.machine.clock.now += consts.MILLIS_PER_DAY
    assert world.adopt() == 0
    assert world.undo() == 0
    assert_restored(world, expected)
    world.target = world.machine.site.publish(4, members=bundle_members())
    assert world.adopt() == 1


def backup_digests(world: AdoptWorld) -> dict[str, str]:
    [backup] = world.machine.paths.adopt_backup_root.iterdir()
    return {
        str(path): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in backup.rglob("*")
        if path.is_file() and "after-adopt" not in path.parts
    }


@pytest.mark.parametrize("stage", ["installing", "done"])
@pytest.mark.usefixtures("world")
def test_damaged_backup_is_not_used(site: ReleaseSite, tmp_path: Path, stage: str) -> None:
    world, _ = interrupted_or_done(site, tmp_path / "other", stage)
    [backup] = world.machine.paths.adopt_backup_root.iterdir()
    (backup / "data/note_cue.db").write_bytes(b"damaged")
    digests = backup_digests(world)
    database = (world.machine.deploy_dir / "data/note_cue.db").read_bytes()
    containers = world.system.containers()
    assert world.undo() == 5
    assert backup_digests(world) == digests
    assert (world.machine.deploy_dir / "data/note_cue.db").read_bytes() == database
    # 备份用不了就什么都不停；重跑也一样
    assert world.undo() == 5
    assert world.system.containers() == containers
    assert world.stage == stage


@pytest.mark.parametrize("command", ["docker stop", "docker rm"])
def test_containers_that_do_not_stop(world: AdoptWorld, command: str) -> None:
    """停不掉就不碰数据库；查清之后再运行一次能恢复。"""
    expected = before(world)
    assert world.adopt() == 0
    database = world.machine.deploy_dir / "data/note_cue.db"
    content = database.read_bytes()
    world.system.failing = command
    assert world.undo() == 5
    assert database.read_bytes() == content
    assert world.stage == "undoing"
    digests = backup_digests(world)
    world.system.failing = ""
    assert world.undo() == 0
    assert_restored(world, expected)
    assert backup_digests(world) == digests


def test_old_site_that_does_not_start(world: AdoptWorld, capsys: pytest.CaptureFixture[str]) -> None:
    expected = before(world)
    world.deploy_fault, world.is_old_site_broken = "fail", True
    assert world.adopt() == 5
    assert "adopt --undo" in capsys.readouterr().err
    digests = backup_digests(world)
    world.is_old_site_broken = False
    assert world.undo() == 0
    assert_restored(world, expected)
    assert backup_digests(world) == digests


def test_directory_created_by_someone_else_is_set_aside(world: AdoptWorld) -> None:
    expected = before(world)
    assert world.adopt() == 0
    (world.source / "releases").mkdir(parents=True)
    assert world.undo() == 0
    assert_restored(world, expected)
    [stray] = world.source.parent.glob("note-cue.stray-*")
    assert (stray / "releases").is_dir()


@pytest.mark.parametrize("names", [(".env",), ("data",), (".env", "data")], ids=["env", "data", "both"])
@pytest.mark.parametrize("stage", ["installing", "done"])
@pytest.mark.usefixtures("world")
def test_two_deployments_are_not_merged(
    site: ReleaseSite, tmp_path: Path, stage: str, names: tuple[str, ...], capsys: pytest.CaptureFixture[str]
) -> None:
    """旧位置又有了部署：拒绝，而且不停网站；移走之后能照常撤回。"""
    world, expected = interrupted_or_done(site, tmp_path / "other", stage)
    for name in names:
        (world.source / name).mkdir(parents=True)
    containers, units = world.system.containers(), world.system.state["units"]
    for _ in range(2):
        assert world.undo() == 5
        assert "都有部署" in capsys.readouterr().err
        assert world.system.containers() == containers
        assert world.system.state["units"] == units
        assert world.stage == stage
    assert (world.machine.deploy_dir / "data/note_cue.db").exists()
    assert all((world.source / name).exists() for name in names)
    world.source.rename(world.source.with_name("elsewhere"))
    assert world.undo() == 0
    assert_restored(world, expected)


def test_undo_without_the_old_image_does_not_stop_the_site(world: AdoptWorld) -> None:
    """两个标签都没了就启动不了旧版本，也要在停网站之前发现。"""
    expected = before(world)
    assert world.adopt() == 0
    tags = (f"note-cue:{OLD_TAG}", f"note-cue-adopt:{OLD_TAG}")
    world.system.edit(lambda state: [state["images"].pop(tag) for tag in tags])
    containers = world.system.containers()
    assert world.undo() == 5
    assert (world.stage, world.system.containers()) == ("done", containers)
    world.system.edit(lambda state: state["images"].update({tags[1]: "old"}))
    assert world.undo() == 0
    assert_restored(world, expected)


@pytest.mark.parametrize("is_automatic", [True, False], ids=["automatic", "manual"])
def test_stop_signals_do_not_interrupt_the_undo(
    world: AdoptWorld, monkeypatch: pytest.MonkeyPatch, is_automatic: bool
) -> None:
    """撤回停在一半比做完更糟，期间收到的停止信号都不理。"""
    expected, original = before(world), AdoptUndo._restore_directory

    def restore(self: AdoptUndo) -> None:
        for number in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
            os.kill(os.getpid(), number)
        original(self)

    monkeypatch.setattr(AdoptUndo, "_restore_directory", restore)
    if is_automatic:
        world.deploy_fault = "fail"
        assert world.adopt() == 4
    else:
        assert world.adopt() == 0
        assert world.undo() == 0
    assert_restored(world, expected)


def test_unexpected_error_while_undoing(
    world: AdoptWorld, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """意外的异常同样返回 5 并告诉人下一步；它的内容可能带着口令，不显示。"""
    expected = before(world)
    assert world.adopt() == 0

    def fail(_: AdoptUndo) -> None:
        raise KeyError(world.secrets[0])

    with monkeypatch.context() as patch:
        patch.setattr(AdoptUndo, "_restore_directory", fail)
        assert world.undo() == 5
    error = capsys.readouterr().err
    assert "adopt --undo" in error and "KeyError" in error
    assert world.secrets[0] not in error
    assert world.secrets[0] not in (world.machine.paths.log_dir / "node.log").read_text(encoding="utf-8")
    assert world.undo() == 0
    assert_restored(world, expected)


@pytest.mark.usefixtures("world")
def test_moved_directory_without_a_complete_backup(site: ReleaseSite, tmp_path: Path) -> None:
    world, _ = interrupted_or_done(site, tmp_path / "other", "installing")
    [backup] = world.machine.paths.adopt_backup_root.iterdir()
    (backup / "COMPLETE").unlink()
    assert world.adopt() == 5
    assert world.machine.deploy_dir.exists()


@pytest.mark.usefixtures("world")
def test_unreadable_state_is_replaced(site: ReleaseSite, tmp_path: Path) -> None:
    world, expected = interrupted_or_done(site, tmp_path / "other", "installing")
    world.machine.paths.state_file.write_bytes(b"{")
    assert world.adopt() == 4
    assert_restored(world, expected)


@pytest.mark.parametrize("option", ["--undo", "--finish"])
def test_domain_is_confirmed(world: AdoptWorld, option: str) -> None:
    assert world.adopt() == 0
    containers = world.system.containers()
    assert world.command("adopt", option, "--confirm", "other.example.com") == 1
    world.machine.answers = ["other.example.com"]
    assert world.command("adopt", option) == 1
    assert (world.stage, world.system.containers()) == ("done", containers)
    world.machine.answers = [DOMAIN]
    assert world.command("adopt", option) == 0


def test_finish(world: AdoptWorld) -> None:
    assert world.command("adopt", "--finish", "--confirm", DOMAIN) == 1
    assert world.adopt() == 0
    assert world.command("adopt", "--finish", "--confirm", DOMAIN) == 0
    paths = world.machine.paths
    assert not paths.adopt_backup_root.exists() and not paths.adopt_file.exists()
    assert f"note-cue-adopt:{OLD_TAG}" not in world.system.state["images"]
    assert world.command("adopt", "--undo", "--confirm", DOMAIN) == 1
    assert "app" in world.system.containers()


def test_finish_is_refused_after_undo(world: AdoptWorld) -> None:
    assert world.adopt() == 0
    assert world.undo() == 0
    assert world.command("adopt", "--finish", "--confirm", DOMAIN) == 1
    assert world.machine.paths.adopt_backup_root.exists()


# ---------- 与别的命令的关系 ----------


@pytest.mark.parametrize("command", ["run", "check", "update", "rollback", "restart", "setup", "setup-code"])
@pytest.mark.usefixtures("world")
def test_other_commands_wait_for_an_unfinished_adoption(site: ReleaseSite, tmp_path: Path, command: str) -> None:
    world, _ = interrupted_or_done(site, tmp_path / "other", "installing")
    count = len(world.log)
    assert world.command(command) == 1
    assert world.log[count:] == []


def test_rollback_points_to_undo(world: AdoptWorld, capsys: pytest.CaptureFixture[str]) -> None:
    assert world.adopt() == 0
    assert world.command("rollback") == 1
    assert "adopt --undo" in capsys.readouterr().err


def test_setup_is_refused_behind_an_external_proxy(fresh: Machine, capsys: pytest.CaptureFixture[str]) -> None:
    save_config(fresh.paths, NodeConfig(HUB_URL, fresh.hub.node_token, IMAGE_PREFIX, BASE_URL))
    fresh.paths.env_file.write_text("DEPLOY_EXTERNAL_PROXY=true\n", encoding="utf-8")
    assert fresh.command("setup", "--version", "v1.5.0", "--sequence", "5") == 1
    assert "adopt" in capsys.readouterr().err
    assert fresh.state.install_target is None


# ---------- 只动该动的（契约 N7～N10） ----------


def test_only_allowed_places_are_written(world: AdoptWorld, tmp_path: Path) -> None:
    """接管、撤回、收尾写过的每一个位置都在契约 N8 的表里。"""
    TRAIL.written = set()
    assert world.adopt() == 0
    assert world.undo() == 0
    world.machine.clock.now += consts.MILLIS_PER_DAY
    assert world.adopt() == 0
    assert world.command("adopt", "--finish", "--confirm", DOMAIN) == 0
    written, TRAIL.written = TRAIL.written, None
    paths = world.machine.paths
    allowed = (*writable_paths(paths), world.source, world.nginx.parent / "fake")
    programs = {
        paths.program.with_name(name) for name in ("note-cue-node", "note-cue-node.new", "note-cue-node.previous")
    }
    names = tuple(f".{path.name}." for path in programs)
    outside = {
        path
        for path in written
        if not any(root == path or root in path.parents for root in allowed)
        and path not in programs
        and not (path.parent == paths.program.parent and path.name.startswith(names))
        and path != Path(os.devnull)
        and (tmp_path in path.parents or not is_temporary(path))
    }
    assert outside == set()
    assert paths.adopt_file in written and paths.deploy_dir in written


def test_writable_places_match_the_contract() -> None:
    defaults = {str(path) for path in writable_paths(NodePaths(Path(consts.DEFAULT_DEPLOY_DIR)))}
    assert defaults < set(consts.ADOPT_WRITABLE_PATHS)
    contract = (ROOT / "docs/design/node-adopt/CONTRACT.md").read_text(encoding="utf-8")
    units = "`/etc/systemd/system/note-cue-node.{service,timer,path}`、`note-cue-slot-watchdog.{service,timer}`"
    assert units in contract
    for path in (*defaults, consts.PROGRAM_PATH):
        assert f"`{path}" in contract
    rest = {Path(path).name for path in consts.ADOPT_WRITABLE_PATHS if path.startswith(consts.SYSTEMD_UNIT_DIR)}
    assert rest == {
        *("note-cue-node.service", "note-cue-node.timer", "note-cue-node.path"),
        *("note-cue-slot-watchdog.service", "note-cue-slot-watchdog.timer"),
    }


def test_docker_commands_are_scoped(world: AdoptWorld) -> None:
    """没有 ``prune``、``restart``、``--force``；要删的都先按项目标签列出（契约 N7、N9）。"""
    world.deploy_fault = "fail"
    assert world.adopt() == 4
    world.deploy_fault = ""
    world.machine.clock.now += consts.MILLIS_PER_DAY
    assert world.adopt() == 0
    neighbours = world.neighbours()
    assert world.undo() == 0
    assert world.command("adopt", "--rehearse", *world.adopt_options) == 0
    text = "\n".join(world.log)
    for word in ("prune", "restart", "--force", "docker kill", "apt", "daemon-reload", "nginx"):
        assert word not in text
    for line in world.log:
        if line.startswith("docker ps --all"):
            assert re.search(r"--filter label=com\.docker\.compose\.project=note-cue(-rehearsal)?$", line)
        if line.startswith("docker network ls --quiet --no-trunc"):
            assert "--filter label=com.docker.compose.project=note-cue" in line
    assert world.neighbours() == neighbours
    assert "gitlab_default" in world.system.state["networks"]
    assert world.violations == []


def test_old_site_is_gone_before_the_backup(world: AdoptWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    """旧网站还在写库时做的备份不能用；旧 LLBot 没删掉时不能启动新槽位（契约 N10）。"""
    old_ids = {item["id"] for item in world.system.containers().values()}
    original, seen = AdoptBackup.create, []

    def create(self: AdoptBackup, *arguments: Path) -> None:
        seen.append((world.system.containers(), list(world.log)))
        original(self, *arguments)

    monkeypatch.setattr(AdoptBackup, "create", create)
    assert world.adopt() == 0
    [(containers, log)] = seen
    assert containers == {}
    [removal] = [line for line in log if line.startswith("docker rm")]
    assert old_ids == set(removal.split()[2:])
    assert world.violations == []


@pytest.mark.parametrize("service", ["app", "llbot"])
def test_leftover_old_container_is_noticed(world: AdoptWorld, monkeypatch: pytest.MonkeyPatch, service: str) -> None:
    """确认测试替身抓得住「旧容器没有删」，不会替被测代码清理。"""

    def keep_one(self: Adoption, _: str) -> None:
        def forget_others(state: dict[str, list[dict[str, object]]]) -> None:
            state["containers"] = [
                item for item in state["containers"] if item["project"] != "note-cue" or item["service"] == service
            ]

        world.system.edit(forget_others)

    monkeypatch.setattr(Adoption, "_stop_old_site", keep_one)
    assert world.adopt() == 4
    assert f"开始部署时旧容器还在：{service}" in world.violations
    assert ("slot1-llbot 启动时还有别的 LLBot" in world.violations) == (service == "llbot")


# ---------- 保密 ----------


def test_nothing_secret_is_shown_or_logged(world: AdoptWorld, capsys: pytest.CaptureFixture[str]) -> None:
    world.deploy_fault = "crash"
    assert world.adopt() == 4
    world.deploy_fault = ""
    world.machine.clock.now += consts.MILLIS_PER_DAY
    assert world.command("adopt", "--rehearse", *world.adopt_options) == 0
    assert world.adopt() == 0
    assert world.command("adopt", "--status") == 0
    assert world.undo() == 0
    captured = capsys.readouterr()
    logs = "".join(path.read_text(encoding="utf-8") for path in world.machine.paths.log_dir.iterdir())
    report = world.machine.paths.rehearsal_report.read_text(encoding="utf-8")
    adopt_file = world.machine.paths.adopt_file.read_text(encoding="utf-8")
    shown = "\n".join((captured.out, captured.err, logs, world.text, report, adopt_file, *world.log))
    assert "接管失败" in logs
    for secret in (*world.secrets, EMAIL, world.machine.hub.node_token):
        assert secret not in shown
    assert OWNER not in logs + report + adopt_file


# ---------- 与前台、迁移一致 ----------


def test_single_user_revision_matches_the_migration() -> None:
    text = (ROOT / "migrations/versions/c5e8a1d4f7b2_multi_user.py").read_text(encoding="utf-8")
    match = re.search(r"^down_revision[^=]*= \"(\w+)\"", text, re.MULTILINE)
    assert match is not None and match.group(1) == consts.SINGLE_USER_REVISION


def test_owner_formats_match_the_app() -> None:
    """接受的用户名与邮箱，前台都要接受；否则启动后 owner 仍是占位值，接管会失败。"""
    text = (ROOT / "src/note_cue/consts/auth_consts.py").read_text(encoding="utf-8")
    assert f'USERNAME_PATTERN = re.compile(r"{USERNAME_PATTERN.pattern}")' in text
    match = re.search(r'^EMAIL_PATTERN = re\.compile\(r"(.+)"\)$', text, re.MULTILINE)
    assert match is not None
    for email in (EMAIL, "a.b+c_d-e@mail.example.co", "x@y.zz"):
        assert EMAIL_PATTERN.fullmatch(email) and re.fullmatch(match.group(1), email)
    for email in ("a%b@example.com", "a@b", "a b@example.com", "", "A@example.com"):
        assert EMAIL_PATTERN.fullmatch(email) is None


def test_rehearsal_compose_matches_the_constants() -> None:
    text = (ROOT / "deploy/compose.rehearsal.yaml").read_text(encoding="utf-8")
    assert f"name: {consts.REHEARSAL_PROJECT_NAME}\n" in text
    assert f"mem_limit: {consts.REHEARSAL_MEMORY_LIMIT}\n" in text
    assert f"memswap_limit: {consts.REHEARSAL_MEMORY_LIMIT}\n" in text
    assert f"ipv4_address: {consts.REHEARSAL_APP_IP}\n" in text
    assert f"subnet: {consts.REHEARSAL_SUBNET}\n" in text
    assert "internal: true" in text and "ports:" not in text and "llbot" not in text
