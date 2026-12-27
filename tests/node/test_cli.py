"""命令行：各子命令、退出码、定时检查的步骤，以及令牌不外泄。"""

import hashlib
import io
import re
import secrets
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from note_cue_node.cli import Application
from note_cue_node.config import load_config
from note_cue_node.consts import (
    FORCED_CHECK_MINUTES,
    MILLIS_PER_DAY,
    MILLIS_PER_HOUR,
    MILLIS_PER_MINUTE,
    TIMER_UNIT,
    WATCHDOG_TIMER_UNIT,
    HubStatus,
    UpdatePolicy,
)
from note_cue_node.deployment import DEPLOY_JOURNAL
from note_cue_node.doctor import Doctor
from note_cue_node.files import operation_lock
from note_cue_node.setup import SiteChecks

from .conftest import BASE_URL, HUB_URL, IMAGE_PREFIX, TOKEN_BYTES, Machine, SigningKey, commit_of

ENROLL = ("enroll", HUB_URL, "--release-base-url", BASE_URL, "--image-prefix", IMAGE_PREFIX)
SETUP = ("setup", "--version", "v1.5.0", "--sequence", "5")
ALL_COMMANDS = ("run", "check", "update", "rollback", "restart", "setup", "setup-code", "doctor")


# ---------- 退出码 ----------


@pytest.mark.parametrize(
    "argv",
    [
        (),
        ("unknown",),
        ("run", "extra"),
        ("enroll",),
        ("update", "--sequence", "5"),
        ("setup", "--version", "v1.5.0"),
        ("setup", "--version", "1.5", "--sequence", "5"),
        ("setup", "--version", "v1.5.0", "--sequence", "0"),
        ("setup", "--version", "v1.5.0", "--sequence", "9" * 5000),
        ("setup", "--version", "v1.5.0", "--sequence", "-1"),
    ],
)
def test_usage_error(machine: Machine, argv: tuple[str, ...]) -> None:
    assert machine.command(*argv) == 64


def test_self_test_needs_neither_root_nor_files(machine: Machine, capsys: pytest.CaptureFixture[str]) -> None:
    machine.uid = 1000
    assert machine.command("--self-test") == 0
    assert capsys.readouterr().out == "ok\n"


@pytest.mark.parametrize("command", ALL_COMMANDS)
def test_root_is_required(machine: Machine, command: str) -> None:
    machine.uid = 1000
    before = machine.snapshot()
    assert machine.command(command) == 1
    assert machine.snapshot() == before


@pytest.mark.parametrize("command", ["run", "check", "update", "rollback", "restart", "setup", "setup-code"])
def test_busy(machine: Machine, command: str) -> None:
    machine.request("check")
    with operation_lock(machine.paths.lock_file, 0):
        assert machine.command(command) == 75
    # 正忙时不动请求，留给下一次
    assert (machine.paths.requests_dir / "request.json").exists()


@pytest.mark.parametrize("command", ["run", "check", "update", "rollback", "setup"])
def test_not_enrolled(fresh: Machine, command: str) -> None:
    assert fresh.command(command) == 1


# ---------- 登记 ----------


def test_enroll(fresh: Machine) -> None:
    fresh.stdin = f"{fresh.hub.install_code}\n"
    assert fresh.command(*ENROLL) == 0
    config = load_config(fresh.paths)
    assert config is not None
    assert (config.hub_url, config.node_token) == (HUB_URL, fresh.hub.node_token)
    assert (config.release_base_url, config.image_prefix) == (BASE_URL, IMAGE_PREFIX)
    report = fresh.hub.reports[0]
    assert (report["version"], report["sequence"], report["is_healthy"]) == ("", 0, False)
    assert (report["slots_total"], report["last_update"]) == (None, None)


def test_enroll_again_keeps_addresses_and_versions(machine: Machine) -> None:
    machine.hub.node_token = secrets.token_urlsafe(TOKEN_BYTES)
    machine.stdin = machine.hub.install_code
    assert machine.command("enroll", HUB_URL) == 0
    config = load_config(machine.paths)
    assert config is not None
    assert (config.node_token, config.image_prefix) == (machine.hub.node_token, IMAGE_PREFIX)
    assert machine.state.current_sequence == 5


@pytest.mark.parametrize("code", ["", "\n", "short\n", "x" * 1000, secrets.token_urlsafe(TOKEN_BYTES)])
def test_wrong_install_code_keeps_the_old_config(machine: Machine, code: str) -> None:
    before = machine.paths.config_file.read_bytes()
    machine.stdin = code
    assert machine.command("enroll", HUB_URL) == 1
    assert machine.paths.config_file.read_bytes() == before


def test_enroll_refuses_plain_http(fresh: Machine) -> None:
    fresh.stdin = fresh.hub.install_code
    assert fresh.command("enroll", "http://hub.test") == 1
    assert fresh.hub.install_code
    assert not fresh.paths.config_file.exists()


def test_enroll_refuses_unknown_architecture(fresh: Machine) -> None:
    fresh.arch, fresh.stdin = "", fresh.hub.install_code
    assert fresh.command(*ENROLL) == 1
    assert fresh.hub.install_code


# ---------- 首次安装 ----------


@pytest.fixture
def enrolled(fresh: Machine) -> Machine:
    fresh.stdin = fresh.hub.install_code
    assert fresh.command(*ENROLL) == 0
    fresh.site.publish(5, min_sequence=3)
    return fresh


def env_of(machine: Machine) -> dict[str, str]:
    lines = machine.paths.env_file.read_text(encoding="utf-8").splitlines()
    return dict(line.split("=", 1) for line in lines if "=" in line)


def shown_code(machine: Machine) -> str:
    match = re.search(r"开通码：(\S+)", machine.text)
    assert match is not None
    return match.group(1)


def test_first_installation(enrolled: Machine) -> None:
    enrolled.answers = ["https://note.example.com", "Note.Example.com"]
    assert enrolled.command(*SETUP) == 0
    assert "不要带 https://" in enrolled.text
    assert "https://note.example.com/setup" in enrolled.text
    environment = env_of(enrolled)
    assert environment["NOTE_CUE_DOMAIN"] == "note.example.com"
    assert environment["PUBLIC_BASE_URL"] == "https://note.example.com"
    assert (environment["DEPLOY_PUBLIC"], environment["DEPLOY_PG"]) == ("true", "false")
    code = shown_code(enrolled)
    assert environment["SETUP_CODE_HASH"] == hashlib.sha256(code.encode()).hexdigest()
    report = enrolled.hub.reports[-1]
    assert (report["version"], report["is_healthy"], report["slots_total"]) == ("v1.5.0", True, 3)
    assert enrolled.state.install_target is None


def test_setup_resumes_without_arguments(enrolled: Machine) -> None:
    enrolled.answers = ["note.example.com"]
    enrolled.set_fault("fail", "download")
    assert enrolled.command(*SETUP) == 1
    # 第二次不带参数，域名直接回车沿用
    enrolled.answers = [""]
    assert enrolled.command("setup") == 0
    assert enrolled.running == commit_of(5)


def test_setup_without_a_target(enrolled: Machine) -> None:
    assert enrolled.command("setup") == 1
    assert enrolled.questions == []


def test_setup_after_installation_changes_nothing(machine: Machine) -> None:
    before = machine.snapshot()
    assert machine.command("setup") == 0
    assert "已经装好" in machine.text
    assert machine.snapshot() == before


def test_setup_waits_for_the_domain(enrolled: Machine) -> None:
    answers = iter([(), (), ("198.51.100.1",), ("198.51.100.1", "203.0.113.7"), ("203.0.113.7",)])
    enrolled.checks = replace(enrolled.checks, resolve_domain=lambda _: next(answers))
    enrolled.answers = ["note.example.com"]
    assert enrolled.command(*SETUP) == 0
    assert enrolled.text.count("还没有查到这个域名的记录") == 1
    assert "域名现在指向 198.51.100.1，不是这台服务器（203.0.113.7）" in enrolled.text


def test_setup_gives_up_waiting_for_the_domain(enrolled: Machine, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("note_cue_node.setup.DNS_WAIT_SECONDS", 0)
    enrolled.checks = replace(enrolled.checks, resolve_domain=lambda _: ())
    enrolled.answers = ["note.example.com"]
    assert enrolled.command(*SETUP) == 1
    assert enrolled.running == ""


def test_setup_asks_for_the_address_behind_nat(enrolled: Machine) -> None:
    enrolled.checks = replace(enrolled.checks, detect_public_ip=lambda: "", resolve_domain=lambda _: ("8.8.8.8",))
    enrolled.answers = ["note.example.com", "abc", "10.0.0.1", "8.8.8.8"]
    assert enrolled.command(*SETUP) == 0
    assert "内网地址" in enrolled.text


def test_unreachable_site_is_only_a_reminder(enrolled: Machine, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("note_cue_node.setup.SITE_WAIT_SECONDS", 0)
    enrolled.checks = replace(enrolled.checks, site_problem=lambda _: "网站打不开")
    enrolled.answers = ["note.example.com"]
    assert enrolled.command(*SETUP) == 0
    assert "放行 80 和 443 端口" in enrolled.text
    assert shown_code(enrolled)


def test_failed_installation_is_reported(enrolled: Machine, other_key: SigningKey) -> None:
    enrolled.site.publish(5, key=other_key)
    enrolled.answers = ["note.example.com"]
    assert enrolled.command(*SETUP) == 1
    assert "开通码" not in enrolled.text
    assert enrolled.hub.reports[-1]["last_update"]["error_code"] == "signature_invalid"


def test_setup_code_is_replaced(machine: Machine) -> None:
    before = env_of(machine)["SETUP_CODE_HASH"]
    assert machine.command("setup-code") == 0
    after = env_of(machine)["SETUP_CODE_HASH"]
    assert after != before
    assert after == hashlib.sha256(shown_code(machine).encode()).hexdigest()
    assert "up -d --no-build --no-deps app" in (machine.deploy_dir / "compose.log").read_text(encoding="utf-8")


# ---------- 定时检查 ----------


def test_manual_node_waits_for_approval(machine: Machine) -> None:
    machine.hub.recommended = machine.site.publish(6, security_sequence=6)
    assert machine.command("run") == 0
    assert machine.running == commit_of(5)
    assert machine.status["available"]["is_security"] is True
    machine.request("approve", 6)
    assert machine.command("run") == 0
    assert machine.running == commit_of(6)
    assert machine.status["available"] is None
    # 更新结束后立即再上报一次
    assert [report["sequence"] for report in machine.hub.reports] == [5, 5, 6]


@pytest.mark.parametrize("sequence", [5, 7])
def test_approval_of_another_version_is_ignored(machine: Machine, sequence: int) -> None:
    machine.hub.recommended = machine.site.publish(6)
    machine.command("run")
    machine.request("approve", sequence)
    machine.command("run")
    assert machine.running == commit_of(5)
    assert machine.state.approved_sequence == 0


def test_approval_does_not_carry_over_to_a_newer_version(machine: Machine) -> None:
    machine.hub.recommended = machine.site.publish(6)
    machine.command("run")
    machine.hub.recommended = machine.site.publish(7)
    machine.request("approve", 6)
    machine.command("run")
    assert machine.running == commit_of(5)


def test_approval_works_while_the_hub_is_down(machine: Machine) -> None:
    machine.hub.recommended = machine.site.publish(6)
    machine.command("run")
    machine.hub.is_down = True
    machine.request("approve", 6)
    assert machine.command("run") == 0
    assert machine.running == commit_of(6)


def test_policy_request(machine: Machine) -> None:
    machine.hub.recommended = machine.site.publish(6)
    machine.request("set_policy", policy="auto")
    assert machine.command("run") == 0
    assert machine.running == commit_of(6)
    assert machine.hub.reports[-1]["update_policy"] == "auto"
    machine.request("set_policy", policy="manual")
    machine.command("run")
    assert machine.status["update_policy"] == "manual"


def test_automatic_update_needs_a_fresh_recommendation(machine: Machine) -> None:
    """之前推荐过的版本可能已经撤回，联系不上管理后台时不自动装。"""
    machine.hub.recommended = machine.site.publish(6)
    machine.command("run")
    machine.set_policy(UpdatePolicy.AUTO)
    machine.hub.is_down = True
    assert machine.command("run") == 0
    assert machine.running == commit_of(5)
    assert machine.state.hub_status is HubStatus.UNAVAILABLE


def test_rejected_node_keeps_running(machine: Machine) -> None:
    machine.set_policy(UpdatePolicy.AUTO)
    machine.hub.recommended = machine.site.publish(6)
    machine.hub.is_rejecting = True
    assert machine.command("run") == 0
    assert machine.running == commit_of(5)
    assert {"code": "hub_rejected", "version": "", "days": 0} in machine.status["notices"]


@pytest.mark.parametrize("sequence", [3, 5])
def test_old_recommendation_is_not_offered(machine: Machine, sequence: int) -> None:
    machine.set_policy(UpdatePolicy.AUTO)
    machine.hub.recommended = machine.site.publish(sequence)
    assert machine.command("run") == 0
    assert machine.status["available"] is None
    assert machine.state.last_update is not None and machine.state.last_update.sequence == 5


def test_tampered_recommendation_is_reported_even_on_a_manual_node(machine: Machine, other_key: SigningKey) -> None:
    machine.hub.recommended = machine.site.publish(6, key=other_key)
    machine.command("run")
    machine.command("run")
    assert machine.status["available"] is None
    assert machine.hub.reports[-1]["last_update"]["error_code"] == "signature_invalid"
    assert len(machine.state.history) == 2


def test_latest_is_checked_once_a_day(machine: Machine) -> None:
    latest = f"{BASE_URL}/latest/download/manifest.json"
    machine.command("run")
    assert machine.site.fetched.count(latest) == 1
    machine.clock.now += 23 * MILLIS_PER_HOUR
    machine.command("run")
    assert machine.site.fetched.count(latest) == 1
    machine.clock.now += MILLIS_PER_HOUR
    machine.command("run")
    assert machine.site.fetched.count(latest) == 2
    # 刚查过：容器反复写请求文件，也不会每次都去访问发布页
    machine.request("check")
    machine.command("run")
    assert machine.site.fetched.count(latest) == 2
    machine.clock.now += FORCED_CHECK_MINUTES * MILLIS_PER_MINUTE
    machine.request("check")
    machine.command("run")
    assert machine.site.fetched.count(latest) == 3
    # 主人在服务器上手动检查不受限制
    machine.command("check")
    assert machine.site.fetched.count(latest) == 4


def test_withheld_release_is_noticed(machine: Machine) -> None:
    machine.site.publish(6)
    machine.clock.now += 14 * MILLIS_PER_DAY
    machine.command("run")
    assert machine.status["notices"] == [{"code": "withheld", "version": "v1.6.0", "days": 15}]


def test_unreachable_release_page_is_noticed(machine: Machine) -> None:
    machine.site.files.clear()
    machine.command("run")
    assert machine.status["notices"] == []
    machine.clock.now += 14 * MILLIS_PER_DAY
    machine.command("run")
    assert machine.status["notices"] == [{"code": "release_unreachable", "version": "", "days": 14}]


def test_unsigned_latest_manifest_is_not_believed(machine: Machine, other_key: SigningKey) -> None:
    machine.command("run")
    machine.site.publish(9, key=other_key)
    machine.command("check")
    latest = machine.state.latest
    assert latest is not None and latest.sequence == 5


def test_replayed_latest_manifest_does_not_go_back(machine: Machine) -> None:
    machine.site.publish(9)
    machine.command("check")
    machine.site.publish(6)
    machine.command("check")
    latest = machine.state.latest
    assert latest is not None and latest.sequence == 9


# ---------- 手动命令 ----------


def test_check_shows_but_does_not_install(machine: Machine) -> None:
    machine.set_policy(UpdatePolicy.AUTO)
    machine.hub.recommended = machine.site.publish(6)
    assert machine.command("check") == 0
    assert "可以更新到：v1.6.0" in machine.text
    assert machine.running == commit_of(5)


def test_update_installs_the_recommended_version(machine: Machine) -> None:
    machine.hub.recommended = machine.site.publish(6)
    machine.site.publish(7)
    assert machine.command("update") == 0
    assert machine.running == commit_of(6)
    machine.hub.recommended = None
    assert machine.command("update") == 0
    assert "已经是最新的版本" in machine.text


@pytest.mark.parametrize("arguments", [("update",), ("update", "--latest")])
def test_update_after_a_rollback_explains_itself(machine: Machine, arguments: tuple[str, ...]) -> None:
    machine.hub.recommended = machine.site.publish(6)
    assert machine.command("update") == 0
    machine.answers = ["v1.5.0"]
    assert machine.command("rollback") == 0
    machine.hub.recommended = None
    assert machine.command(*arguments) == 0
    assert "已经是最新的版本" not in machine.text
    assert "不能再装回去" in machine.text
    assert machine.running == commit_of(5)


def test_update_without_the_hub(machine: Machine, capsys: pytest.CaptureFixture[str]) -> None:
    machine.site.publish(7)
    machine.hub.is_down = True
    assert machine.command("update") == 1
    assert "update --latest" in capsys.readouterr().err
    assert machine.command("update", "--latest") == 0
    assert machine.running == commit_of(7)


def test_update_latest_is_also_protected_from_downgrade(machine: Machine) -> None:
    machine.site.publish(4)
    assert machine.command("update", "--latest") == 0
    assert machine.running == commit_of(5)


def test_failed_update_command(machine: Machine, capsys: pytest.CaptureFixture[str]) -> None:
    machine.hub.recommended = machine.site.publish(6)
    machine.set_fault("fail", "health")
    assert machine.command("update") == 1
    assert "已自动恢复到原来的版本" in capsys.readouterr().err


def test_restart(machine: Machine, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("note_cue_node.deployment.HEALTH_WAIT_SECONDS", 0)
    assert machine.command("restart") == 0
    assert "restart app" in (machine.deploy_dir / "compose.log").read_text(encoding="utf-8")
    (machine.deploy_dir / "unhealthy").touch()
    assert machine.command("restart") == 1


# ---------- 自检 ----------


def run_doctor(machine: Machine, *, stopped: str = "", hub: bool = True) -> dict[str, str]:
    """``stopped`` 是没有开着的定时器。"""
    doctor = Doctor(machine.context(), machine.checks, lambda unit: unit != stopped, lambda _: hub)
    return {result.name: result.problem for result in doctor.run()}


def test_doctor_on_a_healthy_node(machine: Machine) -> None:
    machine.command("run")
    results = run_doctor(machine)
    assert set(results.values()) == {""}
    assert len(results) == 11


def test_doctor_finds_problems(machine: Machine) -> None:
    machine.command("run")
    machine.clock.now += 2 * MILLIS_PER_HOUR
    machine.paths.config_file.chmod(0o644)
    machine.free_gigabytes = 3
    machine.site.files.clear()
    (machine.deploy_dir / "unhealthy").touch()
    machine.checks = SiteChecks(
        detect_public_ip=lambda: "203.0.113.7",
        resolve_domain=lambda _: ("198.51.100.1",),
        site_problem=lambda _: "网站打不开",
    )
    results = run_doctor(machine, hub=False)
    assert {name for name, problem in results.items() if not problem} == {"上次的操作", "QQ 断网检查"}
    assert all("请" in problem for problem in results.values() if problem)
    assert "没有开着" in run_doctor(machine, stopped=TIMER_UNIT)["更新程序"]
    assert "没有开着" in run_doctor(machine, stopped=WATCHDOG_TIMER_UNIT)["QQ 断网检查"]


def test_doctor_explains_that_a_leftover_deploy_pauses_the_watchdog(machine: Machine) -> None:
    (machine.deploy_dir / DEPLOY_JOURNAL).touch()
    results = run_doctor(machine)
    assert "没有做完" in results["上次的操作"]
    assert "已暂停" in results["QQ 断网检查"]


def test_doctor_counts_slots(machine: Machine) -> None:
    script = machine.deploy_dir / "deploy/compose.sh"
    script.write_text('#!/bin/bash\necho \'{"slots_total": 4, "slots_used": 0}\'\n', encoding="utf-8")
    assert "有 4 个" in run_doctor(machine)["QQ 槽位"]


def test_doctor_before_enrolling(fresh: Machine) -> None:
    fresh.context().prepare_directories()
    assert "没有登记" in run_doctor(fresh)["登记"]


def test_doctor_command_exit_code(machine: Machine) -> None:
    assert machine.command("doctor") == 1
    assert "有问题" in machine.text


# ---------- 输出 ----------


def test_progress_is_written_line_by_line(machine: Machine, monkeypatch: pytest.MonkeyPatch) -> None:
    """标准输出接管道时 Python 会攒着不写；停机期间看不到进度，会让人以为卡死了。"""
    pipe = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(io.BufferedWriter(pipe), encoding="utf-8"))  # type: ignore[type-var]
    application = Application(machine.context())
    application.say("正在备份……")
    assert pipe.getvalue().decode() == "正在备份……\n"
    application.say("正在移动……")
    assert pipe.getvalue().decode().endswith("正在移动……\n")


def test_closed_output_does_not_stop_the_command(machine: Machine, monkeypatch: pytest.MonkeyPatch) -> None:
    """逐行写之后，读的一方先退出（如接 ``head``）时会马上出错；命令要照常做完。"""

    class ClosedPipe(io.StringIO):
        def flush(self) -> None:
            raise BrokenPipeError

    monkeypatch.setattr(sys, "stdout", ClosedPipe())
    Application(machine.context()).say("正在更新……")


# ---------- 保密 ----------


def test_secrets_do_not_leak(fresh: Machine, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """安装码、令牌、开通码不进日志、状态、环境变量与子进程参数；令牌只在配置文件里。"""
    install_code, node_token = fresh.hub.install_code, fresh.hub.node_token
    fresh.stdin = install_code
    fresh.site.publish(5)
    fresh.answers = ["note.example.com"]
    assert fresh.command(*ENROLL) == 0
    assert fresh.command(*SETUP) == 0
    setup_code = shown_code(fresh)
    fresh.hub.recommended = fresh.site.publish(6)
    assert fresh.command("update") == 0
    fresh.hub.is_rejecting = True
    fresh.command("check")
    captured = capsys.readouterr()
    contents = {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}
    assert any(path.name == "node.log" and content for path, content in contents.items())
    assert any(path.name == "environment.log" for path in contents)
    for secret in (install_code, node_token, setup_code):
        holders = {path for path, content in contents.items() if secret.encode() in content}
        assert holders == ({fresh.paths.config_file} if secret == node_token else set())
        assert secret not in captured.out + captured.err
    assert node_token not in fresh.text and install_code not in fresh.text


def test_log_files_are_private(machine: Machine) -> None:
    assert machine.paths.log_dir.stat().st_mode & 0o777 == 0o700
    assert machine.paths.state_file.stat().st_mode & 0o777 == 0o600
