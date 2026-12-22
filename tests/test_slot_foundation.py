"""槽位地基：DAO 的条件更新与排队、清单同步、运行时登记处、不活跃策略设置、QQ 路由没有运行时的行为。"""

import asyncio
import json
import logging
import secrets
from dataclasses import replace

import httpx
import pytest
from sqlalchemy import delete, select, update

from note_cue.api.app import create_app
from note_cue.app_context import build_context
from note_cue.clock import now_millis
from note_cue.consts.auth_consts import AuditAction, Role, UserStatus
from note_cue.consts.notify_consts import NotifyKind
from note_cue.consts.setting_consts import SystemSettingKey
from note_cue.consts.slot_consts import (
    DEFAULT_SLOT_IDLE_DAYS,
    DEFAULT_SLOT_RECLAIM_DAYS,
    LEGACY_SLOT_ID,
    MAX_SLOT_DAYS,
    MIN_SLOT_IDLE_DAYS,
    SidecarMode,
    SidecarState,
    SlotFault,
    SlotState,
    SlotStep,
)
from note_cue.dao import app_setting_dao, qq_slot_dao
from note_cue.manager.egress_sidecar import SidecarStatus
from note_cue.manager.notifier import NotifyError, NotifyMessage, QQPrivateNotifier
from note_cue.manager.slot_manifest import legacy_slot_spec
from note_cue.model.orm import AppSetting, AppUser, AuditLog, QqSlot
from note_cue.service.errors import InvalidInputError
from note_cue.service.tenant_runtime import NoRuntimeError, RuntimeConfigError
from tests.conftest import TEST_BASE_URL
from tests.fakes import ScriptedCompleter, login_as, make_settings
from tests.fakes_llbot import bind_legacy_slot, runtime_of, start_runtime_of

NOW = 1_800_000_000_000


async def _slot(context, slot_id: int) -> QqSlot:
    async with context.session_factory() as session:
        return await qq_slot_dao.get_slot(session, slot_id)


async def _run(context, func, *args, **kwargs):
    """执行一个 DAO 函数并提交。"""
    async with context.session_factory() as session:
        result = await func(session, *args, **kwargs)
        await session.commit()
        return result


# ---------- DAO ----------


async def test_free_slot_is_claimed_by_one_user_only(slot_env, make_user) -> None:
    context = await slot_env(2).open_context()
    users = [await make_user(username=f"user{index}") for index in range(4)]
    results = await asyncio.gather(*(_run(context, qq_slot_dao.claim_free, 1, user.id, NOW) for user in users))
    assert sum(results) == 1
    winner = users[results.index(True)]
    slot = await _slot(context, 1)
    assert (slot.user_id, slot.state, slot.assigned_at) == (winner.id, SlotState.PROVISIONING, NOW)
    # 一个用户最多一个槽位；0 号与带异常的不分配
    assert not await _run(context, qq_slot_dao.claim_free, 2, winner.id, NOW)
    loser = users[results.index(False)]
    assert not await _run(context, qq_slot_dao.claim_free, LEGACY_SLOT_ID, loser.id, NOW)
    await _run(context, qq_slot_dao.set_fault, 2, SlotFault.RECLAIM_FAILED, SlotStep.WIPE_FILES, NOW)
    assert not await _run(context, qq_slot_dao.claim_free, 2, loser.id, NOW)
    assert await _run(context, qq_slot_dao.clear_fault, 2, NOW)
    assert not await _run(context, qq_slot_dao.clear_fault, 2, NOW)
    assert await _run(context, qq_slot_dao.claim_free, 2, loser.id, NOW)


async def test_transition_and_reset_after_reclaim(slot_env, make_user) -> None:
    context = await slot_env(1).open_context()
    user, other = await make_user(username="first"), await make_user(username="other")
    await _run(context, qq_slot_dao.claim_free, 1, user.id, NOW)
    change = {"from_states": {SlotState.PROVISIONING}, "to_state": SlotState.ASSIGNED, "now": NOW}
    assert not await _run(context, qq_slot_dao.transition, 1, user_id=other.id, **change)
    assert await _run(context, qq_slot_dao.transition, 1, user_id=user.id, **change)
    assert not await _run(context, qq_slot_dao.transition, 1, **change)

    await _run(context, qq_slot_dao.set_onebot_token, 1, "cipher", NOW)
    await _run(context, qq_slot_dao.touch_online, [1], NOW)
    await _run(context, qq_slot_dao.set_suspended, 1, NOW)
    await _run(context, qq_slot_dao.set_reclaim_warned, 1, NOW)
    await _run(context, qq_slot_dao.set_proxy_sync_pending, 1, True, NOW)
    await _run(context, qq_slot_dao.save_generated_webui_password, 1, "password-cipher", NOW)
    async with context.session_factory() as session:
        assert [slot.id for slot in await qq_slot_dao.list_sync_pending(session)] == [1]
    assert not await _run(context, qq_slot_dao.reset_after_reclaim, 1, NOW)
    reclaim = {"from_states": {SlotState.ASSIGNED}, "to_state": SlotState.RECLAIMING, "now": NOW}
    assert await _run(context, qq_slot_dao.transition, 1, **reclaim)
    assert await _run(context, qq_slot_dao.reset_after_reclaim, 1, NOW)
    slot = await _slot(context, 1)
    assert slot.state == SlotState.FREE and slot.user_id is None and slot.onebot_token_cipher is None
    assert (slot.assigned_at, slot.suspended_at, slot.reclaim_warned_at, slot.qq_last_online_at) == (None,) * 4
    assert not slot.is_proxy_sync_pending
    # WebUI 口令属于槽位，换人也不丢
    assert slot.webui_password_cipher == "password-cipher"


async def test_queue_order_and_position(slot_env, make_user) -> None:
    context = await slot_env(1).open_context()
    first, second, disabled = [await make_user(username=name) for name in ("first", "second", "disabled")]
    assert await _run(context, qq_slot_dao.enqueue_request, second.id, NOW)
    assert await _run(context, qq_slot_dao.enqueue_request, first.id, NOW)
    assert await _run(context, qq_slot_dao.enqueue_request, disabled.id, NOW - 1)
    assert not await _run(context, qq_slot_dao.enqueue_request, first.id, NOW + 1)
    async with context.session_factory() as session:
        await session.execute(update(AppUser).where(AppUser.id == disabled.id).values(status=UserStatus.DISABLED))
        await session.commit()
        # 同一时刻按用户 id；停用的账号占着位置，但不会被分配
        assert [await qq_slot_dao.queue_position(session, user.id) for user in (disabled, first, second)] == [1, 2, 3]
        assert await qq_slot_dao.next_requests(session, 10) == [first.id, second.id]
        assert [row.username for row in await qq_slot_dao.list_queue(session, 2)] == ["disabled", "first"]
        assert await qq_slot_dao.queue_length(session) == 3
    assert await _run(context, qq_slot_dao.delete_request, disabled.id)
    assert not await _run(context, qq_slot_dao.delete_request, disabled.id)
    async with context.session_factory() as session:
        assert await qq_slot_dao.queue_position(session, second.id) == 2
        assert await qq_slot_dao.queue_position(session, disabled.id) is None


async def test_slot_meta_and_runnable(slot_env, make_user, make_slot_user) -> None:
    context = await slot_env(3).open_context()
    active = await make_slot_user(context, 1, username="active")
    disabled = await make_slot_user(context, 2, username="disabled", status=UserStatus.DISABLED)
    faulty = await make_slot_user(context, 3, username="faulty")
    without = await make_user(username="without")
    await _run(context, qq_slot_dao.set_fault, 3, SlotFault.EGRESS_REMOVED, None, NOW)
    async with context.session_factory() as session:
        assert [(slot.id, user_id) for slot, user_id in await qq_slot_dao.list_runnable(session)] == [(1, active.id)]
        assert await qq_slot_dao.list_runnable(session, disabled.id) == []
        meta = await qq_slot_dao.list_slot_meta(session, [active.id, faulty.id, without.id])
        assert await qq_slot_dao.list_slot_meta(session, []) == {}
    assert meta.keys() == {active.id, faulty.id}
    assert [row.fault for row in meta[faulty.id]] == [SlotFault.EGRESS_REMOVED]
    assert [row.slot_id for row in meta[active.id]] == [1]


# ---------- 清单同步 ----------


async def test_sync_manifest_rules(slot_env, make_slot_user, owner_user) -> None:
    env = slot_env(4)
    context = await env.open_context()
    legacy = legacy_slot_spec(context.settings)
    occupant = await make_slot_user(context, 1, username="occupant")
    await _run(context, qq_slot_dao.set_fault, 3, SlotFault.RECLAIM_FAILED, SlotStep.WIPE_FILES, NOW)
    reclaiming = {"from_states": {SlotState.FREE}, "to_state": SlotState.RECLAIMING, "now": NOW}
    await _run(context, qq_slot_dao.transition, 4, **reclaiming)

    report = await context.slots.sync_manifest([legacy])
    # 有人占用的与正在处理的标异常，空闲的与带异常的无主槽位删除，0 号不动
    assert report.missing == (1, 4) and report.removed == (2, 3) and report.updated == (LEGACY_SLOT_ID,)
    assert (await _slot(context, 1)).fault == SlotFault.MANIFEST_MISSING
    assert (await _slot(context, 1)).user_id == occupant.id
    assert await _slot(context, 2) is None
    # 再同步一次不重复写审计
    await context.slots.sync_manifest([legacy])
    async with context.session_factory() as session:
        logs = list(await session.scalars(select(AuditLog).where(AuditLog.action == AuditAction.SLOT_FAULT)))
    assert [log.target_user_id for log in logs] == [occupant.id, None]
    assert logs[0].actor_id is None and logs[0].detail == {"slot_id": 1, "fault": SlotFault.MANIFEST_MISSING}

    moved = replace(env.specs[0], webui_url="http://slot1-llbot:4000")
    report = await context.slots.sync_manifest([legacy, moved, env.specs[1]])
    assert report.recovered == (1,) and report.added == (2,)
    slot = await _slot(context, 1)
    assert slot.fault is None and slot.webui_url == "http://slot1-llbot:4000" and slot.state == SlotState.ASSIGNED


async def test_losing_sidecar_faults_only_users_with_proxy(slot_env, make_slot_user) -> None:
    env = slot_env(2)
    context = await env.open_context()
    proxied = await make_slot_user(context, 1, username="proxied")
    await make_slot_user(context, 2, username="direct")
    # 用公网字面地址，保存时只做网段校验，不解析域名
    await context.user_settings.update_proxy(proxied.id, "socks5://9.9.9.9:1080")
    specs = [replace(spec, egress_dir=None) for spec in env.specs]
    report = await context.slots.sync_manifest([legacy_slot_spec(context.settings), *specs])
    assert report.egress_removed == (1,)
    assert (await _slot(context, 1)).fault == SlotFault.EGRESS_REMOVED
    assert (await _slot(context, 2)).fault is None and not (await _slot(context, 2)).has_egress


async def test_legacy_slot_is_inserted_once_and_never_rebound(slot_env, owner_user, make_user) -> None:
    env = slot_env(0)
    context = await env.open_context()
    legacy = legacy_slot_spec(context.settings)

    async def reset_row() -> None:
        async with context.session_factory() as session:
            await session.delete(await session.get(QqSlot, LEGACY_SLOT_ID))
            await session.commit()

    # 没有记下初始 owner：停用，不猜给谁
    async with context.session_factory() as session:
        await session.execute(delete(AppSetting).where(AppSetting.key == SystemSettingKey.INITIAL_OWNER_ID))
        await session.commit()
    await reset_row()
    assert (await context.slots.sync_manifest([legacy])).added == (LEGACY_SLOT_ID,)
    assert (await _slot(context, LEGACY_SLOT_ID)).state == SlotState.DISABLED
    # 记下之后，已有的行也不会被重新绑定；只有行不存在时才按初始 owner 绑
    await _run(context, app_setting_dao.upsert_value, SystemSettingKey.INITIAL_OWNER_ID, str(owner_user.id), NOW)
    await context.slots.sync_manifest([legacy])
    assert (await _slot(context, LEGACY_SLOT_ID)).user_id is None
    await reset_row()
    await context.slots.sync_manifest([legacy])
    slot = await _slot(context, LEGACY_SLOT_ID)
    assert (slot.user_id, slot.state) == (owner_user.id, SlotState.ASSIGNED)
    assert slot.webui_url == context.settings.llbot_webui_url and not slot.is_reclaimable


# ---------- 运行时登记处 ----------


async def test_runtimes_are_bound_to_their_slots(slot_env, make_slot_user, network_guard) -> None:
    env = slot_env(2)
    context = await env.open_context()
    first = await make_slot_user(context, 1, username="first")
    second = await make_slot_user(context, 2, username="second")
    assert await context.tenants.start_all() == 2
    runtime = context.tenants.require(first.id)
    assert runtime.ingest.user_id == first.id and runtime.slot_id == 1
    await runtime.qq_login.submit_auth_token(secrets.token_hex(8), False)
    assert env.llbot[1].auth_token and not env.llbot[2].requests and not env.llbot[0].requests
    assert not context.tenants.is_online(first.id) and context.tenants.online_user_ids() == frozenset()
    assert await context.tenants.record_presence() == 0

    restarted = await start_runtime_of(context, first.id)
    assert restarted is not runtime and runtime_of(context, first.id) is restarted
    await context.tenants.stop_user(second.id)
    with pytest.raises(NoRuntimeError):
        context.tenants.require(second.id)
    await context.tenants.aclose()
    assert runtime_of(context, first.id) is None and await start_runtime_of(context, first.id) is None
    assert network_guard.blocked == []


async def test_one_broken_runtime_does_not_stop_others(slot_env, make_slot_user, caplog) -> None:
    context = await slot_env(2).open_context()
    broken = await make_slot_user(context, 1, username="broken")
    healthy = await make_slot_user(context, 2, username="healthy")
    await _run(context, qq_slot_dao.set_onebot_token, 1, "not-a-cipher", NOW)
    assert await context.tenants.start_all() == 1
    assert runtime_of(context, broken.id) is None and runtime_of(context, healthy.id) is not None
    with pytest.raises(RuntimeConfigError):
        await start_runtime_of(context, broken.id)

    await _run(context, qq_slot_dao.set_onebot_token, 1, context.secret_box.encrypt(secrets.token_hex(8)), NOW)
    await start_runtime_of(context, broken.id)
    seen = []

    async def job(runtime) -> None:
        if runtime.user_id == broken.id:
            raise RuntimeError("boom")
        seen.append(runtime.user_id)

    with caplog.at_level(logging.ERROR):
        await context.tenants.for_each_running(job, job_name="probe")
    assert seen == [healthy.id] and f"job=probe, user_id={broken.id}" in caplog.text


async def test_private_message_without_runtime_is_a_push_failure(slot_env, owner_user) -> None:
    context = await slot_env(0).open_context(operator_id=owner_user.id)

    async def send(qq_user_id: int, text: str) -> None:
        await context.tenants.send_private_message(owner_user.id, qq_user_id, text)

    message = NotifyMessage(user_id=owner_user.id, title="标题", body="正文", kind=NotifyKind.IMMEDIATE)
    with pytest.raises(NotifyError):
        await QQPrivateNotifier(send, 10001, owner_user.id).send(message)


# ---------- 路由：没有运行时 ----------


async def test_operator_without_running_slot(tmp_path, database_url, session_factory, owner_user) -> None:
    settings = make_settings(tmp_path, database_url=database_url)
    context = build_context(settings, completer=ScriptedCompleter(["{}"]), notifiers=[], operator_id=owner_user.id)
    transport = httpx.ASGITransport(app=create_app(context))
    try:
        async with httpx.AsyncClient(transport=transport, base_url=TEST_BASE_URL) as client:
            csrf = await login_as(client, owner_user)
            assert 'data-slot-panel="apply"' in (await client.get("/qq")).text
            assert (await client.get("/qq/status")).status_code == 409
            response = await client.post("/qq/logout", data={"csrf_token": csrf})
            assert response.status_code == 303
            assert response.headers["location"] == "/qq?slot_notice=no_runtime"
            assert (await client.get("/healthz")).json() == {"status": "ok", "onebot_connected": False}
            await bind_legacy_slot(context, owner_user.id)
            assert (await client.get("/qq/status")).json() == {"stage": "unreachable"}
    finally:
        await context.close()


async def test_slot_user_only_operates_own_slot(slot_env, make_slot_user) -> None:
    """有槽位的普通用户能用 ``/qq``，请求只到自己的 LLBot；别人的槽位与 0 号都收不到，0 号的口令路由不存在。"""
    env = slot_env(2)
    context = await env.open_context()
    user = await make_slot_user(context, 1, username="plain", role=Role.USER, start=True)
    other = await make_slot_user(context, 2, username="other", role=Role.USER, start=True)
    other_slot = await _slot(context, 2)
    transport = httpx.ASGITransport(app=create_app(context))
    async with httpx.AsyncClient(transport=transport, base_url=TEST_BASE_URL) as client:
        csrf = await login_as(client, user)
        assert "data-current-step" in (await client.get("/qq")).text
        assert (await client.get("/qq/status")).status_code == 200
        assert (await client.post("/qq/logout", data={"csrf_token": csrf})).status_code == 303
        for path in ("/qq/password", "/qq/password/clear"):
            assert (await client.post(path, data={"csrf_token": csrf})).status_code == 404, path
    assert env.llbot[1].requests
    assert env.llbot[2].requests == [] and env.llbot[LEGACY_SLOT_ID].requests == []
    current = await _slot(context, 2)
    assert current.user_id == other.id and current.gmt_modified == other_slot.gmt_modified


# ---------- 不活跃策略 ----------


async def test_slot_policy_defaults_bounds_and_clamp(web, caplog) -> None:
    service = web.context.system_settings
    policy = await service.get_slot_policy()
    assert (policy.idle_days, policy.reclaim_days) == (DEFAULT_SLOT_IDLE_DAYS, DEFAULT_SLOT_RECLAIM_DAYS)
    for idle_days, reclaim_days in ((0, 0), (MIN_SLOT_IDLE_DAYS, 1), (MAX_SLOT_DAYS, MAX_SLOT_DAYS)):
        await service.set_slot_policy(idle_days, reclaim_days)
        policy = await service.get_slot_policy()
        assert (policy.idle_days, policy.reclaim_days) == (idle_days, reclaim_days)
    for idle_days, reclaim_days in ((1, 0), (MIN_SLOT_IDLE_DAYS - 1, 0), (MAX_SLOT_DAYS + 1, 0), (0, -1), (-1, 0)):
        with pytest.raises(InvalidInputError):
            await service.set_slot_policy(idle_days, reclaim_days)
    await _run(web.context, app_setting_dao.upsert_value, SystemSettingKey.SLOT_IDLE_DAYS, "1", NOW)
    with caplog.at_level(logging.WARNING):
        assert (await service.get_slot_policy()).idle_days == MIN_SLOT_IDLE_DAYS
    assert "out of range" in caplog.text


# ---------- 边车：数据类与假边车 ----------


def _status(env) -> dict:
    return json.loads((env.specs[0].egress_dir / "status.json").read_text(encoding="utf-8"))


def test_fake_sidecar_follows_status_rules(slot_env) -> None:
    env = slot_env(1)
    sidecar, config = env.sidecars[1], env.specs[0].egress_dir / "egress.conf"
    sidecar.step()
    assert (_status(env)["state"], _status(env)["mode"]) == ("no_config", "none")
    config.write_text("mode=direct\n", encoding="utf-8")
    sidecar.step()
    assert (_status(env)["state"], _status(env)["mode"]) == ("direct", "direct")
    config.write_text("mode=proxy\nproxy=socks5://u:p@proxy.example:1080\n", encoding="utf-8")
    sidecar.step()
    assert _status(env)["state"] == "active" and _status(env)["proxy"] == "socks5://proxy.example:1080"
    sidecar.proxy_state = SidecarState.PROXY_UNRESOLVABLE
    sidecar.step()
    assert (_status(env)["mode"], _status(env)["proxy"]) == ("none", "socks5://proxy.example:1080")
    sidecar.is_responding = False
    config.write_text("mode=direct\nproxy=socks5://h:1\n", encoding="utf-8")
    sidecar.step()
    assert _status(env)["state"] == "proxy_unresolvable"
    sidecar.is_responding = True
    sidecar.step()
    assert _status(env)["state"] == "invalid_config"


def test_sidecar_status_ready_and_stale() -> None:
    now = now_millis()
    status = SidecarStatus(SidecarState.ACTIVE, "proxy", "", "", "", now, now)
    assert status.is_ready(SidecarMode.PROXY) and not status.is_ready(SidecarMode.DIRECT)
    assert not status.is_stale(now + 60_000) and status.is_stale(now + 60_001)
