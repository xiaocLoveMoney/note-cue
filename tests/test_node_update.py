"""「系统更新」页：权限、状态文件的各种异常、三种请求、二次验证、频控与审计；以及 ``tools/node_status``。"""

import asyncio
import copy
import json
import os
import re
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pyotp
import pytest
from sqlalchemy import select

from note_cue.api import admin_routes, node_update_routes
from note_cue.api.app import create_app
from note_cue.api.security import WindowRateLimiter
from note_cue.app_context import AppContext, build_context
from note_cue.clock import now_millis
from note_cue.consts.auth_consts import AuditAction, Role
from note_cue.consts.node_update_consts import (
    MAX_NOTES_LENGTH,
    MAX_STATUS_BYTES,
    PENDING_REQUEST_MINUTES,
    REQUEST_FILE_NAME,
    STATUS_FILE_NAME,
    NoticeCode,
    RunningStep,
    UpdateErrorCode,
    UpdateResult,
)
from note_cue.consts.time_consts import MILLIS_PER_HOUR, MILLIS_PER_MINUTE, MILLIS_PER_SECOND
from note_cue.consts.web_consts import LOGIN_MAX_FAILURES
from note_cue.model.orm import AuditLog
from note_cue.service.node_update_service import parse_status
from note_cue.tools import node_status
from tests.conftest import TEST_BASE_URL
from tests.fakes import ScriptedCompleter, TestUser, login_as, make_settings

PAGE = "/admin/update"
OFFERED_SEQUENCE = 12
NOT_RUNNING_TEXT = "更新程序没有在运行"
SAMPLE_PATH = Path(__file__).parent / "node" / "fixtures" / "status_sample.json"
POSTS: tuple[tuple[str, dict[str, str]], ...] = (
    ("/check", {}),
    ("/approve", {"sequence": str(OFFERED_SEQUENCE)}),
    ("/policy", {"policy": "auto"}),
)


def make_status(**overrides: Any) -> dict[str, Any]:
    """一份完整合法的状态：装着 v1.3.0，提供 v1.4.0。"""
    now = now_millis()
    last = {
        "version": "v1.3.0",
        "sequence": 11,
        "result": UpdateResult.SUCCEEDED,
        "error_code": "",
        "finished_at": now - MILLIS_PER_HOUR,
    }
    status = {
        "protocol": 1,
        "checked_at": now,
        "version": "v1.3.0",
        "sequence": 11,
        "update_policy": "manual",
        "available": {
            "version": "v1.4.0",
            "sequence": OFFERED_SEQUENCE,
            "notes": "修复若干问题",
            "is_security": False,
            "created_at": now - MILLIS_PER_HOUR,
        },
        "is_blocked": False,
        "running_step": "",
        "last_update": last,
        "notices": [],
        "history": [{**last, "operation": "update"}],
    }
    return {**status, **overrides}


@dataclass(slots=True)
class UpdateEnv:
    client: httpx.AsyncClient
    context: AppContext
    owner: TestUser
    csrf: str
    status_path: Path
    request_path: Path

    def write_status(self, **overrides: Any) -> None:
        self.status_path.write_text(json.dumps(make_status(**overrides)), encoding="utf-8")

    def take_request(self) -> dict[str, Any] | None:
        """像更新程序那样取走请求。"""
        if not self.request_path.exists():
            return None
        content = json.loads(self.request_path.read_text(encoding="utf-8"))
        self.request_path.unlink()
        return content

    def reauth(self) -> dict[str, str]:
        return {"current_password": self.owner.password, "totp_code": pyotp.TOTP(self.owner.totp_seed).now()}

    async def post(self, path: str, **fields: str) -> str:
        """提交并返回跳回页面时带的提示。"""
        response = await self.client.post(PAGE + path, data={"csrf_token": self.csrf, **fields})
        assert response.status_code == 303, response.status_code
        location = urlsplit(response.headers["location"])
        assert location.path == PAGE
        return parse_qs(location.query)["notice"][0]

    async def page(self) -> str:
        response = await self.client.get(PAGE)
        assert response.status_code == 200, response.status_code
        return response.text

    async def logs(self) -> list[AuditLog]:
        async with self.context.session_factory() as session:
            return list(await session.scalars(select(AuditLog).order_by(AuditLog.id)))


MakeEnv = Callable[..., Awaitable[UpdateEnv]]


@pytest.fixture
async def make_env(
    tmp_path: Path, database_url: str, session_factory, owner_user: TestUser, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[MakeEnv]:
    monkeypatch.setattr(admin_routes, "reauth_limiter", copy.deepcopy(admin_routes.reauth_limiter))
    monkeypatch.setattr(
        node_update_routes, "update_request_limiter", copy.deepcopy(node_update_routes.update_request_limiter)
    )
    opened: list[tuple[httpx.AsyncClient, AppContext]] = []

    async def make(**overrides: Any) -> UpdateEnv:
        status_dir, request_dir = tmp_path / "public", tmp_path / "requests"
        status_dir.mkdir()
        request_dir.mkdir()
        values = {
            "database_url": database_url,
            "node_mode": True,
            "node_status_dir": status_dir,
            "node_request_dir": request_dir,
            **overrides,
        }
        settings = make_settings(tmp_path, **values)
        context = build_context(settings, completer=ScriptedCompleter([]), notifiers=[], operator_id=owner_user.id)
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(context)), base_url=TEST_BASE_URL)
        opened.append((client, context))
        csrf = await login_as(client, owner_user)
        return UpdateEnv(
            client, context, owner_user, csrf, status_dir / STATUS_FILE_NAME, request_dir / REQUEST_FILE_NAME
        )

    yield make
    for client, context in opened:
        await client.aclose()
        await context.close()


@pytest.fixture
async def env(make_env: MakeEnv) -> UpdateEnv:
    env = await make_env()
    env.write_status()
    return env


# ---------------------------------------------------------------- 权限


async def test_everything_is_404_outside_node_mode(make_env: MakeEnv) -> None:
    env = await make_env(node_mode=False)
    env.write_status()
    assert (await env.client.get(PAGE)).status_code == 404
    for path, fields in POSTS:
        data = {"csrf_token": env.csrf, **fields, **env.reauth()}
        assert (await env.client.post(PAGE + path, data=data)).status_code == 404
    assert env.take_request() is None
    assert PAGE not in (await env.client.get("/admin/users")).text


async def test_anonymous_gets_404_outside_node_mode(make_env: MakeEnv) -> None:
    """不跳登录页：跳转会透露这个地址存在。"""
    env = await make_env(node_mode=False)
    env.client.cookies.clear()
    for path in (PAGE, "/setup"):
        response = await env.client.get(path)
        assert response.status_code == 404 and "location" not in response.headers
    for path, fields in POSTS:
        assert (await env.client.post(PAGE + path, data=fields)).status_code == 404


@pytest.mark.parametrize("role", [Role.USER, Role.STAFF, Role.ADMIN])
@pytest.mark.parametrize("has_totp", [True, False])
async def test_everything_is_404_for_non_owner(env: UpdateEnv, make_user, role: Role, has_totp: bool) -> None:
    user = await make_user(role=role, totp=has_totp)
    csrf = await login_as(env.client, user)
    assert (await env.client.get(PAGE)).status_code == 404
    for path, fields in POSTS:
        assert (await env.client.post(PAGE + path, data={"csrf_token": csrf, **fields})).status_code == 404
        # 表单残缺时也是 404，不是 422
        assert (await env.client.post(PAGE + path)).status_code == 404
    assert env.take_request() is None
    if role == Role.ADMIN and has_totp:
        assert PAGE not in (await env.client.get("/admin/users")).text


async def test_anonymous_goes_to_login(env: UpdateEnv) -> None:
    env.client.cookies.clear()
    assert (await env.client.get(PAGE)).headers["location"] == "/login"
    for path, fields in POSTS:
        assert (await env.client.post(PAGE + path, data=fields)).headers["location"] == "/login"
    assert env.take_request() is None


async def test_owner_sees_the_entry(env: UpdateEnv) -> None:
    assert f'href="{PAGE}"' in (await env.client.get("/admin/users")).text


async def test_csrf_is_required(env: UpdateEnv) -> None:
    for path, fields in POSTS:
        data = {"csrf_token": secrets.token_urlsafe(), **fields, **env.reauth()}
        assert (await env.client.post(PAGE + path, data=data)).status_code == 403
    assert env.take_request() is None


# ---------------------------------------------------------------- 状态文件


async def test_page_shows_versions(env: UpdateEnv) -> None:
    page = await env.page()
    assert "v1.3.0" in page and "v1.4.0" in page and "修复若干问题" in page and "同意更新" in page
    assert NOT_RUNNING_TEXT not in page and "包含安全更新" not in page
    assert "sudo note-cue-node rollback" in page and "sudo note-cue-node restart" in page


async def test_notes_are_escaped(env: UpdateEnv) -> None:
    available = {**make_status()["available"], "notes": "<script>alert(1)</script>\n第二行", "is_security": True}
    env.write_status(available=available)
    page = await env.page()
    assert "<script>alert(1)" not in page and "&lt;script&gt;alert(1)" in page
    assert "包含安全更新" in page


def _missing(path: Path) -> None:
    path.unlink()


def _directory(path: Path) -> None:
    path.unlink()
    path.mkdir()


def _pipe(path: Path) -> None:
    path.unlink()
    os.mkfifo(path)


def _symlink(path: Path) -> None:
    target = path.with_name("elsewhere.json")
    path.rename(target)
    path.symlink_to(target)


def _oversized(path: Path) -> None:
    path.write_bytes(path.read_bytes() + b" " * MAX_STATUS_BYTES)


def _content(raw: bytes) -> Callable[[Path], None]:
    return lambda path: path.write_bytes(raw) and None


BROKEN_FILES: dict[str, Callable[[Path], None]] = {
    "missing": _missing,
    "directory": _directory,
    "pipe": _pipe,
    "symlink": _symlink,
    "oversized": _oversized,
    "empty": _content(b""),
    "truncated": _content(b'{"protocol": 1, "checked'),
    "not-utf8": _content(b"\xff\xfe\x00"),
    "array": _content(b"[]"),
    "deep": _content(b"[" * (MAX_STATUS_BYTES - 1)),
    "huge-number": _content(b'{"protocol": ' + b"9" * 5000 + b"}"),
}


@pytest.mark.parametrize("name", BROKEN_FILES)
async def test_unusable_status_shows_a_hint(env: UpdateEnv, name: str) -> None:
    BROKEN_FILES[name](env.status_path)
    page = await env.page()
    assert NOT_RUNNING_TEXT in page and "同意更新" not in page
    # 没有状态就没有正在提供的版本
    assert await env.post("/approve", sequence=str(OFFERED_SEQUENCE), **env.reauth()) == "update_not_offered"
    assert env.take_request() is None


@pytest.mark.parametrize("offset", [-2 * MILLIS_PER_HOUR, 2 * MILLIS_PER_HOUR], ids=["old", "future"])
async def test_stale_status_shows_a_hint_and_the_old_data(env: UpdateEnv, offset: int) -> None:
    env.write_status(checked_at=now_millis() + offset, running_step="migrate")
    page = await env.page()
    assert NOT_RUNNING_TEXT in page and "v1.3.0" in page
    assert "正在更新" not in page


def _record(**overrides: Any) -> dict[str, Any]:
    return {**make_status()["last_update"], **overrides}


def _available(**overrides: Any) -> dict[str, Any]:
    return {**make_status()["available"], **overrides}


@pytest.mark.parametrize(
    "overrides",
    [
        {"protocol": 2},
        {"protocol": True},
        {"protocol": "1"},
        {"checked_at": -1},
        {"checked_at": 1.5},
        {"checked_at": 10**20},
        {"version": "1.3.0"},
        {"version": "v1.3.0\n"},
        {"sequence": -1},
        {"sequence": 10**6 + 1},
        {"sequence": True},
        {"update_policy": "always"},
        {"is_blocked": 0},
        {"running_step": "reboot"},
        {"available": {}},
        {"available": _available(version="")},
        {"available": _available(sequence=0)},
        {"available": _available(notes="x" * (MAX_NOTES_LENGTH + 1))},
        {"available": _available(url="https://example.com")},
        {"last_update": _record(result="ok")},
        {"last_update": _record(error_code="boom")},
        {"notices": [{"code": "other", "version": "", "days": 0}]},
        {"notices": [{"code": "withheld", "version": "v1.4.0", "days": -1}]},
        {"history": [_record()]},
        {"history": [_record(operation="update")] * 21},
        {"unknown": 1},
    ],
    ids=lambda value: json.dumps(value)[:40],
)
def test_parser_rejects(overrides: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        parse_status(json.dumps(make_status(**overrides)).encode())


@pytest.mark.parametrize("key", list(make_status()))
def test_parser_requires_every_key_once(key: str) -> None:
    status = make_status()
    raw = json.dumps(status)
    parse_status(raw.encode())
    duplicated = raw[:-1] + f", {json.dumps(key)}: {json.dumps(status[key])}}}"
    with pytest.raises(ValueError, match="duplicate"):
        parse_status(duplicated.encode())
    del status[key]
    with pytest.raises(ValueError):
        parse_status(json.dumps(status).encode())


def test_parser_accepts_a_server_without_any_version() -> None:
    raw = json.dumps(make_status(version="", sequence=0, available=None, last_update=None, history=[])).encode()
    assert parse_status(raw).version == ""


@pytest.mark.skipif(not SAMPLE_PATH.exists(), reason="N4 的样例还没有落地")
async def test_sample_written_by_the_updater(env: UpdateEnv) -> None:
    raw = SAMPLE_PATH.read_bytes()
    assert parse_status(raw).model_dump(mode="json") == json.loads(raw)
    env.status_path.write_bytes(raw)
    await env.page()


@pytest.mark.parametrize("code", [code for code in UpdateErrorCode if code])
async def test_every_error_code_has_text(env: UpdateEnv, code: UpdateErrorCode) -> None:
    record = _record(result="failed", error_code=code.value)
    env.write_status(last_update=record, history=[{**record, "operation": "rollback"}])
    page = await env.page()
    assert re.search(r"原因：[^<\s]", page) and "回滚" in page


@pytest.mark.parametrize("step", [step for step in RunningStep if step])
async def test_running_step_hides_the_approval(env: UpdateEnv, step: RunningStep) -> None:
    env.write_status(running_step=step.value)
    page = await env.page()
    assert re.search(r"正在更新：[^<\s]", page) and "短暂打不开" in page and "同意更新" not in page
    assert f'data-update-state="{step.value}"' in page and "/static/js/node-update.js" in page
    assert await env.post("/approve", sequence=str(OFFERED_SEQUENCE), **env.reauth()) == "update_running"
    assert env.take_request() is None


async def test_notices(env: UpdateEnv) -> None:
    env.write_status(
        notices=[
            {"code": NoticeCode.WITHHELD, "version": "v1.5.0", "days": 15},
            {"code": NoticeCode.RELEASE_UNREACHABLE, "version": "", "days": 16},
            {"code": NoticeCode.HUB_REJECTED, "version": "", "days": 0},
        ]
    )
    page = await env.page()
    assert "有新版本 v1.5.0 已发布 15 天，但管理后台一直没有推荐" in page
    assert "已经 16 天查不到新版本" in page and "管理后台不再认识这台服务器" in page
    assert "note-cue-node update --latest" in page and "note-cue-node enroll" in page


async def test_failed_restore_is_shown_prominently(env: UpdateEnv) -> None:
    """现场一直留着时，不能更新，QQ 断网检查也暂停，主人要能看出来。"""
    env.write_status(is_blocked=True, last_update=_record(result="failed", error_code="restore_failed"))
    page = await env.page()
    assert "没能恢复" in page and "不会自动重连" in page and "note-cue-node doctor" in page
    assert "已恢复到原来的版本，所以" not in page
    assert "/admin/update/approve" not in page
    env.write_status(last_update=_record(result="rolled_back", error_code="health_failed"))
    assert "不会自动重连" not in await env.page()


async def test_concurrent_reauth_does_not_add_guesses(env: UpdateEnv) -> None:
    wrong = {**env.reauth(), "current_password": secrets.token_hex(4)}
    attempts = [env.post("/approve", sequence=str(OFFERED_SEQUENCE), **wrong) for _ in range(LOGIN_MAX_FAILURES * 2)]
    notices = await asyncio.gather(*attempts)
    assert (notices.count("reauth_failed"), notices.count("reauth_locked")) == (LOGIN_MAX_FAILURES, LOGIN_MAX_FAILURES)


async def test_blocked_version_offers_a_retry(env: UpdateEnv) -> None:
    env.write_status(is_blocked=True)
    page = await env.page()
    assert "重试" in page and "同意更新" not in page and "不会再自动安装" in page
    assert await env.post("/approve", sequence=str(OFFERED_SEQUENCE), **env.reauth()) == "update_approved"


# ---------------------------------------------------------------- 请求


async def test_check(env: UpdateEnv) -> None:
    assert await env.post("/check") == "update_checking"
    assert env.request_path.stat().st_mode & 0o777 == 0o600
    assert env.take_request() == {"protocol": 1, "action": "check", "sequence": None, "policy": None}
    assert list(env.request_path.parent.iterdir()) == []


async def test_approve_writes_request_and_audit(env: UpdateEnv) -> None:
    assert await env.post("/approve", sequence=str(OFFERED_SEQUENCE), **env.reauth()) == "update_approved"
    assert env.take_request() == {"protocol": 1, "action": "approve", "sequence": OFFERED_SEQUENCE, "policy": None}
    [log] = await env.logs()
    assert (log.action, log.actor_id) == (AuditAction.SYSTEM_UPDATE_APPROVE, env.owner.id)
    assert log.detail == {"version": "v1.4.0", "sequence": OFFERED_SEQUENCE}
    assert "同意系统更新" in (await env.client.get("/admin/audit")).text


@pytest.mark.parametrize("sequence", [OFFERED_SEQUENCE - 1, OFFERED_SEQUENCE + 1])
async def test_approve_refuses_another_sequence(env: UpdateEnv, sequence: int) -> None:
    assert await env.post("/approve", sequence=str(sequence), **env.reauth()) == "update_not_offered"
    assert env.take_request() is None and await env.logs() == []


@pytest.mark.parametrize("sequence", ["0", "-1", "1000001", "abc", ""])
async def test_approve_validates_the_sequence(env: UpdateEnv, sequence: str) -> None:
    data = {"csrf_token": env.csrf, "sequence": sequence, **env.reauth()}
    assert (await env.client.post(PAGE + "/approve", data=data)).status_code == 422


async def test_approve_when_nothing_is_offered(env: UpdateEnv) -> None:
    env.write_status(available=None)
    assert "没有可安装的新版本" in await env.page()
    assert await env.post("/approve", sequence=str(OFFERED_SEQUENCE), **env.reauth()) == "update_not_offered"


@pytest.mark.parametrize(
    ("path", "fields"), [("/approve", {"sequence": str(OFFERED_SEQUENCE)}), ("/policy", {"policy": "auto"})]
)
async def test_sensitive_actions_need_reauth(env: UpdateEnv, path: str, fields: dict[str, str]) -> None:
    assert await env.post(path, **fields) == "reauth_failed"
    assert await env.post(path, **fields, current_password=env.owner.password) == "reauth_failed"
    for _ in range(LOGIN_MAX_FAILURES - 2):
        wrong = {**env.reauth(), "current_password": secrets.token_urlsafe()}
        assert await env.post(path, **fields, **wrong) == "reauth_failed"
    assert await env.post(path, **fields, **env.reauth()) == "reauth_locked"
    assert env.take_request() is None and await env.logs() == []


async def test_policy(env: UpdateEnv) -> None:
    assert await env.post("/policy", policy="auto", **env.reauth()) == "update_policy_changed"
    assert env.take_request() == {"protocol": 1, "action": "set_policy", "sequence": None, "policy": "auto"}
    env.write_status(update_policy="auto")
    assert "改为手动" in await env.page()
    # 改成手动只会让更新停下，不要二次验证
    assert await env.post("/policy", policy="manual") == "update_policy_changed"
    assert env.take_request() == {"protocol": 1, "action": "set_policy", "sequence": None, "policy": "manual"}
    assert [log.detail for log in await env.logs()] == [{"policy": "auto"}, {"policy": "manual"}]


async def test_waiting_request_is_not_overwritten(env: UpdateEnv) -> None:
    assert await env.post("/approve", sequence=str(OFFERED_SEQUENCE), **env.reauth()) == "update_approved"
    page = await env.page()
    assert "等待更新程序处理" in page and "同意更新" not in page
    # 检查不会盖掉还没处理的同意，处理它时本来就会检查
    assert await env.post("/check") == "update_checking"
    assert await env.post("/policy", policy="manual") == "update_pending"
    # 放了很久还在，说明更新程序没在处理，允许改主意
    old = now_millis() / MILLIS_PER_SECOND - PENDING_REQUEST_MINUTES * MILLIS_PER_MINUTE / MILLIS_PER_SECOND - 1
    os.utime(env.request_path, (old, old))
    assert await env.post("/policy", policy="manual") == "update_policy_changed"
    assert env.take_request()["action"] == "set_policy"


async def test_concurrent_requests_do_not_overwrite_each_other(env: UpdateEnv) -> None:
    notices = await asyncio.gather(*(env.post("/policy", policy="manual") for _ in range(5)))
    assert sorted(notices) == ["update_pending"] * 4 + ["update_policy_changed"]
    assert len(await env.logs()) == 1


async def test_unwritable_directory_is_reported_and_not_audited(env: UpdateEnv) -> None:
    env.request_path.parent.rmdir()
    assert await env.post("/check") == "update_write_failed"
    assert await env.post("/approve", sequence=str(OFFERED_SEQUENCE), **env.reauth()) == "update_write_failed"
    assert await env.logs() == []


async def test_failed_rename_leaves_no_temporary_file(env: UpdateEnv) -> None:
    env.request_path.mkdir()
    old = now_millis() / MILLIS_PER_SECOND - MILLIS_PER_HOUR / MILLIS_PER_SECOND
    os.utime(env.request_path, (old, old))
    assert await env.post("/check") == "update_write_failed"
    assert list(env.request_path.parent.iterdir()) == [env.request_path]


async def test_requests_are_rate_limited(env: UpdateEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(node_update_routes, "update_request_limiter", WindowRateLimiter(1))
    assert await env.post("/check") == "update_checking"
    env.take_request()
    assert await env.post("/check") == "update_limited"
    assert await env.post("/approve", sequence=str(OFFERED_SEQUENCE), **env.reauth()) == "update_limited"
    assert env.take_request() is None


async def test_every_notice_has_text(env: UpdateEnv) -> None:
    for notice in node_update_routes.UpdateNotice:
        page = (await env.client.get(PAGE, params={"notice": notice.value})).text
        assert "admin-notice" in page, notice
    assert (await env.client.get(PAGE, params={"notice": "whatever"})).status_code == 422


# ---------------------------------------------------------------- tools/node_status


async def test_node_status_counts_slots(slot_env, make_slot_user, database_url: str) -> None:
    context = await slot_env(3, has_egress=False).open_context(settings_overrides={"node_mode": True})
    assert await node_status.count_slots(database_url) == {"slots_total": 3, "slots_used": 0}
    await make_slot_user(context, 2)
    assert await node_status.count_slots(database_url) == {"slots_total": 3, "slots_used": 1}


def test_node_status_prints_only_json(monkeypatch, capsys) -> None:
    async def counts(_url: str) -> dict[str, int]:
        return {"slots_total": 3, "slots_used": 1}

    monkeypatch.setattr(node_status, "count_slots", counts)
    assert node_status.main([]) == 0
    # 旧的更新程序遇到多出来的字段会丢掉整份回答，所以不加参数时格式不能变
    assert json.loads(capsys.readouterr().out) == {"slots_total": 3, "slots_used": 1}
    for is_healthy in (True, False):
        monkeypatch.setattr(node_status, "is_site_healthy", lambda value=is_healthy: value)
        assert node_status.main(["--with-health"]) == 0
        assert json.loads(capsys.readouterr().out) == {"slots_total": 3, "slots_used": 1, "is_healthy": is_healthy}


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [(200, b'{"status": "ok"}', True), (200, b"[]", False), (200, b"oops", False), (503, b'{"status": "ok"}', False)],
)
def test_node_status_asks_the_site(status: int, body: bytes, expected: bool) -> None:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(status)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_: object) -> None:
            """不往终端打印。"""

    with HTTPServer(("127.0.0.1", 0), Handler) as server, ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(server.handle_request)
        assert node_status.is_site_healthy(f"http://127.0.0.1:{server.server_port}/healthz") is expected
    assert not node_status.is_site_healthy(f"http://127.0.0.1:{server.server_port}/healthz")


def test_node_status_failure_is_quiet(monkeypatch, capsys, caplog, tmp_path) -> None:
    location = tmp_path / "missing" / "note.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{location}")
    assert node_status.main([]) == node_status.EXIT_FAILED
    assert capsys.readouterr().out == "" and str(location) not in caplog.text
