"""接管测试用的假服务器：旧部署、同机的无关服务、假 Docker 与 systemd。

- 假 Docker 的状态在文件里，子进程被 ``SIGKILL`` 之后主进程仍看得到；违反约定的命令记进 ``violations``。
- 测试不以 root 运行，改属主用一张 inode 表代替。
- 审计钩子收集写入的位置，并能在第 N 次改动之前杀掉进程，用来模拟断电。
"""

import fcntl
import hashlib
import io
import json
import os
import secrets
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from note_cue_node.adopt_host import AdoptHost
from note_cue_node.cli import Application, run_command_line
from note_cue_node.config import NodeConfig, save_config
from note_cue_node.consts import (
    ADOPT_NETWORK_NAME,
    ADOPT_PROJECT_NAME,
    REHEARSAL_PROJECT_NAME,
    SINGLE_USER_REVISION,
    UpdateErrorCode,
    UpdateResult,
)
from note_cue_node.context import NodeContext
from note_cue_node.deployment import AppStatus, Deployment, DeployOutcome, SlotCounts
from note_cue_node.env_file import read_env_value
from note_cue_node.files import dump_json
from note_cue_node.state import ReleaseTarget

from .conftest import (
    BASE_URL,
    HUB_URL,
    IMAGE_PREFIX,
    Machine,
    ReleaseSite,
    commit_of,
    create_machine,
)

ROOT = Path(__file__).parents[2]
DOMAIN = "note.example.com"
OWNER = "linlan"
EMAIL = "someone@example.com"
OLD_TAG = hashlib.sha1(b"old", usedforsecurity=False).hexdigest()
OLD_USER = 1000
MULTI_USER_REVISION = "f" * 12
TABLES = ("raw_message", "notice_item", "item_source", "feedback", "llm_usage", "notification_log")
SECRET_BYTES = 24
APP_BINDING = [["8000/tcp", "127.0.0.1", "8000"]]
LLBOT_BINDINGS = [["3001/tcp", "127.0.0.1", "3001"], ["3080/tcp", "127.0.0.1", "3080"]]
WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT
CHANGING_EVENTS = frozenset(
    {"os.rename", "os.remove", "os.mkdir", "os.rmdir", "os.chmod", "os.symlink", "os.link", "os.truncate"}
)
F_GETPATH = 50
PATH_BUFFER = 1024


# ---------- 审计钩子 ----------


class AuditTrail:
    """全进程只有一个，装上就取不掉，平时关着。"""

    def __init__(self) -> None:
        self.owners: OwnerTable | None = None
        self.written: set[Path] | None = None
        self.kill_at: int | None = None
        self.count = 0
        self._is_busy = False
        sys.addaudithook(self._handle)

    def reset(self) -> None:
        """全部关掉。"""
        self.owners, self.written, self.kill_at, self.count = None, None, None, 0

    def _handle(self, event: str, arguments: tuple[Any, ...]) -> None:
        is_off = self.owners is None and self.written is None and self.kill_at is None
        if is_off or self._is_busy or (event != "open" and event not in CHANGING_EVENTS):
            return
        if event == "open" and not (isinstance(arguments[2], int) and arguments[2] & WRITE_FLAGS):
            return
        self._is_busy = True
        try:
            self._record(event, arguments)
        finally:
            self._is_busy = False

    def _record(self, event: str, arguments: tuple[Any, ...]) -> None:
        if isinstance(arguments[0], int):
            return
        paths = [_absolute(arguments[0], _directory_of(event, arguments, 0))]
        if event == "os.symlink":
            # 第一个参数只是链接的内容
            paths = [_absolute(arguments[1], int(arguments[2]))]
        elif event in ("os.rename", "os.link"):
            paths.append(_absolute(arguments[1], _directory_of(event, arguments, 1)))
        self.count += 1
        if self.kill_at is not None and self.count == self.kill_at:
            os.kill(os.getpid(), signal.SIGKILL)
        if self.written is not None:
            self.written.update(paths)
        if self.owners is not None:
            # inode 会被重新分配，删掉或被覆盖的文件要从表里去掉
            if event in ("os.remove", "os.rmdir"):
                self.owners.forget(paths[0])
            elif event == "os.rename":
                self.owners.forget(paths[1])


def _directory_of(event: str, arguments: tuple[Any, ...], index: int) -> int:
    if event in ("os.rename", "os.link"):
        return int(arguments[2 + index])
    if event in ("os.remove", "os.rmdir"):
        return int(arguments[1])
    return int(arguments[2]) if event in ("os.mkdir", "os.chmod") else -1


def _absolute(path: Any, directory: int) -> Path:
    text = os.fsdecode(path)
    if directory < 0 or os.path.isabs(text):
        return Path(os.path.abspath(text))
    if sys.platform == "darwin":
        base = os.fsdecode(fcntl.fcntl(directory, F_GETPATH, bytes(PATH_BUFFER)).split(b"\0", 1)[0])
    else:
        base = os.readlink(f"/proc/self/fd/{directory}")
    return Path(base) / text


TRAIL = AuditTrail()


class OwnerTable:
    """inode → 属主；没记过的归 root，与真正以 root 运行时新建的文件一样。"""

    def __init__(self, path: Path) -> None:
        self._descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)

    def get(self, path: Path) -> tuple[int, int]:
        """代替 ``lstat`` 的属主。"""
        return self._load().get(path.lstat().st_ino, (0, 0))

    def set(self, path: Path, uid: int, gid: int) -> None:
        """代替 ``lchown``。"""
        os.write(self._descriptor, f"{path.lstat().st_ino} {uid} {gid}\n".encode())

    def forget(self, path: Path) -> None:
        """文件要被删掉了。"""
        if os.path.lexists(path):
            self.set(path, 0, 0)

    def _load(self) -> dict[int, tuple[int, int]]:
        content = os.pread(self._descriptor, os.fstat(self._descriptor).st_size, 0).decode()
        rows = (map(int, line.split()) for line in content.splitlines())
        return {inode: (uid, gid) for inode, uid, gid in rows}


# ---------- 假 Docker ----------


class FakeSystem:
    """``AdoptHost.run`` 的替身。"""

    def __init__(self, path: Path) -> None:
        self._path = path
        self.failing = ""
        """命令里含有它就失败。"""

    @property
    def state(self) -> dict[str, Any]:
        """全部状态的一份副本。"""
        document: dict[str, Any] = json.loads(self._path.read_text(encoding="utf-8"))
        return document

    def save(self, state: dict[str, Any]) -> None:
        """原子写回。"""
        temporary = self._path.with_suffix(".tmp")
        temporary.write_text(json.dumps(state), encoding="utf-8")
        temporary.replace(self._path)

    def edit(self, change: Callable[[dict[str, Any]], object]) -> None:
        """改一次状态。"""
        state = self.state
        change(state)
        self.save(state)

    def containers(self, project: str = ADOPT_PROJECT_NAME) -> dict[str, dict[str, Any]]:
        """服务名到容器。"""
        return {item["service"]: item for item in self.state["containers"] if item["project"] == project}

    def create(self, state: dict[str, Any], service: str, project: str = ADOPT_PROJECT_NAME, **fields: Any) -> None:
        """建一个正在运行的容器。同一时刻只能有一个登录 QQ 的 LLBot（契约 N10）。"""
        is_llbot = service.endswith("llbot")
        if is_llbot and any(
            item["service"].endswith("llbot") and item["project"] == project for item in state["containers"]
        ):
            state["violations"].append(f"{service} 启动时还有别的 LLBot")
        state["counter"] += 1
        identifier = hashlib.sha256(str(state["counter"]).encode()).hexdigest()
        state["containers"].append(
            {
                "id": identifier,
                "service": service,
                "project": project,
                "working_dir": "",
                "image": f"registry.test/{service}",
                "is_running": True,
                "started_at": str(state["counter"]),
                "bindings": [],
                "params": "",
                **fields,
            }
        )

    # ---------- 命令 ----------

    def run(
        self, command: Sequence[str], environment: Mapping[str, str], timeout: int, directory: Path | None = None
    ) -> bytes | None:
        """代替 ``run_command``。"""
        assert timeout > 0
        line = " ".join(command)
        self.edit(lambda state: state["log"].append(line))
        if self.failing and self.failing in line:
            return None
        name, *arguments = command
        if name == "ip":
            return "\n".join(self.state["routes"]).encode()
        if name == "docker":
            output = self._docker(arguments, environment, directory)
        elif name.endswith("systemctl"):
            output = self._systemctl(arguments)
        else:
            return _run_real(command, environment, directory)
        return None if output is None else output.encode()

    def _systemctl(self, arguments: list[str]) -> str | None:
        action, *rest = arguments
        units = [unit for unit in rest if not unit.startswith("--")]
        state = self.state
        if action in ("is-enabled", "is-active"):
            return "" if units[0] in state["units"] else None
        if action == "enable":
            state["units"] = sorted({*state["units"], *units})
        elif action == "disable":
            state["units"] = sorted(set(state["units"]) - set(units))
        else:
            state["violations"].append(f"systemctl {action}")
        self.save(state)
        return ""

    def _docker(self, arguments: list[str], environment: Mapping[str, str], directory: Path | None) -> str | None:
        state = self.state
        action, *rest = arguments
        if action == "version":
            return str(state["docker_version"])
        if action == "info":
            return str(state["docker_dir"])
        if action == "compose":
            return self._compose(rest, environment, directory)
        if action == "ps":
            return self._ps(state, rest)
        if action == "inspect":
            wanted = rest[2:]
            return "\n".join(_container_json(item) for item in state["containers"] if item["id"] in wanted)
        if action == "network":
            return self._network(state, rest)
        if action == "image":
            return self._image(state, rest)
        if action == "pull":
            state["images"][rest[-1]] = rest[-1]
        elif action == "tag":
            if rest[0] not in state["images"]:
                return None
            state["images"][rest[1]] = state["images"][rest[0]]
        elif action in ("stop", "rm"):
            self._stop_or_remove(state, action, rest)
        else:
            state["violations"].append(f"docker {action}")
        self.save(state)
        return ""

    def _stop_or_remove(self, state: dict[str, Any], action: str, arguments: list[str]) -> None:
        ids = {item for item in arguments if len(item) == hashlib.sha256().digest_size * 2}
        for item in state["containers"]:
            if item["id"] in ids and item["project"] not in (ADOPT_PROJECT_NAME, REHEARSAL_PROJECT_NAME):
                state["violations"].append(f"{action} 了别的项目的 {item['service']}")
        if action == "stop":
            for item in state["containers"]:
                item["is_running"] = item["is_running"] and item["id"] not in ids
        else:
            # 没停下的容器不加 --force 删不掉
            state["containers"] = [item for item in state["containers"] if item["is_running"] or item["id"] not in ids]

    def _ps(self, state: dict[str, Any], arguments: list[str]) -> str:
        if "--all" in arguments:
            project = arguments[-1].rpartition("=")[2]
            assert arguments[-1].startswith("label=com.docker.compose.project=")
            return "\n".join(item["id"] for item in state["containers"] if item["project"] == project)
        return "\n".join(f"{item['id']} {item['project']}" for item in state["containers"] if item["is_running"])

    def _network(self, state: dict[str, Any], arguments: list[str]) -> str | None:
        action, *rest = arguments
        networks = state["networks"]
        if action == "ls":
            filters = [text for text in rest if "=" in text]
            for text in filters:
                key, _, value = text.partition("=")
                if key == "name":
                    networks = {name: item for name, item in networks.items() if f"^{name}$" == value.replace("\\", "")}
                else:
                    wanted = value.rpartition("=")[2]
                    networks = {name: item for name, item in networks.items() if item["project"] == wanted}
            return "\n".join(networks)
        if action == "inspect":
            if "println" in rest[1]:
                return "\n".join(networks[name]["subnet"] for name in rest[2:])
            item = networks[rest[-1]]
            project = next(iter([item["project"]]))
            members = {box["id"]: {} for box in state["containers"] if box["project"] == project}
            members.update({name: {} for name in item.get("strangers", [])})
            return json.dumps(
                {
                    "labels": {"com.docker.compose.project": project},
                    "ipam": [{"Subnet": item["subnet"], "Gateway": item["gateway"]}],
                    "containers": members,
                }
            )
        for name in rest:
            if networks[name]["project"] not in (ADOPT_PROJECT_NAME, REHEARSAL_PROJECT_NAME):
                state["violations"].append(f"删了别的项目的网络 {name}")
            del networks[name]
        self.save(state)
        return ""

    def _image(self, state: dict[str, Any], arguments: list[str]) -> str | None:
        if arguments[-1] not in state["images"]:
            return None
        if arguments[0] == "rm":
            del state["images"][arguments[-1]]
            self.save(state)
        return "sha256:x"

    # ---------- compose ----------

    def _compose(self, arguments: list[str], environment: Mapping[str, str], directory: Path | None) -> str | None:
        if arguments[0] == "version":
            return str(self.state["compose_version"])
        assert directory is not None
        if "--project-directory" in arguments:
            return self._rehearse(arguments, environment, directory)
        assert arguments[:4] == ["-f", "compose.yaml", "-f", "deploy/compose.deploy.yaml"]
        self.start_old_site(directory, environment["NOTE_CUE_TAG"], " ".join(arguments[4:]))
        return ""

    def start_old_site(self, directory: Path, tag: str, options: str) -> None:
        """像旧部署那样启动两个容器；逐个启动，中间可能断电。"""
        image = f"note-cue:{tag}"
        assert image in self.state["images"]
        texts = [(directory / name).read_bytes() for name in (".env", "compose.yaml", "deploy/compose.deploy.yaml")]
        params = hashlib.sha256(b"\0".join([*texts, options.encode()])).hexdigest()
        with closing(sqlite3.connect(f"{(directory / 'data/note_cue.db').as_uri()}?mode=ro", uri=True)) as database:
            assert database.execute("SELECT version_num FROM alembic_version").fetchall() == [(SINGLE_USER_REVISION,)]
        network = {"project": ADOPT_PROJECT_NAME, "subnet": "172.29.254.0/24", "gateway": "172.29.254.1"}
        self.edit(lambda state: state["networks"].update({ADOPT_NETWORK_NAME: network}))
        common = {"working_dir": str(directory), "params": params}
        running = self.containers()
        if "llbot" not in running:
            self.edit(lambda state: self.create(state, "llbot", bindings=LLBOT_BINDINGS, **common))
        if "app" not in running:
            self.edit(lambda state: self.create(state, "app", image=image, bindings=APP_BINDING, **common))

    def _rehearse(self, arguments: list[str], environment: Mapping[str, str], directory: Path) -> str | None:
        database = directory / "data/note_cue.db"
        if "migrate" in arguments:
            migrate(database)
            self.edit(lambda state: state.update(rehearsal_image=environment["REHEARSAL_IMAGE"]))
            for table in self.state["shrinking_tables"]:
                with closing(sqlite3.connect(database)) as connection, connection:
                    connection.execute(f"DELETE FROM {table}")  # noqa: S608 -- 测试里的固定表名
            return ""
        if "up" in arguments:
            start_app(database, directory / ".env")
            network = {"project": REHEARSAL_PROJECT_NAME, "subnet": "172.29.253.0/24", "gateway": ""}
            self.edit(lambda state: state["networks"].update({f"{REHEARSAL_PROJECT_NAME}_default": network}))
            self.edit(lambda state: self.create(state, "app", REHEARSAL_PROJECT_NAME))
            return ""
        assert "exec" in arguments
        return json.dumps(self.state["memory"]) if "memory.peak" in arguments[-1] else ""


def _run_real(command: Sequence[str], environment: Mapping[str, str], directory: Path | None) -> bytes | None:
    """生成槽位用发布包里真正的脚本。"""
    result = subprocess.run(  # noqa: S603 -- 固定的参数
        list(command), env=dict(environment), cwd=directory, capture_output=True, timeout=60, check=False
    )
    return result.stdout if result.returncode == 0 else None


def _container_json(item: Mapping[str, Any]) -> str:
    bindings: dict[str, list[dict[str, str]]] = {}
    for port, address, host_port in item["bindings"]:
        bindings.setdefault(port, []).append({"HostIp": address, "HostPort": host_port})
    return json.dumps(
        {
            "id": item["id"],
            "image": item["image"],
            "labels": {
                "com.docker.compose.project": item["project"],
                "com.docker.compose.service": item["service"],
                "com.docker.compose.project.working_dir": item["working_dir"],
            },
            "is_running": item["is_running"],
            "started_at": item["started_at"],
            "bindings": bindings,
        }
    )


# ---------- 数据库 ----------


def migrate(database: Path) -> None:
    """单用户库升级成多用户库的替身；已经升级过就不动。"""
    with closing(sqlite3.connect(database)) as connection, connection:
        if connection.execute("SELECT version_num FROM alembic_version").fetchall() == [(MULTI_USER_REVISION,)]:
            return
        connection.execute("CREATE TABLE app_user (username TEXT, email TEXT, password_hash TEXT, role TEXT)")
        connection.execute(
            "INSERT INTO app_user SELECT 'owner', 'x', value, 'owner' FROM app_setting WHERE key LIKE 'dashboard%'"
        )
        connection.execute("UPDATE alembic_version SET version_num = ?", (MULTI_USER_REVISION,))


def start_app(database: Path, env_file: Path) -> None:
    """新版本启动时把占位账号换成设置里的 owner。"""
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("UPDATE app_user SET username = ?", (read_env_value(env_file, "OWNER_USERNAME"),))


def _create_old_database(path: Path, scratch: Path, password_hash: str) -> None:
    """有一部分内容还在 ``-wal`` 里，与正在使用的库一样。"""
    source = scratch / "source.db"
    with closing(sqlite3.connect(source)) as connection:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("CREATE TABLE alembic_version (version_num TEXT)")
        connection.execute("CREATE TABLE app_setting (key TEXT, value TEXT)")
        for table in TABLES:
            connection.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY, content TEXT)")
        connection.commit()
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        connection.execute("INSERT INTO alembic_version VALUES (?)", (SINGLE_USER_REVISION,))
        connection.execute("INSERT INTO app_setting VALUES ('dashboard_password_hash', ?)", (password_hash,))
        for table in TABLES:
            connection.executemany(f"INSERT INTO {table} (content) VALUES (?)", [("旧",)] * 3)  # noqa: S608
        connection.commit()
        for suffix in ("", "-wal", "-shm"):
            shutil.copyfile(f"{source}{suffix}", f"{path}{suffix}")


# ---------- 假的部署脚本 ----------


def _is_old_site(item: Mapping[str, Any]) -> bool:
    """旧部署的容器带着启动参数的哈希，节点版本的没有。"""
    return item["project"] == ADOPT_PROJECT_NAME and bool(item["params"])


def _check_old_site_is_gone(state: dict[str, Any]) -> None:
    """旧网站还能写库、旧 LLBot 还登录着 QQ 时不能部署（契约 N10）。"""
    if left := [item["service"] for item in state["containers"] if _is_old_site(item)]:
        state["violations"].append(f"开始部署时旧容器还在：{'、'.join(left)}")


class FakeDeployment(Deployment):
    """``deploy.sh --node`` 的替身：迁移真的 SQLite，在假 Docker 里建容器。"""

    def __init__(self, world: "AdoptWorld") -> None:
        super().__init__(world.machine.paths, sleep=lambda _: None)
        self._world = world

    def run_script(self, script_commit: str, arguments: Sequence[str], **options: Any) -> DeployOutcome | None:
        """部署一个版本；``deploy_fault`` 为 ``fail`` 时在迁移之后失败，且没能恢复。"""
        paths, system = self._world.machine.paths, self._world.system
        assert (paths.releases_dir / script_commit / "deploy/deploy.sh").is_file()
        if arguments[0] == "--recover":
            return None
        system.edit(_check_old_site_is_gone)
        deploy_dir, commit = paths.deploy_dir, arguments[0]
        release = paths.release_dir(commit)
        database = deploy_dir / "data/note_cue.db"
        (deploy_dir / ".deploy-journal").write_text("stage=backup\n", encoding="utf-8")
        (deploy_dir / "data/backups").mkdir(exist_ok=True)
        shutil.copyfile(database, deploy_dir / "data/backups/auto-20270111T080000Z-0000000.db")
        shutil.copyfile(release / "compose.yaml", deploy_dir / "compose.yaml")
        shutil.copytree(release / "deploy", deploy_dir / "deploy", dirs_exist_ok=True)
        (deploy_dir / "deploy/compose.deploy.yaml").unlink(missing_ok=True)
        # SQLite 自己删这两个文件，审计钩子看不到；Linux 会马上把它们的 inode 分给新文件
        for suffix in ("-wal", "-shm"):
            self._world.owners.forget(database.with_name(database.name + suffix))
        migrate(database)
        if self._world.deploy_fault == "fail":
            return self._report(UpdateResult.FAILED, UpdateErrorCode.RESTORE_FAILED.value)
        if self._world.deploy_fault == "silent":
            return None
        if self._world.deploy_fault == "crash":
            raise RuntimeError(self._world.secrets[0])
        start_app(database, paths.env_file)
        system.edit(self._start_containers)
        if self._world.deploy_fault == "power":
            os.kill(os.getpid(), signal.SIGKILL)
        (deploy_dir / ".deploy-journal").unlink()
        (deploy_dir / ".deploy-record").write_text(f"current={commit}\n", encoding="utf-8")
        return self._report(UpdateResult.SUCCEEDED, "")

    def _start_containers(self, state: dict[str, Any]) -> None:
        network = {"project": ADOPT_PROJECT_NAME, "subnet": "172.29.254.0/24", "gateway": "172.29.254.1"}
        state["networks"][ADOPT_NETWORK_NAME] = network
        # 只换掉上一个节点版本的容器；旧部署的要由接管自己删，这里不能替它做
        state["containers"] = [
            item for item in state["containers"] if item["project"] != ADOPT_PROJECT_NAME or _is_old_site(item)
        ]
        for service, bindings in (("slot1-egress", []), ("slot1-llbot", []), ("app", APP_BINDING)):
            self._world.system.create(state, service, bindings=bindings, **self._world.new_containers.get(service, {}))

    def _report(self, result: UpdateResult, error_code: str) -> DeployOutcome:
        document = {"result": result, "error_code": error_code}
        self._paths.result_file.write_bytes(dump_json(document))
        return DeployOutcome(result, error_code)

    def app_status(self) -> AppStatus:
        """容器里的检查。"""
        return AppStatus("app" in self._world.system.containers(), SlotCounts(1, 0))

    def is_healthy(self) -> bool:
        """容器里的检查。"""
        return self.app_status().is_healthy


# ---------- 整台服务器 ----------


@dataclass
class AdoptWorld:
    """装着旧部署、已经登记过的服务器。"""

    machine: Machine
    source: Path
    system: FakeSystem
    owners: OwnerTable
    nginx: Path
    secrets: list[str]
    target: ReleaseTarget
    origin: int = 403
    memory_mb: int = 900
    has_systemd: bool = True
    is_hub_up: bool = True
    deploy_fault: str = ""
    is_old_site_broken: bool = False
    new_containers: dict[str, dict[str, Any]] = field(default_factory=dict)

    @property
    def text(self) -> str:
        """终端上显示过的文字。"""
        return self.machine.text

    @property
    def stage(self) -> str:
        """``adopt.json`` 里的阶段，没有文件时为空串。"""
        path = self.machine.paths.adopt_file
        return json.loads(path.read_text(encoding="utf-8"))["stage"] if path.exists() else ""

    @property
    def violations(self) -> list[str]:
        """假 Docker 记下的违规。"""
        return list(self.system.state["violations"])

    @property
    def log(self) -> list[str]:
        """运行过的外部命令。"""
        return list(self.system.state["log"])

    def host(self) -> AdoptHost:
        """用替身组装。"""
        return AdoptHost(
            run=self.system.run,
            get_owner=self.owners.get,
            set_owner=self.owners.set,
            available_memory_mb=lambda: self.memory_mb,
            local_site_status=self._local_site_status,
            origin_status=lambda _: self.origin,
            has_systemd=lambda: self.has_systemd,
            is_hub_reachable=lambda _: self.is_hub_up,
            nginx_dir=self.nginx,
        )

    def _local_site_status(self) -> int:
        app = self.system.containers().get("app")
        if app is None or not app["is_running"] or (app["params"] and self.is_old_site_broken):
            return 0
        return 200

    def context(self) -> NodeContext:
        """换掉部署脚本的依赖。"""
        context = self.machine.context()
        context.deployment = FakeDeployment(self)
        return context

    def application(self) -> Application:
        """组装命令行。"""
        application = self.machine.application()
        application.context, application.adopt_host = self.context(), self.host()
        return application

    def command(self, *argv: str) -> int:
        """执行一条命令，返回退出码。"""
        TRAIL.owners = self.owners
        try:
            return run_command_line(argv, self.application)
        finally:
            TRAIL.owners = None

    def command_killed_at(self, count: int, *argv: str) -> int:
        """在子进程里执行，第 ``count`` 次改动之前断电。返回退出码，断电时是负数。"""
        pid = os.fork()
        if pid == 0:
            sys.stderr = io.StringIO()
            TRAIL.count, TRAIL.kill_at = 0, count
            exit_code = 99
            try:
                exit_code = self.command(*argv)
            finally:
                os._exit(exit_code)
        return os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])

    @property
    def adopt_options(self) -> tuple[str, ...]:
        """正式接管与演练的参数。"""
        return (
            *("--from", str(self.source), "--domain", DOMAIN, "--owner-username", OWNER, "--owner-email", EMAIL),
            *("--version", self.target.version, "--sequence", str(self.target.sequence)),
        )

    def adopt(self) -> int:
        """正式接管。"""
        return self.command("adopt", *self.adopt_options)

    def check(self) -> int:
        """只检查。"""
        return self.command("adopt", "--check", "--from", str(self.source), "--domain", DOMAIN)

    def undo(self) -> int:
        """撤回。"""
        return self.command("adopt", "--undo", "--confirm", DOMAIN)

    def snapshot(self) -> dict[str, tuple[int, tuple[int, int], bytes]]:
        """旧部署的内容、权限与属主。

        不比较部署脚本留在 ``data/backups`` 里的自动备份，以及 ``-shm``：它是 SQLite 的共享内存，只读打开也会改。
        """
        result = {}
        for path in sorted([self.source, *self.source.rglob("*")]):
            name = path.relative_to(self.source).as_posix()
            if name.startswith("data/backups/auto-") or name.endswith("-shm"):
                continue
            is_file = path.is_file() and not path.is_symlink()
            content = path.read_bytes() if is_file else os.readlink(path).encode() if path.is_symlink() else b""
            result[name] = (path.lstat().st_mode, self.owners.get(path), content)
        return result

    def startup(self) -> dict[str, tuple[Any, ...]]:
        """旧容器的启动参数，不含每次都变的 ID 与时间。"""
        keys = ("image", "working_dir", "is_running", "bindings", "params")
        return {name: tuple(item[key] for key in keys) for name, item in self.system.containers().items()}

    def neighbours(self) -> list[dict[str, Any]]:
        """无关项目的容器。"""
        projects = (ADOPT_PROJECT_NAME, REHEARSAL_PROJECT_NAME)
        return [item for item in self.system.state["containers"] if item["project"] not in projects]


def bundle_members() -> dict[str, tuple[bytes, int]]:
    """发布包里接管要用到的真文件。"""
    names = ("deploy/gen_slots.py", "deploy/compose.rehearsal.yaml", "deploy/compose.node.yaml")
    return {name: ((ROOT / name).read_bytes(), 0o644) for name in names}


def create_world(site: ReleaseSite, root: Path) -> AdoptWorld:
    """在新目录 ``root`` 下布置一台已登记、装着旧部署的服务器。"""
    root.mkdir()
    machine = create_machine(root, site)
    save_config(machine.paths, NodeConfig(HUB_URL, machine.hub.node_token, IMAGE_PREFIX, BASE_URL))
    fake_dir = root / "fake"
    fake_dir.mkdir()
    machine.paths.public_dir.mkdir(exist_ok=True)
    shutil.rmtree(machine.paths.deploy_dir)
    generated = [secrets.token_hex(SECRET_BYTES) for _ in range(4)]
    source = root / "home" / "note-cue"
    for name in ("deploy", "data/llbot", "data/backups", "data/records", "config", f"releases/{OLD_TAG}/deploy"):
        (source / name).mkdir(parents=True)
    files = {
        ".env": f"SESSION_SECRET={generated[0]}\nDASHBOARD_PASSWORD='{generated[1]}'\n"
        f"CALENDAR_TOKEN={generated[2]} # 日历\nTIMEZONE=Asia/Shanghai\n",
        ".env.save": f"SESSION_SECRET={generated[0]}\n",
        "compose.yaml": "name: note-cue # 旧\n",
        "deploy/compose.deploy.yaml": "services: {} # 旧\n",
        "deploy/deploy.sh": "#!/bin/bash\n",
        ".deploy.lock": "",
        "config/profile.yaml": "major: 旧\n",
        "data/llbot/webui_token.txt": generated[3],
        "data/records/day.jsonl": "{}\n",
        f"releases/{OLD_TAG}/compose.yaml": "name: note-cue # 旧\n",
        f"releases/{OLD_TAG}/deploy/deploy.sh": "#!/bin/bash\n",
    }
    for name, content in files.items():
        (source / name).write_text(content, encoding="utf-8")
    (source / "deploy/current.sh").symlink_to("deploy.sh")
    (source / ".env").chmod(0o640)
    (source / "deploy/deploy.sh").chmod(0o775)
    (source / "config/profile.yaml").chmod(0o600)
    _create_old_database(source / "data/note_cue.db", fake_dir, f"scrypt${generated[1]}")
    owners = OwnerTable(fake_dir / "owners")
    for path in [source, *source.rglob("*")]:
        owners.set(path, OLD_USER, OLD_USER)
    nginx = root / "nginx"
    nginx.mkdir()
    (nginx / "note-cue.conf").write_text("server {}\n", encoding="utf-8")
    system = FakeSystem(fake_dir / "system.json")
    system.save(
        {
            "counter": 0,
            "containers": [],
            "networks": {"gitlab_default": {"project": "gitlab", "subnet": "172.18.0.0/16", "gateway": "172.18.0.1"}},
            "images": {f"note-cue:{OLD_TAG}": "old"},
            "units": [],
            "log": [],
            "violations": [],
            "routes": ["default via 10.0.0.1 dev eth0", "10.0.0.0/22 dev eth0"],
            "docker_version": "29.1.3",
            "compose_version": "2.40.3",
            "docker_dir": str(root),
            "memory": {"peak": 200 * 2**20, "limit": 512 * 2**20, "oom": 0},
            "shrinking_tables": [],
        }
    )
    system.edit(lambda state: system.create(state, "web", "gitlab"))
    system.start_old_site(source, OLD_TAG, "--profile llbot up -d --no-build --pull never")
    target = machine.site.publish(5, members=bundle_members())
    return AdoptWorld(machine, source, system, owners, nginx, generated, target)


def is_temporary(path: Path) -> bool:
    """标准库在系统临时目录里直接建的文件。"""
    parents = {Path(tempfile.gettempdir()), Path(tempfile.gettempdir()).resolve()}
    return any(parent in path.parents and path.relative_to(parent).parts[0].startswith("tmp") for parent in parents)


def spread(total: int, samples: int) -> Iterator[int]:
    """在 1 到 ``total`` 之间均匀取若干个。"""
    yield from sorted({max(1, round(total * (index + 0.5) / samples)) for index in range(samples)})


NEW_COMMIT = commit_of(5)
