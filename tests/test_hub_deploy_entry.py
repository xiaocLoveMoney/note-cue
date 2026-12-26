"""管理后台的部署入口 ``deploy/hub/deploy-entry.sh``。

本地临时 git 仓库当官方仓库，入口里写死的路径换成临时目录；仓库里的 ``deploy.sh`` 换成记录参数的替身。不访问网络。
"""

import os
import re
import shutil
import stat
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
ENTRY = ROOT / "deploy/hub/deploy-entry.sh"
BRANCH = "feat/gmail-ui"
TIMEOUT_SECONDS = 60
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_REFUSED = 3
EXIT_BUSY = 75
SUCCESS_LINE = "FAKE 已上线"
FAILURE_LINE = "FAKE 已恢复旧版本"

FAKE_DEPLOY = f"""#!/usr/bin/env bash
echo "BUILD OUTPUT"
echo "APPLICATION LOG" >&2
env >"$HUB_STATE_DIR/environment"
echo "$*" >>"$HUB_STATE_DIR/arguments"
if [[ -e "$HUB_STATE_DIR/fail-status" ]]; then
  echo "{FAILURE_LINE}" >&3
  exit "$(<"$HUB_STATE_DIR/fail-status")"
fi
echo "$1" >"$HUB_STATE_DIR/deployed-commit"
echo "{SUCCESS_LINE}" >&3
"""
# macOS 没有 flock 与 timeout；锁住的是继承来的描述符，与真命令的行为相同
FAKE_FLOCK = f"""#!{sys.executable}
import fcntl, sys
try:
    fcntl.flock(int(sys.argv[2]), fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    sys.exit(1)
"""
FAKE_TIMEOUT = '#!/bin/bash\nshift\nexec "$@"\n'


@dataclass
class EntryServer:
    base: Path
    entry: Path

    @property
    def upstream(self) -> Path:
        return self.base / "upstream"

    @property
    def state(self) -> Path:
        return self.base / "state"

    @property
    def releases(self) -> Path:
        return self.base / "note-cue-hub/releases"

    @property
    def deployed(self) -> list[str]:
        path = self.state / "arguments"
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

    @property
    def logs(self) -> str:
        return "".join(path.read_text(encoding="utf-8") for path in sorted((self.base / "log").iterdir()))

    def git(self, *arguments: str) -> str:
        environment = {
            "PATH": os.environ["PATH"],
            "HOME": str(self.base),
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            **{f"GIT_{role}_NAME": "test" for role in ("AUTHOR", "COMMITTER")},
            **{f"GIT_{role}_EMAIL": "test@example.com" for role in ("AUTHOR", "COMMITTER")},
        }
        completed = subprocess.run(  # noqa: S603 -- 测试自己的仓库
            ["git", "-C", str(self.upstream), *arguments],  # noqa: S607
            env=environment,
            capture_output=True,
            text=True,
            timeout=TIMEOUT_SECONDS,
            check=True,
        )
        return completed.stdout.strip()

    def commit(self, message: str) -> str:
        self.git("commit", "--quiet", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD")

    def set_config(self, name: str, value: str) -> None:
        path = self.base / "deploy.conf"
        text = re.sub(rf"(?m)^{name}=.*$", f"{name}={value}", path.read_text(encoding="utf-8"))
        path.write_text(text, encoding="utf-8")

    def fake(self, name: str, content: str) -> None:
        path = self.base / "bin" / name
        path.write_text(content, encoding="utf-8")
        path.chmod(0o755)

    def run(self, *arguments: str, **extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # noqa: S603 -- 固定跑仓库里的脚本
            ["/bin/bash", str(self.entry), *arguments],
            env={"PATH": "/nonexistent", "HOME": "/nonexistent", **extra},
            capture_output=True,
            text=True,
            timeout=TIMEOUT_SECONDS,
            check=False,
        )


@pytest.fixture
def server(tmp_path: Path) -> EntryServer:
    """官方仓库里有允许的分支，服务器上还没有部署过。"""
    for name in ("upstream", "state", "log", "bin", "note-cue-hub/releases"):
        (tmp_path / name).mkdir(parents=True)
    git = shutil.which("git")
    assert git is not None
    replacements = {
        "SYSTEM_PATH": f"{tmp_path}/bin:{Path(git).parent}:/usr/bin:/bin",
        "DEPLOY_CONFIG": f"{tmp_path}/deploy.conf",
        "DEPLOY_DIR": f"{tmp_path}/note-cue-hub",
        "STATE_DIR": f"{tmp_path}/state",
        "LOG_DIR": f"{tmp_path}/log",
        "LOCK_FILE": f"{tmp_path}/deploy.lock",
        "ROOT_HOME": str(tmp_path),
    }
    text = ENTRY.read_text(encoding="utf-8")
    for name, value in replacements.items():
        text, count = re.subn(rf'(?m)^readonly {name}="/[^"$]*"$', f'readonly {name}="{value}"', text)
        assert count == 1, name
    entry = tmp_path / "entry.sh"
    entry.write_text(text, encoding="utf-8")
    result = EntryServer(tmp_path, entry)
    result.fake("flock", FAKE_FLOCK)
    result.fake("timeout", FAKE_TIMEOUT)
    shutil.copy(ROOT / "deploy/hub/deploy.conf.example", tmp_path / "deploy.conf")
    result.set_config("REPOSITORY_URL", f"file://{result.upstream}")
    result.git("init", "--quiet", "--initial-branch", BRANCH)
    script = result.upstream / "deploy/hub/deploy.sh"
    script.parent.mkdir(parents=True)
    script.write_text(FAKE_DEPLOY, encoding="utf-8")
    script.chmod(0o755)
    result.git("add", ".")
    result.commit("first")
    return result


# ---------- 可以部署 ----------


def test_branch_tip_is_deployed(server: EntryServer) -> None:
    commit = server.git("rev-parse", "HEAD")
    completed = server.run(commit)
    assert completed.returncode == 0, completed.stdout + completed.stderr + server.logs
    assert server.deployed == [commit]
    assert completed.stdout.splitlines()[-1] == SUCCESS_LINE
    source = server.releases / commit / "deploy/hub/deploy.sh"
    assert source.read_text(encoding="utf-8") == FAKE_DEPLOY
    assert [path.name for path in server.releases.iterdir()] == [commit]


def test_exported_source_is_not_writable_by_others(server: EntryServer) -> None:
    commit = server.git("rev-parse", "HEAD")
    assert server.run(commit).returncode == 0
    paths = [server.releases / commit, *(server.releases / commit).rglob("*")]
    assert [path for path in paths if path.stat().st_mode & (stat.S_IWGRP | stat.S_IWOTH)] == []
    assert stat.S_IMODE((server.base / "note-cue-hub/repository.git").stat().st_mode) == 0o700


def test_newer_commit_behind_the_tip_is_accepted(server: EntryServer) -> None:
    assert server.run(server.git("rev-parse", "HEAD")).returncode == 0
    second = server.commit("second")
    server.commit("third")
    assert server.run(second).returncode == 0
    assert server.deployed[-1] == second


def test_same_commit_can_be_deployed_again(server: EntryServer) -> None:
    commit = server.git("rev-parse", "HEAD")
    assert server.run(commit).returncode == 0
    marker = server.releases / commit / "marker"
    marker.touch()
    assert server.run(commit).returncode == 0
    assert marker.exists(), "已有的完整目录应当复用"


def test_any_allowed_branch_is_accepted(server: EntryServer) -> None:
    server.git("checkout", "--quiet", "-b", "main")
    commit = server.commit("on main")
    assert server.run(commit).returncode == 0


def test_leftover_of_an_interrupted_export_is_replaced(server: EntryServer) -> None:
    commit = server.git("rev-parse", "HEAD")
    leftover = server.releases / f".{commit}.tmp"
    leftover.mkdir()
    (leftover / "stale").touch()
    assert server.run(commit).returncode == 0
    assert not (server.releases / commit / "stale").exists()


# ---------- 参数与输出 ----------


@pytest.mark.parametrize(
    "arguments",
    [(), ("",), ("a" * 39,), ("a" * 41,), ("A" * 40,), ("g" * 40,), (BRANCH,), ("a" * 40, "main"), ("a" * 40 + "\n",)],
)
def test_bad_arguments(server: EntryServer, arguments: tuple[str, ...]) -> None:
    assert server.run(*arguments).returncode == EXIT_USAGE
    assert list((server.base / "log").iterdir()) == []


def test_public_output_has_no_command_output(server: EntryServer) -> None:
    commit = server.git("rev-parse", "HEAD")
    completed = server.run(commit)
    for text in ("BUILD OUTPUT", "APPLICATION LOG"):
        assert text not in completed.stdout + completed.stderr
        assert text in server.logs
    (log,) = (server.base / "log").iterdir()
    assert stat.S_IMODE(log.stat().st_mode) == 0o600


def test_caller_environment_is_not_passed_on(server: EntryServer) -> None:
    commit = server.git("rev-parse", "HEAD")
    extra = {"GIT_DIR": "/nonexistent", "CALLER_VALUE": "leaked", "HUB_DEPLOY_DIR": "/nonexistent"}
    assert server.run(commit, **extra).returncode == 0
    environment = (server.state / "environment").read_text(encoding="utf-8")
    assert "CALLER_VALUE" not in environment
    assert "GIT_DIR" not in environment
    assert f"HUB_DEPLOY_DIR={server.base}/note-cue-hub\n" in environment


@pytest.mark.parametrize("status", ["1", "2", "137"])
def test_failed_deployment(server: EntryServer, status: str) -> None:
    (server.state / "fail-status").write_text(status, encoding="utf-8")
    completed = server.run(server.git("rev-parse", "HEAD"))
    assert completed.returncode == EXIT_FAILED
    is_expected = status == "1"
    assert (completed.stdout.splitlines()[-1] == FAILURE_LINE) is is_expected


# ---------- 拒绝 ----------


def test_unknown_commit_is_refused(server: EntryServer) -> None:
    assert server.run("a" * 40).returncode == EXIT_REFUSED
    assert server.deployed == []


def test_commit_on_another_branch_is_refused(server: EntryServer) -> None:
    tip = server.git("rev-parse", "HEAD")
    server.git("checkout", "--quiet", "-b", "other")
    commit = server.commit("elsewhere")
    assert server.run(commit).returncode == EXIT_REFUSED
    # 对象已经在本地仓库里时也一样
    repository = server.base / "note-cue-hub/repository.git"
    server.git("push", "--quiet", str(repository), "other")
    assert server.run(commit).returncode == EXIT_REFUSED
    assert server.run(tip).returncode == 0


def test_tree_hash_is_refused(server: EntryServer) -> None:
    assert server.run(server.git("rev-parse", "HEAD^{tree}")).returncode == EXIT_REFUSED


def test_older_commit_is_refused(server: EntryServer) -> None:
    first = server.git("rev-parse", "HEAD")
    second = server.commit("second")
    assert server.run(second).returncode == 0
    completed = server.run(first)
    assert completed.returncode == EXIT_REFUSED
    assert server.deployed == [second]


@pytest.mark.parametrize("is_repository_lost", [False, True])
def test_rewritten_branch_is_refused(server: EntryServer, is_repository_lost: bool) -> None:
    server.commit("second")
    deployed = server.commit("third")
    assert server.run(deployed).returncode == 0
    server.git("reset", "--quiet", "--hard", "HEAD~1")
    rewritten = server.commit("rewritten")
    if is_repository_lost:
        shutil.rmtree(server.base / "note-cue-hub/repository.git")
        server.git("reflog", "expire", "--expire=now", "--all")
        server.git("gc", "--quiet", "--prune=now")
    assert server.run(rewritten).returncode == EXIT_REFUSED
    assert server.run(deployed).returncode == EXIT_REFUSED
    assert server.deployed == [deployed]


def test_deleted_branch_is_no_longer_allowed(server: EntryServer) -> None:
    commit = server.git("rev-parse", "HEAD")
    server.git("checkout", "--quiet", "-b", "main")
    on_main = server.commit("on main")
    assert server.run(on_main).returncode == 0
    server.git("checkout", "--quiet", BRANCH)
    server.git("branch", "--quiet", "-D", "main")
    (server.state / "deployed-commit").write_text(f"{commit}\n", encoding="utf-8")
    assert server.run(on_main).returncode == EXIT_REFUSED


# ---------- 出错与并发 ----------


def test_unreachable_repository_is_a_failure(server: EntryServer) -> None:
    server.set_config("REPOSITORY_URL", f"file://{server.base}/missing")
    completed = server.run("a" * 40)
    assert completed.returncode == EXIT_FAILED
    assert str(server.base) not in completed.stdout + completed.stderr


def test_no_allowed_branch_is_a_failure(server: EntryServer) -> None:
    server.set_config("ALLOWED_BRANCHES", "missing")
    assert server.run(server.git("rev-parse", "HEAD")).returncode == EXIT_FAILED


@pytest.mark.parametrize("command", ["merge-base", "cat-file", "archive"])
def test_git_errors_are_not_refusals(server: EntryServer, command: str) -> None:
    git = shutil.which("git")
    server.fake("git", f'#!/bin/bash\nif [[ " $* " == *" {command} "* ]]; then exit 128; fi\nexec {git} "$@"\n')
    assert server.run(server.git("rev-parse", "HEAD")).returncode == EXIT_FAILED
    assert server.deployed == []


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("REPOSITORY_URL", ""),
        ("REPOSITORY_URL", "--upload-pack=id"),
        ("ALLOWED_BRANCHES", "../x"),
        ("ALLOWED_BRANCHES", ""),
    ],
)
def test_bad_config_is_a_failure(server: EntryServer, name: str, value: str) -> None:
    server.set_config(name, value)
    assert server.run("a" * 40).returncode == EXIT_FAILED


def test_damaged_state_is_a_failure(server: EntryServer) -> None:
    (server.state / "deployed-commit").write_text("unknown\n", encoding="utf-8")
    assert server.run(server.git("rev-parse", "HEAD")).returncode == EXIT_FAILED


def test_only_one_deployment_at_a_time(server: EntryServer) -> None:
    commit = server.git("rev-parse", "HEAD")
    lock = server.base / "deploy.lock"
    holder = subprocess.Popen(  # noqa: S603 -- 占住锁的替身进程
        [
            sys.executable,
            "-c",
            "import fcntl, sys\n"
            "lock = open(sys.argv[1], 'a')\n"
            "fcntl.flock(lock, fcntl.LOCK_EX)\n"
            "print('locked', flush=True)\n"
            "sys.stdin.read()\n",
            str(lock),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline() == "locked\n"
        assert server.run(commit).returncode == EXIT_BUSY
        assert server.deployed == []
    finally:
        holder.communicate(timeout=TIMEOUT_SECONDS)
    assert server.run(commit).returncode == 0
    assert stat.S_IMODE(lock.stat().st_mode) == 0o600


def test_lock_must_not_be_a_symlink(server: EntryServer) -> None:
    target = server.base / "target"
    target.write_text("keep", encoding="utf-8")
    (server.base / "deploy.lock").symlink_to(target)
    assert server.run(server.git("rev-parse", "HEAD")).returncode == EXIT_FAILED
    assert target.read_text(encoding="utf-8") == "keep"
