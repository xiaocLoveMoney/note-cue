"""发布流水线 ``.github/workflows/release.yml``：核对安全要求，并用替身命令运行 ``check`` 任务里的脚本。"""

import os
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from note_cue_node.consts import DEFAULT_IMAGE_PREFIX
from note_cue_release.consts import ARCHITECTURES, IMAGE_NAMES

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_PATH = ROOT / ".github/workflows/release.yml"
CI_PATH = ROOT / ".github/workflows/ci.yml"
TEXT = WORKFLOW_PATH.read_text(encoding="utf-8")
# YAML 1.1 把键 on 读成布尔值 True；BaseLoader 全部按字符串读，避免这个问题
WORKFLOW: dict[str, Any] = yaml.load(TEXT, Loader=yaml.BaseLoader)  # noqa: S506 -- BaseLoader 只产生字符串
JOBS: dict[str, dict[str, Any]] = WORKFLOW["jobs"]

PINNED_ACTION_PATTERN = re.compile(r"[a-z-]+/[a-z-]+@[0-9a-f]{40}")
PINNED_LINE_PATTERN = re.compile(r"uses: \S+@[0-9a-f]{40} # v\d+\.\d+\.\d+$")
SIGNING_SECRET = "RELEASE_SIGNING_KEY"
# 推送到上游仓库；写进安装脚本的是镜像站。取值见 docs/design/node-adopt/CONTRACT.md「地址」
UPSTREAM_IMAGE_PREFIX = "ghcr.io/xiaoclovemoney"
MIRROR_IMAGE_PREFIX = "notice.xiaoclab.top/xiaoclovemoney"
MIRROR_RELEASE_BASE_URL = "https://notice.xiaoclab.top/releases"
IMAGE_PREFIX_VARIABLE = re.compile(r"\bIMAGE_PREFIX\b")
NODE_VARIABLE = re.compile(r"\bNODE_[A-Z_]+")
SCRIPT_TIMEOUT_SECONDS = 30
SHA = "c" * 40


def _steps(job: str) -> list[dict[str, Any]]:
    return JOBS[job]["steps"]


def _all_steps() -> list[dict[str, Any]]:
    return [step for job in JOBS for step in _steps(job)]


def _step(job: str, name: str) -> dict[str, Any]:
    return next(step for step in _steps(job) if step.get("name") == name)


# ---------- 安全要求 ----------


def test_only_manual_trigger() -> None:
    assert list(WORKFLOW["on"]) == ["workflow_dispatch"]


def test_only_one_release_at_a_time() -> None:
    assert WORKFLOW["concurrency"] == {"group": "release", "cancel-in-progress": "false"}


def test_jobs_run_in_order() -> None:
    needs = {name: job.get("needs", []) for name, job in JOBS.items()}
    assert needs == {
        "check": [],
        "build": "check",
        "mirror": "check",
        "package": ["check", "build", "mirror"],
        "sign": ["check", "package"],
        "publish": ["check", "sign"],
    }
    # 带 if 的任务在前面失败时也可能运行
    assert not [name for name, job in JOBS.items() if "if" in job or "continue-on-error" in job]


def test_each_job_has_minimal_permissions() -> None:
    assert WORKFLOW["permissions"] == {}
    assert {name: job["permissions"] for name, job in JOBS.items()} == {
        "check": {"contents": "read", "actions": "read"},
        "build": {"contents": "read", "packages": "write"},
        "mirror": {"contents": "read", "packages": "write"},
        "package": {"contents": "read"},
        "sign": {"contents": "read"},
        "publish": {"contents": "write"},
    }


def test_only_sign_job_reads_the_signing_key() -> None:
    assert re.findall(r"secrets\S*", TEXT) == [f"secrets.{SIGNING_SECRET}"]
    users = [name for name, job in JOBS.items() if "secrets" in str(job)]
    assert users == ["sign"]
    assert [name for name, job in JOBS.items() if "environment" in job] == ["sign"]
    assert JOBS["sign"]["environment"] == "release"
    # 只给用得到的那一步
    assert [step["name"] for step in _steps("sign") if SIGNING_SECRET in str(step)] == [
        "Sign manifest and verify signature"
    ]


def test_actions_are_pinned_to_commits() -> None:
    actions = [step["uses"] for step in _all_steps() if "uses" in step]
    assert actions
    assert [action for action in actions if not PINNED_ACTION_PATTERN.fullmatch(action)] == []
    lines = [line for line in TEXT.splitlines() if re.search(r"^\s*(- )?uses:", line)]
    assert len(lines) == len(actions)
    assert [line for line in lines if not PINNED_LINE_PATTERN.search(line)] == []


def test_ci_actions_are_pinned_too() -> None:
    """发布以 ``ci`` 通过为前提。"""
    lines = [line for line in CI_PATH.read_text(encoding="utf-8").splitlines() if re.search(r"^\s*(- )?uses:", line)]
    assert lines
    assert [line for line in lines if not PINNED_LINE_PATTERN.search(line)] == []


def test_scripts_contain_no_expressions() -> None:
    scripts = [step["run"] for step in _all_steps() if "run" in step]
    assert scripts
    assert [script for script in scripts if "${{" in script] == []


def test_checkouts_do_not_keep_credentials() -> None:
    checkouts = [step for step in _all_steps() if step.get("uses", "").startswith("actions/checkout@")]
    assert len(checkouts) == len(JOBS)
    assert all(step["with"] == {"persist-credentials": "false"} for step in checkouts)


def test_every_image_and_architecture_is_covered() -> None:
    build = JOBS["build"]["strategy"]["matrix"]
    mirror = JOBS["mirror"]["strategy"]["matrix"]
    assert sorted([*build["image"], *mirror["image"]]) == sorted(IMAGE_NAMES)
    assert tuple(build["arch"]) == ARCHITECTURES
    contexts = {entry["image"]: entry["context"] for entry in build["include"] if "image" in entry}
    assert set(contexts) == set(build["image"])
    assert all((ROOT / context / "Dockerfile").is_file() for context in contexts.values())
    runners = {entry["arch"]: entry["runner"] for entry in build["include"] if "arch" in entry}
    assert runners == {"amd64": "ubuntu-24.04", "arm64": "ubuntu-24.04-arm"}


def test_images_are_pushed_by_digest_without_provenance() -> None:
    options = _step("build", "Build and push by digest")["with"]
    assert options["provenance"] == "false"
    assert {"push-by-digest=true", "push=true"} <= set(options["outputs"].split(","))


def test_image_prefix_matches_the_node_default() -> None:
    assert WORKFLOW["env"]["IMAGE_PREFIX"] == DEFAULT_IMAGE_PREFIX


def test_images_go_upstream_and_nodes_use_the_mirror() -> None:
    assert WORKFLOW["env"] == {
        "IMAGE_PREFIX": UPSTREAM_IMAGE_PREFIX,
        "NODE_IMAGE_PREFIX": MIRROR_IMAGE_PREFIX,
        "NODE_RELEASE_BASE_URL": MIRROR_RELEASE_BASE_URL,
    }
    # 任务或步骤里再定义同名变量会盖过顶层的值
    scopes = [*JOBS.values(), *_all_steps()]
    assert [scope for scope in scopes if set(WORKFLOW["env"]) & set(scope.get("env", {}))] == []


def test_install_script_defaults_to_the_mirror() -> None:
    script = _step("package", "Build release files")["run"]
    assert '--image-prefix "$NODE_IMAGE_PREFIX"' in script
    assert '--release-base-url "$NODE_RELEASE_BASE_URL"' in script
    assert IMAGE_PREFIX_VARIABLE.findall(script) == []


def test_only_packaging_uses_the_mirror_addresses() -> None:
    """推送、复制与匿名拉取检查都对着上游：镜像站要等发布之后才有这一版。"""
    users = [step.get("name") for step in _all_steps() if NODE_VARIABLE.search(str(step))]
    assert users == ["Build release files"]
    assert '--prefix "$IMAGE_PREFIX"' in _step("package", "Check images can be pulled anonymously")["run"]
    assert 'target="$IMAGE_PREFIX/$IMAGE"' in _step("mirror", "Copy image and record digests")["run"]
    outputs = _step("build", "Build and push by digest")["with"]["outputs"]
    assert "name=${{ env.IMAGE_PREFIX }}/${{ matrix.image }}" in outputs.split(",")


# ---------- check 任务的脚本 ----------

FAKE_GH = """#!/usr/bin/env bash
echo "gh $*" >>"$CALLS"
case "$*" in
  *actions/workflows/ci.yml/runs*) printf '%s\\n' "$FAKE_CI_COUNT" ;;
  *releases?per_page*) printf '%b' "$FAKE_RELEASES" ;;
esac
exit "${FAKE_GH_STATUS:-0}"
"""
FAKE_GIT = """#!/usr/bin/env bash
echo "git $*" >>"$CALLS"
exit "$FAKE_TAG_STATUS"
"""


class CheckJob:
    """在临时目录里运行 ``check`` 任务的某一步。"""

    def __init__(self, directory: Path) -> None:
        self.output = directory / "output"
        self.calls = directory / "calls"
        commands = directory / "bin"
        commands.mkdir()
        for name, content in (("gh", FAKE_GH), ("git", FAKE_GIT)):
            path = commands / name
            path.write_text(content, encoding="utf-8")
            path.chmod(0o755)
        self.output.touch()
        self.calls.touch()
        self.variables = {
            "PATH": f"{commands}{os.pathsep}{os.environ['PATH']}",
            "CALLS": str(self.calls),
            "GITHUB_OUTPUT": str(self.output),
            "GITHUB_REF": "refs/heads/main",
            "GITHUB_REPOSITORY": "example/note-cue",
            "GITHUB_SHA": SHA,
            "RUNNER_TEMP": str(directory),
            "FAKE_CI_COUNT": "1",
            "FAKE_RELEASES": "",
            "FAKE_TAG_STATUS": "2",
            "VERSION": "v1.4.0",
            "IS_FIRST_RELEASE": "false",
        }

    def run(self, step: str, **variables: str) -> subprocess.CompletedProcess[str]:
        """按 GitHub 对 ``shell: bash`` 的约定运行。"""
        return subprocess.run(  # noqa: S603
            ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", _step("check", step)["run"]],  # noqa: S607
            cwd=ROOT,
            env=self.variables | variables,
            capture_output=True,
            text=True,
            timeout=SCRIPT_TIMEOUT_SECONDS,
            check=False,
        )


CHECK_STEP = "Check version, branch and CI result"
PREVIOUS_STEP = "Fetch previous manifest"
PLAN_STEP = "Plan sequence numbers"


@pytest.fixture
def check_job(tmp_path: Path) -> CheckJob:
    return CheckJob(tmp_path)


def test_scripts_use_the_shell_the_tests_assume() -> None:
    assert WORKFLOW["defaults"] == {"run": {"shell": "bash"}}


def test_check_accepts_a_tested_commit_on_main(check_job: CheckJob) -> None:
    completed = check_job.run(CHECK_STEP)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    calls = check_job.calls.read_text(encoding="utf-8")
    assert f"head_sha={SHA}" in calls
    assert "refs/tags/v1.4.0" in calls


@pytest.mark.parametrize(
    "variables",
    [
        {"VERSION": "1.4.0"},
        {"VERSION": "v1.4.0; id"},
        {"GITHUB_REF": "refs/heads/feature"},
        {"FAKE_CI_COUNT": "0"},
        {"FAKE_CI_COUNT": ""},
        {"FAKE_GH_STATUS": "1"},
        {"FAKE_TAG_STATUS": "0"},
        {"FAKE_TAG_STATUS": "128"},
    ],
)
def test_check_refuses(check_job: CheckJob, variables: dict[str, str]) -> None:
    assert check_job.run(CHECK_STEP, **variables).returncode != 0


def test_previous_release_is_the_most_recently_published(check_job: CheckJob) -> None:
    """按发布时间取，不按版本号；撤回的版本也算。"""
    releases = "2027-01-02T00:00:00Z v1.9.0\\n2027-02-01T00:00:00Z v1.10.0\\n2027-01-01T00:00:00Z v2.0.0\\n"
    completed = check_job.run(PREVIOUS_STEP, FAKE_RELEASES=releases)
    assert completed.returncode == 0, completed.stderr
    assert "gh release download v1.10.0 " in check_job.calls.read_text(encoding="utf-8")
    assert check_job.output.read_text(encoding="utf-8").startswith("directory=")


def test_missing_previous_release_is_an_error(check_job: CheckJob) -> None:
    assert check_job.run(PREVIOUS_STEP).returncode != 0
    assert check_job.run(PREVIOUS_STEP, FAKE_GH_STATUS="1").returncode != 0


def test_first_release_must_be_the_first(check_job: CheckJob) -> None:
    assert check_job.run(PREVIOUS_STEP, IS_FIRST_RELEASE="true").returncode == 0
    assert check_job.output.read_text(encoding="utf-8") == ""
    releases = "2027-01-02T00:00:00Z v1.0.0\\n"
    assert check_job.run(PREVIOUS_STEP, IS_FIRST_RELEASE="true", FAKE_RELEASES=releases).returncode != 0
    # 没查成不能当作没有
    assert check_job.run(PREVIOUS_STEP, IS_FIRST_RELEASE="true", FAKE_GH_STATUS="1").returncode != 0


def test_plan_step_writes_outputs(check_job: CheckJob) -> None:
    completed = check_job.run(PLAN_STEP, PREVIOUS="", MIN_SEQUENCE="", IS_SECURITY_UPDATE="true")
    assert completed.returncode == 0, completed.stderr
    lines = check_job.output.read_text(encoding="utf-8").splitlines()
    assert lines[:3] == ["sequence=1", "min_sequence=0", "security_sequence=1"]
    assert re.fullmatch(r"created_at=\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", lines[3])


def test_plan_step_fails_on_bad_input(check_job: CheckJob) -> None:
    completed = check_job.run(PLAN_STEP, PREVIOUS="", MIN_SEQUENCE="1; id", IS_SECURITY_UPDATE="false")
    assert completed.returncode != 0
