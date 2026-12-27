"""假的 ``docker`` 命令，供 ``test_deploy_node.py`` 以子进程运行：用文件记住镜像、容器与数据库，能模拟失败与断电。

状态都在环境变量 ``FAKE_STATE`` 指向的目录里：

- ``images.json``：镜像名 → 镜像 ID；``app``：app 容器创建时的镜像名（没有这个文件就是没有容器）。
- ``schemas.json``：版本哈希 → 数据库结构。当前结构写在部署目录的 ``data/note_cue.db`` 第一行，后面是数据。
- ``services``：除 app 以外还有哪些服务的容器（含已停止的），每行一个；没有这个文件就是没有。
- ``log``：每次调用一行，``[<NOTE_CUE_TAG 首字母>] <参数>``。

``FAKE_FAIL`` 命中这一行就以非 0 退出，``FAKE_KILL`` 命中就强行结束整个进程组（部署脚本也在内）；后者在
``FAKE_KILL_AFTER=true`` 时等命令做完再动手。
"""

import json
import os
import re
import signal
import sys
from pathlib import Path

STATE = Path(os.environ["FAKE_STATE"])
DATABASE = Path("data/note_cue.db")
BACKUPS = Path("data/backups")
TAG = os.environ.get("NOTE_CUE_TAG", "")
APP_REPO = "note-cue:"
SERVICE_FORMAT = '{{.Label "com.docker.compose.service"}}'


def _load(name: str) -> dict[str, str]:
    path = STATE / name
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def _matches(variable: str, line: str) -> bool:
    pattern = os.environ.get(variable, "")
    return bool(pattern) and re.search(pattern, line) is not None


def _schema() -> str:
    return DATABASE.read_text(encoding="utf-8").splitlines()[0] if DATABASE.exists() else ""


def _app_tag() -> str:
    path = STATE / "app"
    return path.read_text(encoding="utf-8").removeprefix(APP_REPO) if path.exists() else ""


def _guard(arguments: list[str]) -> int:
    command, *rest = arguments
    if command == "check":
        schema, wanted = _schema(), _load("schemas.json")[TAG]
        if schema > wanted:
            return 3
        state = "fresh" if not schema else "current" if schema == wanted else "upgrade"
        print(f"state={state}\nrevision={schema}\nbackend=sqlite\nis_external=false\ndatabase=")
    elif command == "backup":
        BACKUPS.mkdir(exist_ok=True)
        (BACKUPS / rest[0]).write_bytes(DATABASE.read_bytes())
    elif command == "restore":
        DATABASE.write_bytes((BACKUPS / rest[0]).read_bytes())
    return 0


def _image(arguments: list[str]) -> int:
    images = _load("images.json")
    if arguments[0] == "inspect":
        name = arguments[-1]
        if name not in images:
            return 1
        print(images[name])
    elif arguments[0] == "rm":
        images.pop(arguments[1], None)
        (STATE / "images.json").write_text(json.dumps(images), encoding="utf-8")
    return 0


def _compose(arguments: list[str]) -> int:
    if "alembic" in arguments:
        _, _, data = DATABASE.read_text(encoding="utf-8").partition("\n")
        DATABASE.write_text(f"{_load('schemas.json')[TAG]}\n{data}", encoding="utf-8")
    elif "run" in arguments:
        return _guard(arguments[arguments.index("-c") + 2 :])
    elif "up" in arguments:
        (STATE / "app").write_text(f"{APP_REPO}{TAG}", encoding="utf-8")
    elif "rm" in arguments:
        (STATE / "app").unlink(missing_ok=True)
    elif "exec" in arguments:
        tag = _app_tag()
        is_healthy = tag and tag != os.environ.get("FAKE_UNHEALTHY") and _schema() in ("", _load("schemas.json")[tag])
        return 0 if is_healthy else 1
    return 0


def _services() -> list[str]:
    path = STATE / "services"
    others = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    return (["app"] if _app_tag() else []) + others


def _run(arguments: list[str]) -> int:
    images = _load("images.json")
    if arguments[0] == "compose":
        return _compose(arguments)
    if arguments[0] == "image":
        return _image(arguments[1:])
    if arguments[0] == "pull":
        images[arguments[-1]] = "sha256:" + arguments[-1].rpartition(":")[2]
    elif arguments[0] == "tag":
        images[arguments[2]] = images.get(arguments[1], arguments[1])
    elif arguments[0] == "ps" and arguments[-1] == SERVICE_FORMAT:
        print("\n".join(_services()))
    elif arguments[0] == "ps" and "label=com.docker.compose.oneoff=False" in arguments and _app_tag():
        print("app-container")
    elif arguments[0] == "inspect":
        print(f"{APP_REPO}{_app_tag()}")
    (STATE / "images.json").write_text(json.dumps(images), encoding="utf-8")
    return 0


def main() -> int:
    """记日志，按设定失败或断电，否则执行。"""
    arguments = sys.argv[1:]
    line = f"[{TAG[:1]}] " + " ".join("<script>" if "\n" in argument else argument for argument in arguments)
    with (STATE / "log").open("a", encoding="utf-8") as log:
        log.write(line + "\n")
    is_killed = _matches("FAKE_KILL", line)
    if is_killed and os.environ.get("FAKE_KILL_AFTER") != "true":
        os.killpg(0, signal.SIGKILL)
    status = 1 if _matches("FAKE_FAIL", line) else _run(arguments)
    if is_killed:
        os.killpg(0, signal.SIGKILL)
    return status


if __name__ == "__main__":
    sys.exit(main())
