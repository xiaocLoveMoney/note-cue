"""版本发布页、服务器详情页的运行状态与吊销、系统设置里的灰度设置。权限矩阵在 ``test_admin_permissions``。"""

import re
import secrets

import httpx
import pyotp
import pytest
from sqlalchemy import select

from note_cue.api.security import LoginRateLimiter
from note_cue.clock import now_millis
from note_cue.consts.auth_consts import ADMIN_PAGE_SIZE, Role, outranks
from note_cue.consts.setting_consts import SystemSettingKey
from note_cue.consts.web_consts import LOGIN_MAX_FAILURES
from note_cue.dao import app_setting_dao
from note_cue.model.account_orm import AuditLog
from note_cue_hub.api import admin_reauth
from note_cue_hub.api.render import HUB_TEMPLATE_DIR
from note_cue_hub.consts.auth_consts import HubAuditAction
from note_cue_hub.consts.node_consts import NODE_STALE_MINUTES, UpdateErrorCode, UpdatePolicy, UpdateResult
from note_cue_hub.consts.release_consts import PauseReason, RejectReason, ReleaseState, SyncOutcome
from note_cue_hub.consts.setting_consts import DEFAULT_CANARY_HOURS
from note_cue_hub.dao import node_dao
from note_cue_hub.model.orm import Node, NodeInstallToken, Release
from note_cue_hub.service.release_service import SyncStatus
from note_cue_hub.service.rollout import CanaryHold
from note_cue_release.manifest import parse_manifest
from tests.fakes import TestUser
from tests.hub.conftest import HubWebEnv, MakeHubUser, MakeNode, hub_login
from tests.hub.release_fakes import MINUTE, make_release, node_values, reported
from tests.release.conftest import encode, make_document

HTTP_OK = 200
HTTP_BAD_REQUEST = 400
HTTP_FORBIDDEN = 403
HTTP_NOT_FOUND = 404
HTTP_UNPROCESSABLE = 422
MISSING_SEQUENCE = 999
XSS_TEXT = "<script>alert(1)</script>"
ROLLOUT_REAUTH_FIELDS = 'data-reauth="rollout"'
"""灰度表单里的二次验证输入框；同一页的「发布地址」卡片一直有自己的口令框，不能只看有没有口令框。"""


@pytest.fixture(autouse=True)
def fresh_reauth_limiter(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(admin_reauth, "reauth_limiter", LoginRateLimiter())


async def save(env: HubWebEnv, *rows: object) -> None:
    async with env.context.session_factory() as session:
        session.add_all(rows)
        await session.commit()


async def release_state(env: HubWebEnv, sequence: int) -> str:
    async with env.context.session_factory() as session:
        row = await session.get(Release, sequence)
    assert row is not None
    return row.state


async def reload(env: HubWebEnv, node: Node) -> Node:
    async with env.context.session_factory() as session:
        row = await node_dao.get_by_public_id(session, node.public_id)
    assert row is not None
    return row


def reauth(user: TestUser) -> dict[str, str]:
    code = pyotp.TOTP(user.totp_seed).now() if user.totp_seed else ""
    return {"current_password": user.password, "totp_code": code}


async def post(env: HubWebEnv, path: str, **fields: str) -> httpx.Response:
    """以 owner 提交表单。"""
    return await env.client.post(path, data={"csrf_token": env.csrf, **fields})


def template_module(env: HubWebEnv, name: str):
    templates = env.client._transport.app.state.templates  # noqa: SLF001 -- 取被测应用
    return templates.env.get_template(name).module


# ---------- 版本页 ----------


async def test_list_is_empty_then_paged(hub_web: HubWebEnv) -> None:
    empty = (await hub_web.client.get("/admin/releases")).text
    assert "还没有发现版本" in empty and "启动后还没有检查过" in empty
    await save(hub_web, *(make_release(n) for n in range(1, ADMIN_PAGE_SIZE + 2)))
    first = (await hub_web.client.get("/admin/releases")).text
    assert f"1–{ADMIN_PAGE_SIZE} / 共 {ADMIN_PAGE_SIZE + 1}<" in first
    assert first.index(f"/admin/releases/{ADMIN_PAGE_SIZE + 1}") < first.index(f"/admin/releases/{ADMIN_PAGE_SIZE}")
    second = (await hub_web.client.get("/admin/releases", params={"page": 2})).text
    assert re.findall(r'href="/admin/releases/(\d+)"', second) == ["1"]


async def test_list_shows_the_last_sync(hub_web: HubWebEnv) -> None:
    status = SyncStatus(now_millis(), SyncOutcome.REJECTED, RejectReason.SIGNATURE_INVALID)
    hub_web.context.releases._last_sync = status  # noqa: SLF001 -- 只在内存里，没有别的写入口
    page = (await hub_web.client.get("/admin/releases")).text
    assert "拒绝了发布内容" in page and "签名不对" in page


async def test_notes_are_escaped(hub_web: HubWebEnv) -> None:
    await save(hub_web, make_release(2, notes=f"第一行\n{XSS_TEXT}"))
    page = (await hub_web.client.get("/admin/releases/2")).text
    assert "第一行" in page and XSS_TEXT not in page and "&lt;script&gt;" in page


async def test_canary_without_node_explains_itself(hub_web: HubWebEnv, make_node: MakeNode) -> None:
    now = now_millis()
    async with hub_web.context.session_factory() as session:
        await app_setting_dao.upsert_value(session, SystemSettingKey.INITIAL_OWNER_ID, str(hub_web.owner.id), now)
        await session.commit()
    await save(hub_web, make_release(2, ReleaseState.CANARY, canary_started_at=now))
    await make_node(hub_web.owner, **node_values(1, auto=False, last_seen_at=now))
    page = (await hub_web.client.get("/admin/releases/2")).text
    assert "没有可用的灰度服务器" in page and "直接放行" in page
    await make_node(hub_web.owner, **node_values(1, last_seen_at=now))
    assert "没有可用的灰度服务器" not in (await hub_web.client.get("/admin/releases/2")).text
    await post(hub_web, "/admin/releases/2/approve", **reauth(hub_web.owner))
    assert await release_state(hub_web, 2) == ReleaseState.ROLLING


@pytest.mark.parametrize("path", ["", "/pause", "/approve", "/resume", "/withdraw"])
async def test_missing_release_is_404(hub_web: HubWebEnv, path: str) -> None:
    url = f"/admin/releases/{MISSING_SEQUENCE}{path}"
    response = await (post(hub_web, url, **reauth(hub_web.owner)) if path else hub_web.client.get(url))
    assert response.status_code == HTTP_NOT_FOUND
    assert "版本不存在" in response.text


@pytest.mark.parametrize("path", ["0", "1000001", "x", "2?notice=nope"])
async def test_release_path_is_validated(hub_web: HubWebEnv, path: str) -> None:
    await save(hub_web, make_release(2))
    assert (await hub_web.client.get(f"/admin/releases/{path}")).status_code == HTTP_UNPROCESSABLE


@pytest.mark.parametrize(
    ("state", "owner_actions", "admin_actions"),
    [
        (ReleaseState.AVAILABLE, {"approve", "withdraw"}, set()),
        (ReleaseState.CANARY, {"pause", "approve", "withdraw"}, {"pause"}),
        (ReleaseState.ROLLING, {"pause", "withdraw"}, {"pause"}),
        (ReleaseState.PAUSED, {"resume", "withdraw"}, set()),
        (ReleaseState.COMPLETED, {"withdraw"}, set()),
        (ReleaseState.WITHDRAWN, set(), set()),
        (ReleaseState.SUPERSEDED, set(), set()),
    ],
)
async def test_buttons_match_state_and_role(
    hub_web: HubWebEnv,
    make_hub_user: MakeHubUser,
    state: ReleaseState,
    owner_actions: set[str],
    admin_actions: set[str],
) -> None:
    await save(hub_web, make_release(2, state))
    admin_client = hub_web.open_client()
    await hub_login(admin_client, await make_hub_user(role=Role.ADMIN))
    for client, expected in ((hub_web.client, owner_actions), (admin_client, admin_actions)):
        page = (await client.get("/admin/releases/2")).text
        assert set(re.findall(r'action="/admin/releases/2/([a-z]+)"', page)) == expected


async def test_resume_warns_that_past_failures_stop_counting(hub_web: HubWebEnv) -> None:
    await save(hub_web, make_release(2, ReleaseState.PAUSED))
    assert "恢复后之前的失败不再计入，版本本身有问题请点撤回" in (await hub_web.client.get("/admin/releases/2")).text


async def test_completed_release_shows_successes_and_failures(hub_web: HubWebEnv, make_node: MakeNode) -> None:
    now = now_millis()
    await save(hub_web, make_release(2), make_release(3), make_release(4, ReleaseState.ROLLING, rollout_started_at=now))
    clean = (await hub_web.client.get("/admin/releases")).text
    assert clean.count("成功 0 台，失败 0 台") == 2 and "已完成，有失败" not in clean

    await make_node(hub_web.owner, **node_values(2))
    await make_node(hub_web.owner, **node_values(3, auto=False))
    for result in (UpdateResult.FAILED, UpdateResult.ROLLED_BACK):
        await make_node(hub_web.owner, **{**node_values(1), **reported(3, result, now)})
    # 失败后重试成功的只算成功；已吊销的不算
    await make_node(hub_web.owner, **{**node_values(3), **reported(3, UpdateResult.SUCCEEDED, now)})
    await make_node(hub_web.owner, **{**node_values(1), **reported(3, UpdateResult.FAILED, now), "token_hash": None})

    listing = (await hub_web.client.get("/admin/releases")).text
    assert "成功 3 台，失败 0 台" in listing and "成功 2 台，失败 2 台" in listing
    assert listing.count("已完成，有失败") == 1
    detail = (await hub_web.client.get("/admin/releases/3")).text
    assert "已完成，有失败" in detail
    assert re.findall(r'<dt>(成功|失败)</dt><dd class="numeric">(\d+) 台', detail) == [("成功", "2"), ("失败", "2")]
    assert "已完成，有失败" not in (await hub_web.client.get("/admin/releases/2")).text
    assert "更新结果" not in (await hub_web.client.get("/admin/releases/4")).text


async def test_conflict_and_failed_reauth_change_nothing(hub_web: HubWebEnv) -> None:
    await save(hub_web, make_release(2, ReleaseState.PAUSED))
    paused = await post(hub_web, "/admin/releases/2/pause")
    assert paused.headers["location"] == "/admin/releases/2?notice=release_conflict"
    wrong = await post(hub_web, "/admin/releases/2/resume", current_password=secrets.token_hex(4))
    assert wrong.headers["location"].endswith("notice=reauth_failed")
    assert await release_state(hub_web, 2) == ReleaseState.PAUSED
    assert "验证没通过" in (await hub_web.client.get(wrong.headers["location"])).text


async def test_reauth_lock_is_shared_between_pages(
    hub_web: HubWebEnv, make_hub_user: MakeHubUser, make_node: MakeNode
) -> None:
    await save(hub_web, make_release(2, ReleaseState.PAUSED))
    user = await make_hub_user()
    node = await make_node(user)
    for _ in range(LOGIN_MAX_FAILURES):
        await post(hub_web, f"/admin/users/{user.id}/delete", current_password=secrets.token_hex(4))
    for path in ("/admin/releases/2/resume", f"/admin/nodes/{node.public_id}/revoke"):
        response = await post(hub_web, path, **reauth(hub_web.owner))
        assert response.headers["location"].endswith("notice=reauth_locked"), path
    assert (await reload(hub_web, node)).token_hash == node.token_hash


def test_every_release_label_exists(hub_web: HubWebEnv) -> None:
    labels = template_module(hub_web, "admin/releases_labels.html")
    for mapping, enum in (
        (labels.STATES, ReleaseState),
        (labels.PAUSE_REASONS, PauseReason),
        (labels.SYNC_OUTCOMES, SyncOutcome),
        (labels.REJECT_REASONS, RejectReason),
        (labels.HOLDS, CanaryHold),
    ):
        assert set(mapping) == {item.value for item in enum}
    admin = template_module(hub_web, "admin/_admin.html")
    assert set(admin.UPDATE_ERRORS) == {item.value for item in UpdateErrorCode}
    assert set(admin.UPDATE_RESULTS) == {item.value for item in UpdateResult}
    assert set(admin.UPDATE_POLICIES) == {item.value for item in UpdatePolicy}


def test_release_templates_never_bypass_escaping() -> None:
    for path in (HUB_TEMPLATE_DIR / "admin").glob("releases*.html"):
        source = path.read_text(encoding="utf-8")
        assert re.search(r"\|\s*safe|innerHTML|autoescape", source) is None, path.name


# ---------- 发布到推荐 ----------


async def test_discovered_release_reaches_a_node(hub_web: HubWebEnv, make_node: MakeNode) -> None:
    """从同步、放行到上报取得推荐，走一遍真实的服务。"""
    service = hub_web.context.releases
    document = {**make_document(), "min_sequence": 0}
    service._load_latest = lambda _base_url: parse_manifest(encode(document))  # noqa: SLF001 -- 换掉取发布页的函数
    await service.sync()
    sequence = document["sequence"]
    node = await make_node(hub_web.owner, **node_values(1, last_seen_at=now_millis()))

    async def recommended() -> int | None:
        async with hub_web.context.session_factory() as session:
            row = await node_dao.get_by_public_id(session, node.public_id)
            assert row is not None
            best = await service.recommend_for(session, row, now_millis())
            await session.commit()
        return best.sequence if best is not None else None

    assert await recommended() is None
    await post(hub_web, f"/admin/releases/{sequence}/approve", **reauth(hub_web.owner))
    assert await recommended() == sequence
    await post(hub_web, f"/admin/releases/{sequence}/pause")
    assert await recommended() is None


# ---------- 服务器状态与吊销 ----------


async def test_node_pages_show_reported_state(
    hub_web: HubWebEnv, make_hub_user: MakeHubUser, make_node: MakeNode
) -> None:
    user = await make_hub_user()
    now = now_millis()
    healthy = await make_node(user, **node_values(3, last_seen_at=now, slots_used=1, slots_total=3))
    failure = {**reported(4, UpdateResult.ROLLED_BACK, now), "last_update_error": UpdateErrorCode.HEALTH_FAILED.value}
    sick = await make_node(user, **{**node_values(3, last_seen_at=now, is_healthy=False), **failure})
    stale = await make_node(user, **node_values(3, last_seen_at=now - (NODE_STALE_MINUTES + 1) * MINUTE))
    fresh = await make_node(user)
    pages = {
        node.id: (await hub_web.client.get(f"/admin/nodes/{node.public_id}")).text
        for node in (healthy, sick, stale, fresh)
    }
    assert "正常" in pages[healthy.id] and "v0.3.0" in pages[healthy.id] and "1 / 3" in pages[healthy.id]
    assert "不正常" in pages[sick.id]
    assert "失败，已恢复原版本" in pages[sick.id] and "新版本启动后不正常" in pages[sick.id]
    assert "很久没有消息" in pages[stale.id] and "下面是最后一次的内容" in pages[stale.id]
    assert "还没装好" in pages[fresh.id] and "还没有更新过" in pages[fresh.id]
    listing = (await hub_web.client.get("/admin/nodes")).text
    for text in ("不正常", "很久没有消息", "还没装好", "v0.3.0", "自动"):
        assert text in listing


def status_badges(page: str) -> set[str]:
    """页面上服务器状态的徽章文案：``hub.status`` 的（带图标）与普通徽章都算，两种说法不一致时能看出来。"""
    words = "正常|不正常|很久没有消息|还没装好|已断开|已登记|未登记|还没有上报"
    icon = r'<svg class="icon [^>]*>(?:(?!</svg>).)*</svg>'
    badge = rf'<span class="pk-badge(?: hub-status)?" data-variant="[a-z]+">(?:{icon})?({words})</span>'
    return set(re.findall(badge, page))


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        ({"registered_at": None}, "还没装好"),
        ({"registered_at": 1}, "还没装好"),
        ({"last_seen_at": 1}, "还没装好"),
        ({"version": "v0.3.0", "last_seen_at": 1, "is_healthy": True}, "很久没有消息"),
        ({"version": "v0.3.0", "is_healthy": True, "is_recent": True}, "正常"),
        ({"version": "v0.3.0", "is_healthy": True, "is_recent": True, "registered_at": None}, "正常"),
        ({"version": "v0.3.0", "is_healthy": False, "is_recent": True}, "不正常"),
        ({"version": "v0.3.0", "is_healthy": True, "is_recent": True, "revoked_at": 1}, "已断开"),
    ],
)
async def test_owner_and_manager_see_the_same_status(
    hub_web: HubWebEnv, make_node: MakeNode, values: dict[str, object], expected: str
) -> None:
    fields = {key: value for key, value in values.items() if key != "is_recent"}
    if values.get("is_recent"):
        fields["last_seen_at"] = now_millis()
    node = await make_node(hub_web.owner, **fields)
    for path in ("/nodes", f"/nodes/{node.public_id}", "/admin/nodes", f"/admin/nodes/{node.public_id}"):
        assert status_badges((await hub_web.client.get(path)).text) == {expected}, path


async def test_revoke_removes_both_tokens_and_is_audited(
    hub_web: HubWebEnv, make_hub_user: MakeHubUser, make_node: MakeNode
) -> None:
    user = await make_hub_user()
    node, other = await make_node(user), await make_node(user)
    now = now_millis()
    pending = {"token_hash": secrets.token_hex(), "expires_at": now + MINUTE, "gmt_create": now}
    await save(hub_web, NodeInstallToken(node_id=node.id, **pending))
    path = f"/admin/nodes/{node.public_id}"
    response = await post(hub_web, f"{path}/revoke", **reauth(hub_web.owner))
    assert response.headers["location"] == f"{path}?notice=node_revoked"
    row = await reload(hub_web, node)
    assert row.token_hash is None and row.revoked_at is not None
    assert (await reload(hub_web, other)).token_hash == other.token_hash
    async with hub_web.context.session_factory() as session:
        assert (await session.scalars(select(NodeInstallToken))).all() == []
        action = HubAuditAction.NODE_REVOKE.value
        logs = (await session.scalars(select(AuditLog).where(AuditLog.action == action))).all()
    assert [(log.actor_id, log.target_user_id, log.detail) for log in logs] == [
        (hub_web.owner.id, user.id, {"node": node.public_id})
    ]
    assert "已断开" in (await hub_web.client.get(path)).text


async def test_revoking_twice_keeps_the_first_time(hub_web: HubWebEnv, make_node: MakeNode) -> None:
    node = await make_node(hub_web.owner, token_hash=None, revoked_at=1)
    response = await post(hub_web, f"/admin/nodes/{node.public_id}/revoke", **reauth(hub_web.owner))
    assert response.headers["location"].endswith("notice=node_conflict")
    assert (await reload(hub_web, node)).revoked_at == 1


@pytest.mark.parametrize("owner_role", list(Role))
@pytest.mark.parametrize("actor_role", [Role.ADMIN, Role.OWNER])
async def test_revoke_needs_a_strictly_higher_rank(
    hub_web: HubWebEnv, make_hub_user: MakeHubUser, make_node: MakeNode, actor_role: Role, owner_role: Role
) -> None:
    client, csrf, actor = hub_web.client, hub_web.csrf, hub_web.owner
    if actor_role != Role.OWNER:
        actor = await make_hub_user(role=actor_role)
        client = hub_web.open_client()
        csrf = await hub_login(client, actor)
    target = hub_web.owner if owner_role == Role.OWNER else await make_hub_user(role=owner_role)
    node = await make_node(target)
    path = f"/admin/nodes/{node.public_id}"
    is_allowed = target.id == actor.id or outranks(actor_role, owner_role)
    assert (f'action="{path}/revoke"' in (await client.get(path)).text) == is_allowed
    response = await client.post(f"{path}/revoke", data={"csrf_token": csrf, **reauth(actor)})
    assert (response.status_code == HTTP_FORBIDDEN) == (not is_allowed)
    assert ((await reload(hub_web, node)).token_hash is None) == is_allowed


async def test_revoke_unknown_or_unverified(
    hub_web: HubWebEnv, make_hub_user: MakeHubUser, make_node: MakeNode
) -> None:
    missing = await post(hub_web, f"/admin/nodes/{secrets.token_hex(16)}/revoke", **reauth(hub_web.owner))
    assert missing.status_code == HTTP_NOT_FOUND
    node = await make_node(await make_hub_user())
    response = await post(hub_web, f"/admin/nodes/{node.public_id}/revoke")
    assert response.headers["location"].endswith("notice=reauth_failed")
    assert (await reload(hub_web, node)).token_hash == node.token_hash


# ---------- 灰度设置 ----------


async def test_rollout_settings_form(hub_web: HubWebEnv, make_hub_user: MakeHubUser) -> None:
    fields = {"rollout_enabled": "on", "canary_hours": "48"}
    saved = await post(hub_web, "/admin/system/rollout", **fields, **reauth(hub_web.owner))
    assert saved.headers["location"] == "/admin/system?notice=saved"
    page = (await hub_web.client.get("/admin/system")).text
    assert re.search(r'name="rollout_enabled" checked', page) and 'value="48"' in page
    for hours in ("", "0", "337", "-1", "1.5", "abc"):
        response = await post(hub_web, "/admin/system/rollout", canary_hours=hours)
        assert response.status_code == HTTP_BAD_REQUEST, hours
        assert 'id="canary_hours-error"' in response.text and f'value="{hours}"' in response.text
    assert "开启，观察 48 小时" in (await hub_web.client.get("/admin/releases")).text
    admin_client = hub_web.open_client()
    await hub_login(admin_client, await make_hub_user(role=Role.ADMIN))
    admin_page = await admin_client.get("/admin/system")
    assert admin_page.status_code == HTTP_OK and "/admin/system/rollout" not in admin_page.text


async def rollout_settings(env: HubWebEnv) -> tuple[bool, int]:
    settings = await env.context.releases.settings_for(env.owner)
    assert settings is not None
    return settings.is_enabled, settings.canary_hours


async def test_faster_rollout_needs_reauth(hub_web: HubWebEnv) -> None:
    """打开自动灰度、缩短观察时间等于提前放行；关闭与加长不问口令，正在锁定也能做。"""
    path = "/admin/system/rollout"
    assert await rollout_settings(hub_web) == (False, DEFAULT_CANARY_HOURS)
    assert ROLLOUT_REAUTH_FIELDS not in (await hub_web.client.get("/admin/system")).text
    longer = str(DEFAULT_CANARY_HOURS + 1)
    assert (await post(hub_web, path, canary_hours=longer)).headers["location"].endswith("notice=saved")

    faster = ({"rollout_enabled": "on", "canary_hours": longer}, {"canary_hours": str(DEFAULT_CANARY_HOURS)})
    for fields in faster:
        asked = await post(hub_web, path, **fields)
        assert asked.status_code == HTTP_BAD_REQUEST and "请再输入一次当前口令" in asked.text
        assert ROLLOUT_REAUTH_FIELDS in asked.text and f'value="{fields["canary_hours"]}"' in asked.text
        assert bool(re.search(r'name="rollout_enabled" checked', asked.text)) == ("rollout_enabled" in fields)
        wrong_code = secrets.token_hex(4)
        wrong = await post(hub_web, path, **fields, current_password=wrong_code)
        assert wrong.status_code == HTTP_BAD_REQUEST and "当前口令或验证码不正确" in wrong.text
        assert wrong_code not in wrong.text
        assert await rollout_settings(hub_web) == (False, DEFAULT_CANARY_HOURS + 1)

    saved = await post(hub_web, path, **faster[0], **reauth(hub_web.owner))
    assert saved.headers["location"].endswith("notice=saved")
    assert await rollout_settings(hub_web) == (True, DEFAULT_CANARY_HOURS + 1)
    for _ in range(LOGIN_MAX_FAILURES):
        await post(hub_web, path, **faster[1], current_password=secrets.token_hex(4))
    locked = await post(hub_web, path, rollout_enabled="on", canary_hours="1", **reauth(hub_web.owner))
    assert locked.status_code == HTTP_BAD_REQUEST and "验证失败次数过多" in locked.text
    assert (await post(hub_web, path, canary_hours=longer)).headers["location"].endswith("notice=saved")
    assert await rollout_settings(hub_web) == (False, DEFAULT_CANARY_HOURS + 1)


async def test_asking_for_a_password_is_not_a_failure(hub_web: HubWebEnv) -> None:
    fields = {"rollout_enabled": "on", "canary_hours": str(DEFAULT_CANARY_HOURS)}
    for _ in range(LOGIN_MAX_FAILURES + 1):
        assert (await post(hub_web, "/admin/system/rollout", **fields)).status_code == HTTP_BAD_REQUEST
    saved = await post(hub_web, "/admin/system/rollout", **fields, **reauth(hub_web.owner))
    assert saved.headers["location"].endswith("notice=saved")
