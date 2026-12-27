"""概览（``/admin``）：数字、待处理、版本推荐、系统状态、最近操作，以及各区块按权限裁剪。"""

import re
import secrets
from html import unescape

import httpx
import pytest
from sqlalchemy import event

from note_cue.clock import now_millis
from note_cue.consts.auth_consts import AuditAction, Permission, Role, UserStatus
from note_cue.consts.setting_consts import SETTING_FALSE, SETTING_TRUE, SystemSettingKey
from note_cue.consts.time_consts import MILLIS_PER_DAY, MILLIS_PER_HOUR, MILLIS_PER_MINUTE
from note_cue.dao import app_setting_dao, audit_dao, invite_dao
from note_cue.dao.invite_dao import UsableInvites
from note_cue.model.account_orm import AuditLog, InviteCode
from note_cue.service.user_admin_service import AdminForbiddenError
from note_cue_hub.consts.auth_consts import HubAuditAction, HubPermission
from note_cue_hub.consts.node_consts import NODE_STALE_MINUTES, UpdateResult
from note_cue_hub.consts.release_consts import PauseReason, RejectReason, ReleaseState, SyncOutcome
from note_cue_hub.dao import node_dao, release_dao
from note_cue_hub.service import overview_service
from note_cue_hub.service.overview_service import (
    MAX_PENDING_ACCOUNTS,
    MAX_RECENT_LOGS,
    OverviewService,
    TodoKind,
)
from note_cue_hub.service.release_service import SyncStatus
from tests.fakes import TestUser
from tests.hub.conftest import HubWebEnv, MakeHubUser, MakeNode, hub_login
from tests.hub.release_fakes import make_release, node_values, offered, reported

HTTP_OK = 200
OVERVIEW_PATH = "/admin"
XSS_TEXT = "<script>alert(1)</script>"
TAG_PATTERN = re.compile(r"<[^>]+>")
FORBIDDEN_MARKUP = re.compile(r"<style|\sstyle=|\son[a-z]+=|<script(?![^>]*\ssrc=)|https?://(?!www\.w3\.org)")
MAX_QUERIES = 40
"""一次概览的语句数上限，含会话校验与侧栏；远高于实际值，只防止按行查询。"""


def text_of(html: str) -> str:
    """去掉标签后的文字，空白合成一个空格。"""
    return " ".join(unescape(TAG_PATTERN.sub(" ", html)).split())


def main_of(page: str) -> str:
    found = re.search(r"<main .*?</main>", page, re.S)
    assert found
    return found[0]


def stats_of(page: str) -> dict[str, list[str]]:
    """数字条：名称 →（数字, 说明）。"""
    stats = {}
    for block in re.findall(r'<div class="hub-stat">.*?</div>', page, re.S):
        label = re.search(r"<dt>(.*?)</dt>", block, re.S)
        assert label
        stats[text_of(label[1])] = [text_of(item) for item in re.findall(r"<dd[^>]*>(.*?)</dd>", block, re.S)]
    return stats


def todos_of(page: str) -> list[tuple[str, str]]:
    """待处理：每条的（文字, 链接地址）。"""
    todos = []
    for block in re.findall(r'<li class="overview-todo-item".*?</li>', page, re.S):
        text = re.search(r'<span class="overview-todo-text">(.*?)</span>', block, re.S)
        href = re.search(r'<a class="link" href="([^"]+)"', block)
        assert text and href
        todos.append((text_of(text[1]), href[1]))
    return todos


def panel_of(page: str, panel_id: str) -> str:
    found = re.search(rf'<section class="hub-panel" aria-labelledby="{panel_id}-title">.*?</section>', page, re.S)
    assert found, panel_id
    return found[0]


async def save(env: HubWebEnv, *rows: object) -> None:
    async with env.context.session_factory() as session:
        session.add_all(rows)
        await session.commit()


async def open_as(env: HubWebEnv, make_hub_user: MakeHubUser, role: Role) -> tuple[httpx.AsyncClient, TestUser]:
    if role == Role.OWNER:
        return env.client, env.owner
    user = await make_hub_user(role=role)
    client = env.open_client()
    await hub_login(client, user)
    return client, user


async def overview_text(client: httpx.AsyncClient) -> str:
    response = await client.get(OVERVIEW_PATH)
    assert response.status_code == HTTP_OK
    return response.text


def invite(creator: TestUser, now: int, **values: object) -> InviteCode:
    defaults = {
        "code_hash": secrets.token_hex(32),
        "note": "",
        "max_uses": 1,
        "used_count": 0,
        "is_revoked": False,
        "expires_at": now + MILLIS_PER_DAY,
        "created_by": creator.id,
        "gmt_create": now,
        "gmt_modified": now,
    }
    return InviteCode(**{**defaults, **values})


def service_of(env: HubWebEnv) -> OverviewService:
    return env.context.overview


def set_last_sync(env: HubWebEnv, outcome: SyncOutcome, reason: RejectReason | None = None) -> None:
    env.context.releases._last_sync = SyncStatus(now_millis(), outcome, reason)  # noqa: SLF001 -- 只在内存里


# ---------- 邀请码统计 ----------


async def test_summarize_usable_counts_only_usable_invites(hub_web: HubWebEnv, make_hub_user: MakeHubUser) -> None:
    now = now_millis()
    staff = await make_hub_user(role=Role.STAFF)
    async with hub_web.context.session_factory() as session:
        assert await invite_dao.summarize_usable(session, now) == UsableInvites(0, None)
    await save(
        hub_web,
        invite(hub_web.owner, now, expires_at=None),
        invite(hub_web.owner, now, expires_at=now + MILLIS_PER_HOUR),
        invite(hub_web.owner, now, expires_at=now),
        invite(hub_web.owner, now, used_count=1),
        invite(hub_web.owner, now, is_revoked=True),
        invite(staff, now, expires_at=now + MILLIS_PER_DAY),
    )
    async with hub_web.context.session_factory() as session:
        assert await invite_dao.summarize_usable(session, now) == UsableInvites(3, now + MILLIS_PER_HOUR)
        own = await invite_dao.summarize_usable(session, now, created_by=staff.id)
        assert own == UsableInvites(1, now + MILLIS_PER_DAY)
        for user in (staff, hub_web.owner):
            summary = await invite_dao.summarize_usable(session, now, created_by=user.id)
            assert summary.count == await invite_dao.count_usable_by_creator(session, user.id, now)


async def test_never_expiring_invites_have_no_nearest_expiry(hub_web: HubWebEnv) -> None:
    now = now_millis()
    await save(hub_web, invite(hub_web.owner, now, expires_at=None))
    async with hub_web.context.session_factory() as session:
        assert await invite_dao.summarize_usable(session, now) == UsableInvites(1, None)
    assert stats_of(await overview_text(hub_web.client))["可用邀请码"] == ["1", "都不会过期"]


# ---------- 空的状态 ----------


async def test_empty_overview_says_so_plainly(hub_web: HubWebEnv) -> None:
    page = await overview_text(hub_web.client)
    assert "没有待处理的事项" in panel_of(page, "todo") and todos_of(page) == []
    assert "hub-panel-count" not in page
    assert "启动后还没有检查过" in panel_of(page, "system")
    assert "还没有推荐过版本" in panel_of(page, "rollout") and "<progress" not in page
    assert "还没有记录" in panel_of(page, "recent")
    assert stats_of(page) == {
        "用户": ["1", "没有待审核"],
        "服务器": ["0", "还没有接入"],
        "当前推荐版本": ["—", "还没有推荐过"],
        "可用邀请码": ["0", "没有可用的"],
    }


# ---------- 数字与待处理 ----------


async def test_numbers_and_todos_link_to_filtered_lists(
    hub_web: HubWebEnv, make_hub_user: MakeHubUser, make_node: MakeNode
) -> None:
    now = now_millis()
    for _ in range(2):
        await make_hub_user(status=UserStatus.PENDING)
    fresh = {"last_seen_at": now}
    await make_node(hub_web.owner, **node_values(1, **fresh))
    await make_node(hub_web.owner, **node_values(1, **fresh))
    await make_node(hub_web.owner, **node_values(1, is_healthy=False, **fresh))
    user = await make_hub_user()
    await make_node(user, **node_values(1, last_seen_at=now - 2 * NODE_STALE_MINUTES * MILLIS_PER_MINUTE))
    await make_node(user, token_hash=None)
    await save(hub_web, make_release(2, ReleaseState.COMPLETED), make_release(3, ReleaseState.AVAILABLE))
    page = await overview_text(hub_web.client)
    stats = stats_of(page)
    assert stats["用户"] == ["4", "2 个待审核"]
    assert stats["服务器"] == ["5", "2 台正常"]
    assert todos_of(page) == [
        ("2 个账号等待审核", "/admin/users?status=pending"),
        ("1 台服务器不正常", "/admin/nodes?status=unhealthy"),
        ("1 台服务器很久没有消息", "/admin/nodes?status=stale"),
        ("v0.3.0 等待放行", "/admin/releases/3"),
    ]
    assert "没有待处理的事项" not in page
    head = re.search(r"<header.*?</header>", panel_of(page, "todo"), re.S)
    assert head and text_of(head[0]) == "待处理 4 条"
    for _text, href in todos_of(page):
        assert (await hub_web.client.get(href)).status_code == HTTP_OK, href


async def test_several_waiting_releases_are_one_item(hub_web: HubWebEnv) -> None:
    await save(hub_web, *(make_release(number, ReleaseState.AVAILABLE) for number in (2, 3, 4)))
    assert todos_of(await overview_text(hub_web.client)) == [("v0.4.0 等 3 个版本等待放行", "/admin/releases")]


@pytest.mark.parametrize("role", [Role.ADMIN, Role.OWNER])
async def test_only_the_owner_can_handle_releases(hub_web: HubWebEnv, make_hub_user: MakeHubUser, role: Role) -> None:
    await save(
        hub_web,
        make_release(2, ReleaseState.PAUSED, pause_reason=PauseReason.ROLLOUT_FAILED.value),
        make_release(3, ReleaseState.AVAILABLE),
    )
    client, _user = await open_as(hub_web, make_hub_user, role)
    page = await overview_text(client)
    assert todos_of(page) == [("v0.3.0 等待放行", "/admin/releases/3"), ("v0.2.0 已暂停推荐", "/admin/releases/2")]
    assert page.count("等所有者处理") == (0 if role == Role.OWNER else 2)
    assert "更新失败的用户太多" in page


@pytest.mark.parametrize(
    ("outcome", "text"),
    [
        (SyncOutcome.UNREACHABLE, "访问不了发布页"),
        (SyncOutcome.REJECTED, "拒绝了发布页上的内容"),
        (SyncOutcome.UNCHANGED, None),
        (SyncOutcome.DISCOVERED, None),
        (SyncOutcome.NOT_CONFIGURED, None),
    ],
)
async def test_release_page_trouble_is_a_todo(hub_web: HubWebEnv, outcome: SyncOutcome, text: str | None) -> None:
    set_last_sync(hub_web, outcome, RejectReason.SIGNATURE_INVALID if outcome == SyncOutcome.REJECTED else None)
    page = await overview_text(hub_web.client)
    assert todos_of(page) == ([(text, "/admin/releases")] if text else [])
    assert "启动后还没有检查过" not in page
    assert ("签名不对" in page) == (outcome == SyncOutcome.REJECTED)


async def test_missing_mail_server_is_only_told_to_the_owner(hub_web: HubWebEnv, make_hub_user: MakeHubUser) -> None:
    now = now_millis()
    async with hub_web.context.session_factory() as session:
        await app_setting_dao.upsert_value(session, SystemSettingKey.SYSTEM_SMTP_HOST, "", now)
        await session.commit()
    page = await overview_text(hub_web.client)
    assert todos_of(page) == [("发件服务器没有配置", "/admin/system")]
    assert "未配置" in panel_of(page, "system")
    admin, _user = await open_as(hub_web, make_hub_user, Role.ADMIN)
    assert "发件服务器" not in main_of(await overview_text(admin))


async def test_system_panel_shows_registration(hub_web: HubWebEnv) -> None:
    for value, text in ((SETTING_TRUE, "开启"), (SETTING_FALSE, "关闭")):
        async with hub_web.context.session_factory() as session:
            await app_setting_dao.upsert_value(session, SystemSettingKey.REGISTRATION_OPEN, value, now_millis())
            await session.commit()
        panel = text_of(panel_of(await overview_text(hub_web.client), "system"))
        assert f"开放注册 {text}" in panel and "发件服务器 已配置" in panel


# ---------- 版本推荐 ----------


async def test_rolling_release_shows_progress(
    hub_web: HubWebEnv, make_hub_user: MakeHubUser, make_node: MakeNode
) -> None:
    now = now_millis()
    started = now - MILLIS_PER_HOUR
    await save(
        hub_web,
        make_release(1, ReleaseState.COMPLETED),
        make_release(2, ReleaseState.ROLLING, rollout_started_at=started),
    )
    users = [await make_hub_user() for _ in range(4)]
    await make_node(users[0], **node_values(2, last_seen_at=now))
    await make_node(users[1], **node_values(1, last_seen_at=now, **offered(2, now)))
    failed = reported(2, UpdateResult.FAILED, now)
    await make_node(users[2], **node_values(1, last_seen_at=now, **{**offered(2, started), **failed}))
    await make_node(users[3], **node_values(1, last_seen_at=now))
    page = await overview_text(hub_web.client)
    assert stats_of(page)["当前推荐版本"] == ["v0.2.0", "1 / 4 台已更新"]
    panel = panel_of(page, "rollout")
    assert '<progress class="overview-progress" value="1" max="4"' in panel
    assert "分批推荐中" in panel and "已更新 1 / 4 台 · 正在更新 1 台 · 失败 1 人" in text_of(panel)
    assert 'href="/admin/releases/2"' in panel


async def test_canary_is_not_yet_the_recommended_version(hub_web: HubWebEnv, make_node: MakeNode) -> None:
    now = now_millis()
    await save(
        hub_web,
        make_release(1, ReleaseState.COMPLETED),
        make_release(2, ReleaseState.CANARY, canary_started_at=now),
    )
    await make_node(hub_web.owner, **node_values(1, auto=False, last_seen_at=now))
    page = await overview_text(hub_web.client)
    assert stats_of(page)["当前推荐版本"] == ["v0.1.0", "1 台已更新"]
    panel = panel_of(page, "rollout")
    assert "v0.2.0" in panel and "灰度中" in panel and "没有可用的灰度服务器" in panel


async def test_completed_release_counts_failures(
    hub_web: HubWebEnv, make_hub_user: MakeHubUser, make_node: MakeNode
) -> None:
    now = now_millis()
    await save(hub_web, make_release(2, ReleaseState.COMPLETED))
    await make_node(hub_web.owner, **node_values(2, last_seen_at=now))
    failed = reported(2, UpdateResult.FAILED, now)
    await make_node(await make_hub_user(), **node_values(1, last_seen_at=now, **failed))
    page = await overview_text(hub_web.client)
    assert stats_of(page)["当前推荐版本"] == ["v0.2.0", "1 台已更新，1 台失败"]
    panel = panel_of(page, "rollout")
    assert "已完成，有失败" in panel and "<progress" not in panel


# ---------- 最近操作 ----------


async def test_recent_actions_are_bounded_newest_first_and_escaped(hub_web: HubWebEnv) -> None:
    now = now_millis()
    logs = [
        AuditLog(
            action=AuditAction.LOGIN_SUCCESS.value,
            actor_name=f"actor_{number}",
            target_name="",
            detail={},
            client_ip="203.0.113.9",
            gmt_create=now + number,
        )
        for number in range(MAX_RECENT_LOGS + 1)
    ]
    logs[-1].target_name = XSS_TEXT
    logs[-2].action = HubAuditAction.RELEASE_DISCOVER.value
    logs[-2].actor_name = ""
    logs[-2].detail = {"version": "v2.5.0", "sequence": 9}
    await save(hub_web, *logs)
    panel = panel_of(await overview_text(hub_web.client), "recent")
    rows = [text_of(row) for row in re.findall(r"<tr>.*?</tr>", panel.split("<tbody>")[1], re.S)]
    assert len(rows) == MAX_RECENT_LOGS
    assert f"actor_{MAX_RECENT_LOGS}" in rows[0] and "登录成功" in rows[0]
    assert "系统 发现新版本 v2.5.0" in rows[1]
    assert "actor_0" not in panel
    assert XSS_TEXT not in panel and "203.0.113.9" not in panel


# ---------- 按角色裁剪 ----------


async def test_staff_sees_only_accounts_and_own_invites(
    hub_web: HubWebEnv, make_hub_user: MakeHubUser, make_node: MakeNode, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = now_millis()
    client, staff = await open_as(hub_web, make_hub_user, Role.STAFF)
    await save(
        hub_web,
        make_release(2, ReleaseState.AVAILABLE),
        invite(hub_web.owner, now),
        invite(hub_web.owner, now),
        invite(staff, now),
        AuditLog(action="login.success", actor_name="secret_actor", detail={}, gmt_create=now),
    )
    await make_node(hub_web.owner, **node_values(1, is_healthy=False, last_seen_at=now))
    set_last_sync(hub_web, SyncOutcome.UNREACHABLE)

    async def refuse(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("没有权限的区块不应该查询")

    monkeypatch.setattr(node_dao, "count_by_status", refuse)
    monkeypatch.setattr(release_dao, "list_by_states", refuse)
    monkeypatch.setattr(hub_web.context.user_admin, "system_overview", refuse)
    monkeypatch.setattr(audit_dao, "list_recent", refuse)
    page = await overview_text(client)
    stats = stats_of(page)
    assert list(stats) == ["用户", "可用邀请码"]
    assert stats["可用邀请码"][0] == "1"
    assert todos_of(page) == []
    main = main_of(page)
    for word in ("服务器", "版本", "secret_actor", "最近操作", "系统状态", "发布页", "/admin/nodes", "/admin/releases"):
        assert word not in main, word


async def test_staff_gets_a_short_list_of_pending_accounts(hub_web: HubWebEnv, make_hub_user: MakeHubUser) -> None:
    for number in range(MAX_PENDING_ACCOUNTS + 1):
        await make_hub_user(
            username=f"waiting_{number}", email=f"waiting{number}@example.com", status=UserStatus.PENDING
        )
    client, _staff = await open_as(hub_web, make_hub_user, Role.STAFF)
    page = main_of(await overview_text(client))
    assert todos_of(page) == [(f"{MAX_PENDING_ACCOUNTS + 1} 个账号等待审核", "/admin/users?status=pending")]
    assert len(set(re.findall(r'href="/admin/users/(\d+)"', page))) == MAX_PENDING_ACCOUNTS
    assert "w***@example.com" in page and "waiting1@example.com" not in page
    assert "<form" not in page
    owner_page = main_of(await overview_text(hub_web.client))
    assert "w***@example.com" not in owner_page


@pytest.mark.parametrize(
    ("role", "hidden"),
    [
        (Role.STAFF, {"servers", "releases", "system", "recent"}),
        (Role.ADMIN, {"pending_accounts"}),
        (Role.OWNER, {"pending_accounts"}),
    ],
)
async def test_service_returns_only_permitted_sections(
    hub_web: HubWebEnv, make_hub_user: MakeHubUser, role: Role, hidden: set[str]
) -> None:
    _client, actor = await open_as(hub_web, make_hub_user, role)
    overview = await service_of(hub_web).load(actor)
    sections = ("invites", "servers", "releases", "system", "recent", "pending_accounts")
    assert {name for name in sections if getattr(overview, name) is None} == hidden
    if overview.system is not None:
        assert (overview.system.is_smtp_ready is None) == (role != Role.OWNER)


@pytest.mark.parametrize(
    ("permission", "section", "kinds"),
    [
        (Permission.USER_APPROVE, None, {TodoKind.USERS_PENDING}),
        (Permission.INVITE_MANAGE, "invites", set()),
        (HubPermission.NODE_VIEW_ALL, "servers", {TodoKind.SERVERS_UNHEALTHY}),
        (HubPermission.RELEASE_VIEW, "releases", {TodoKind.RELEASES_WAITING}),
        (Permission.SYSTEM_SETTINGS, "system", set()),
        (Permission.AUDIT_VIEW, "recent", set()),
    ],
)
async def test_each_section_has_its_own_permission(
    hub_web: HubWebEnv,
    make_hub_user: MakeHubUser,
    make_node: MakeNode,
    monkeypatch: pytest.MonkeyPatch,
    permission: Permission | HubPermission,
    section: str | None,
    kinds: set[TodoKind],
) -> None:
    """逐个拿掉权限点：只少对应的区块与待办，其余不受影响。"""
    await make_hub_user(status=UserStatus.PENDING)
    await make_node(hub_web.owner, **node_values(1, is_healthy=False, last_seen_at=now_millis()))
    await save(hub_web, make_release(2, ReleaseState.AVAILABLE))
    service = service_of(hub_web)
    full = await service.load(hub_web.owner)
    allowed = overview_service.has_hub_permission
    monkeypatch.setattr(
        overview_service, "has_hub_permission", lambda role, asked: asked != permission and allowed(role, asked)
    )
    reduced = await service.load(hub_web.owner)
    assert {item.kind for item in full.todos} - {item.kind for item in reduced.todos} == kinds
    for name in ("invites", "servers", "releases", "system", "recent"):
        assert getattr(full, name) is not None
        assert (getattr(reduced, name) is None) == (name == section), name


async def test_service_checks_the_current_role(hub_web: HubWebEnv, make_hub_user: MakeHubUser) -> None:
    with pytest.raises(AdminForbiddenError):
        await service_of(hub_web).load(await make_hub_user(role=Role.USER))


# ---------- 页面约束 ----------


async def test_overview_is_read_only_and_csp_safe(hub_web: HubWebEnv) -> None:
    await save(hub_web, make_release(2, ReleaseState.ROLLING, rollout_started_at=now_millis()))
    page = await overview_text(hub_web.client)
    assert FORBIDDEN_MARKUP.search(page) is None
    assert "<form" not in main_of(page)
    assert '<link rel="stylesheet" href="/static/css/hub-overview.css">' in page
    assert (await hub_web.client.get("/static/css/hub-overview.css")).status_code == HTTP_OK


async def test_query_count_does_not_grow_with_data(
    hub_web: HubWebEnv, make_hub_user: MakeHubUser, make_node: MakeNode
) -> None:
    statements: list[str] = []

    def remember(_conn, _cursor, statement: str, *_args: object) -> None:
        statements.append(statement)

    await save(hub_web, make_release(2, ReleaseState.ROLLING, rollout_started_at=now_millis()))
    await make_hub_user(status=UserStatus.PENDING)
    engine = hub_web.context.engine.sync_engine
    event.listen(engine, "before_cursor_execute", remember)
    try:
        await overview_text(hub_web.client)
        before = len(statements)
        for _ in range(3):
            await make_node(await make_hub_user(status=UserStatus.PENDING), **node_values(1, last_seen_at=now_millis()))
        statements.clear()
        await overview_text(hub_web.client)
    finally:
        event.remove(engine, "before_cursor_execute", remember)
    assert len(statements) == before <= MAX_QUERIES
    assert not [item for item in statements if "count(" in item.lower() and "audit_log" in item.lower()]
