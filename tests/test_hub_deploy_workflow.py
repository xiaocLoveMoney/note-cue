"""管理后台的部署工作流 ``.github/workflows/hub-deploy.yml`` 与自托管 runner 的任务守卫 ``runner-job-guard.sh``。"""

import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_PATH = ROOT / ".github/workflows/hub-deploy.yml"
CI_PATH = ROOT / ".github/workflows/ci.yml"
ACTIONLINT_PATH = ROOT / ".github/actionlint.yaml"
HUB_DEPLOY = ROOT / "deploy" / "hub"
GUARD = HUB_DEPLOY / "runner-job-guard.sh"
CONFIG_EXAMPLE = HUB_DEPLOY / "deploy.conf.example"
TEXT = WORKFLOW_PATH.read_text(encoding="utf-8")
# YAML 1.1 把键 on 读成布尔值 True；BaseLoader 全部按字符串读
WORKFLOW: dict[str, Any] = yaml.load(TEXT, Loader=yaml.BaseLoader)  # noqa: S506 -- BaseLoader 只产生字符串
JOBS: dict[str, dict[str, Any]] = WORKFLOW["jobs"]
PINNED_LINE_PATTERN = re.compile(r"uses: (\S+@[0-9a-f]{40}) # v\d+\.\d+\.\d+$", re.MULTILINE)
USES_PATTERN = re.compile(r"^\s*(?:- )?uses:.*$", re.MULTILINE)
BRANCH = "main"
PREVIOUS_BRANCH = "feat/gmail-ui"
SCRIPT_TIMEOUT_SECONDS = 30


def _config() -> dict[str, str]:
    lines = CONFIG_EXAMPLE.read_text(encoding="utf-8").splitlines()
    return dict(line.split("=", 1) for line in lines if line and not line.startswith("#"))


def _script_constant(script: str, name: str) -> str:
    match = re.search(rf'^readonly {name}="([^"]*)"$', (HUB_DEPLOY / script).read_text(encoding="utf-8"), re.MULTILINE)
    assert match is not None, f"{script} 里没有 {name}"
    return match.group(1)


# ---------- 工作流 ----------


def test_only_push_and_manual_triggers() -> None:
    """公开仓库的自托管 runner 不能由外部 PR 触发。"""
    assert set(WORKFLOW["on"]) == {"push", "workflow_dispatch"}
    assert WORKFLOW["on"]["push"] == {"branches": [BRANCH]}
    for event in ("pull_request", "workflow_run", "issue_comment"):
        assert event not in TEXT


def test_permissions_and_concurrency() -> None:
    assert WORKFLOW["permissions"] == {}
    assert WORKFLOW["concurrency"] == {"group": "hub-deploy", "cancel-in-progress": "false"}
    assert {name: job["permissions"] for name, job in JOBS.items()} == {"check": {"contents": "read"}, "deploy": {}}


def test_nothing_reads_repository_secrets() -> None:
    assert "secrets" not in TEXT
    assert "${{" not in TEXT


def test_deploy_job_is_a_single_command() -> None:
    job = JOBS["deploy"]
    assert set(job) == {"needs", "runs-on", "timeout-minutes", "permissions", "steps"}
    assert (job["needs"], job["timeout-minutes"]) == ("check", "45")
    (step,) = job["steps"]
    assert set(step) == {"name", "run"}
    assert step["run"] == 'sudo -n /usr/local/sbin/note-cue-hub-deploy "$GITHUB_SHA"'


def test_only_the_deploy_job_uses_the_self_hosted_runner() -> None:
    label = _script_constant("setup-server.sh", "RUNNER_LABEL")
    assert JOBS["deploy"]["runs-on"] == ["self-hosted", label]
    assert JOBS["check"]["runs-on"] == "ubuntu-latest"
    linted = yaml.safe_load(ACTIONLINT_PATH.read_text(encoding="utf-8"))
    assert linted["self-hosted-runner"]["labels"] == [label]


def test_entry_path_matches_the_setup_script() -> None:
    assert _script_constant("setup-server.sh", "ENTRY_PATH") in JOBS["deploy"]["steps"][0]["run"]


def test_checkout_does_not_keep_credentials() -> None:
    (checkout,) = [step for step in JOBS["check"]["steps"] if step.get("uses", "").startswith("actions/checkout@")]
    assert checkout["with"] == {"persist-credentials": "false"}


def test_actions_are_pinned_and_already_used_by_ci() -> None:
    pinned = PINNED_LINE_PATTERN.findall(TEXT)
    assert pinned
    assert len(pinned) == len(USES_PATTERN.findall(TEXT))
    assert set(pinned) <= set(PINNED_LINE_PATTERN.findall(CI_PATH.read_text(encoding="utf-8")))


def test_check_runs_lint_and_the_deployment_tests() -> None:
    steps = {step["name"]: step["run"] for step in JOBS["check"]["steps"] if "run" in step}
    ci = yaml.safe_load(CI_PATH.read_text(encoding="utf-8"))["jobs"]["test"]["steps"]
    assert steps["Lint"] == next(step["run"] for step in ci if step.get("name") == "Lint")
    assert steps["Install locked dependencies"] == next(
        step["run"] for step in ci if step.get("name") == "Install locked dependencies"
    )
    assert steps["Test"].split() == [
        *("pytest", "-q", "tests/hub", "tests/release", "tests/mirror"),
        *("tests/test_hub_*.py", "tests/test_mirror_deploy.py"),
    ]


def test_trigger_branch_is_allowed_on_the_server() -> None:
    assert BRANCH in _config()["ALLOWED_BRANCHES"].split()
    assert PREVIOUS_BRANCH in _config()["ALLOWED_BRANCHES"].split()


# ---------- 任务守卫 ----------


@pytest.fixture
def guard(tmp_path: Path) -> Path:
    """换掉配置文件路径的守卫脚本；其余内容不变。"""
    config = tmp_path / "deploy.conf"
    config.write_text(CONFIG_EXAMPLE.read_text(encoding="utf-8"), encoding="utf-8")
    text = GUARD.read_text(encoding="utf-8")
    old = f'readonly DEPLOY_CONFIG="{_script_constant("runner-job-guard.sh", "DEPLOY_CONFIG")}"'
    assert text.count(old) == 1
    script = tmp_path / "guard.sh"
    script.write_text(text.replace(old, f'readonly DEPLOY_CONFIG="{config}"'), encoding="utf-8")
    return script


def _job(branch: str = BRANCH, event: str = "push") -> dict[str, str]:
    repository = _config()["REPOSITORY_NAME"]
    ref = f"refs/heads/{branch}"
    return {
        "GITHUB_REPOSITORY": repository,
        "GITHUB_EVENT_NAME": event,
        "GITHUB_REF": ref,
        "GITHUB_WORKFLOW_REF": f"{repository}/.github/workflows/hub-deploy.yml@{ref}",
    }


def _run_guard(script: Path, variables: dict[str, str]) -> subprocess.CompletedProcess[str]:
    # 不给 PATH：守卫只能用 bash 内建命令
    return subprocess.run(  # noqa: S603 -- 固定跑仓库里的脚本
        ["/bin/bash", "-e", str(script)],
        env=variables,
        capture_output=True,
        text=True,
        timeout=SCRIPT_TIMEOUT_SECONDS,
        check=False,
    )


@pytest.mark.parametrize(
    ("branch", "event"), [(BRANCH, "push"), (BRANCH, "workflow_dispatch"), (PREVIOUS_BRANCH, "push")]
)
def test_guard_accepts_the_deployment(guard: Path, branch: str, event: str) -> None:
    completed = _run_guard(guard, _job(branch, event))
    assert completed.returncode == 0, completed.stderr


@pytest.mark.parametrize(
    "changes",
    [
        {"GITHUB_REPOSITORY": "someone/note-cue"},
        {"GITHUB_EVENT_NAME": "pull_request"},
        {"GITHUB_EVENT_NAME": "pull_request_target"},
        {"GITHUB_EVENT_NAME": "schedule"},
        {"GITHUB_REF": "refs/heads/other"},
        {"GITHUB_REF": "refs/tags/main"},
        {"GITHUB_REF": "refs/pull/1/merge"},
        {"GITHUB_WORKFLOW_REF": f"xiaocLoveMoney/note-cue/.github/workflows/evil.yml@refs/heads/{BRANCH}"},
        {"GITHUB_WORKFLOW_REF": "xiaocLoveMoney/note-cue/.github/workflows/hub-deploy.yml@refs/heads/other"},
        {"GITHUB_WORKFLOW_REF": f"someone/note-cue/.github/workflows/hub-deploy.yml@refs/heads/{BRANCH}"},
    ],
)
def test_guard_refuses(guard: Path, changes: dict[str, str]) -> None:
    completed = _run_guard(guard, _job() | changes)
    assert completed.returncode == 1
    assert "拒绝" in completed.stderr
    # 这些值由外部决定，不能原样写进公开日志
    assert not [value for value in changes.values() if value in completed.stderr]


@pytest.mark.parametrize("name", list(_job()))
def test_guard_refuses_missing_variables(guard: Path, name: str) -> None:
    variables = _job()
    del variables[name]
    assert _run_guard(guard, variables).returncode == 1


@pytest.mark.parametrize("name", ["REPOSITORY_NAME", "ALLOWED_BRANCHES"])
def test_guard_refuses_incomplete_config(guard: Path, name: str) -> None:
    config = guard.parent / "deploy.conf"
    config.write_text(re.sub(rf"(?m)^{name}=.*$", "", config.read_text(encoding="utf-8")), encoding="utf-8")
    assert _run_guard(guard, _job()).returncode == 1
    config.unlink()
    assert _run_guard(guard, _job()).returncode == 1


def test_wildcard_branch_is_not_expanded(guard: Path) -> None:
    config = guard.parent / "deploy.conf"
    text = config.read_text(encoding="utf-8").replace(_config()["ALLOWED_BRANCHES"], "*")
    config.write_text(text, encoding="utf-8")
    assert _run_guard(guard, _job()).returncode == 1
