"""槽位生命周期：分配、排队、暂停、恢复、回收、清单同步、进程重启后的续跑，以及 0 号槽位的例外。"""

import asyncio
import contextlib
import json
import logging
import secrets
from collections.abc import AsyncIterator
from dataclasses import replace

import pytest
from sqlalchemy import select

from note_cue.app_context import AppContext
from note_cue.consts.auth_consts import AuditAction, UserStatus
from note_cue.consts.llbot_consts import LlbotInstancePhase
from note_cue.consts.setting_consts import UserSettingKey
from note_cue.consts.slot_consts import (
    LEGACY_SLOT_ID,
    MIN_SLOT_ORDINAL,
    SLOT_ONEBOT_WS_HOST,
    SLOT_ONEBOT_WS_PORT,
    SLOT_POLICY_OFF,
    SLOT_RECLAIM_NOTICE_DAYS,
    SidecarState,
    SlotFault,
    SlotReleaseReason,
    SlotRequestOutcome,
    SlotState,
    SlotStep,
)
from note_cue.consts.time_consts import MILLIS_PER_DAY
from note_cue.dao import qq_slot_dao, user_setting_dao
from note_cue.manager import egress_sidecar, llbot_client, mailer
from note_cue.manager.llbot_client import LlbotError, LlbotGateway
from note_cue.manager.mailer import MailError, SmtpConfig
from note_cue.manager.slot_files import SlotFilesError
from note_cue.manager.slot_manifest import legacy_slot_spec
from note_cue.model.orm import AppUser, AuditLog, QqSlot
from note_cue.service import slot_egress_service, slot_service
from note_cue.service.errors import InvalidInputError
from note_cue.service.slot_service import ReclaimStage, SlotOperationError, UserSlotView
from tests.fakes_llbot import (
    ONEBOT_PLUGIN,
    PROTOCOL_DATA_DIR,
    PROTOCOL_PLUGIN,
    PROXY_PLUGIN,
    bind_legacy_slot,
    runtime_of,
    start_runtime_of,
)

INSTANCES = "/api/manager/instances"
INSTANCE = f"{INSTANCES}/default"
START, STOP, RESTART = (f"{INSTANCE}/{action}" for action in ("start", "stop", "restart"))
PROXY = "socks5h://9.9.9.9:1080"
INCOMPATIBLE_PROXY = "https://9.9.9.9:443"
"""边车不支持 https 代理。"""
UIN = "10001"
FAILURE = (500, "boom")
NEVER_READY = 1_000_000
IDLE_DAYS = 40
RECLAIM_DAYS = 30
CONTENT = "content"


@pytest.fixture(autouse=True)
def fast_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(egress_sidecar, "EGRESS_STATUS_POLL_SECONDS", 0.01)
    monkeypatch.setattr(slot_egress_service, "EGRESS_APPLY_TIMEOUT_SECONDS", 0.5)
    monkeypatch.setattr(llbot_client, "INSTANCE_READY_POLL_SECONDS", 0.001)
    monkeypatch.setattr(slot_service, "SLOT_READY_TIMEOUT_SECONDS", 0.5)


@contextlib.asynccontextmanager
async def _sidecars(env) -> AsyncIterator[None]:
    """让全部假边车在后台运行。"""
    async with contextlib.AsyncExitStack() as stack:
        for sidecar in env.sidecars.values():
            await stack.enter_async_context(sidecar.run())
        yield


async def _slot(context: AppContext, slot_id: int = 1) -> QqSlot:
    async with context.session_factory() as session:
        slot = await qq_slot_dao.get_slot(session, slot_id)
    assert slot is not None
    return slot


async def _set(context: AppContext, model: type, key: int, **values: object) -> None:
    async with context.session_factory() as session:
        row = await session.get(model, key)
        for name, value in values.items():
            setattr(row, name, value)
        await session.commit()


async def _store_proxy(context: AppContext, user_id: int, proxy: str = PROXY) -> None:
    """直接存库，不触发同步。"""
    cipher = context.secret_box.for_user(user_id).encrypt(proxy)
    async with context.session_factory() as session:
        await user_setting_dao.upsert_value(session, user_id, UserSettingKey.PROXY_URL, cipher, 1)
        await session.commit()


async def _audits(context: AppContext, action: AuditAction) -> list[AuditLog]:
    async with context.session_factory() as session:
        return list(await session.scalars(select(AuditLog).where(AuditLog.action == action).order_by(AuditLog.id)))


def _details(rows: list[AuditLog]) -> list[dict]:
    return [json.loads(row.detail) if isinstance(row.detail, str) else row.detail for row in rows]


async def _position(context: AppContext, user_id: int) -> int | None:
    return (await context.slots.view_for_user(user_id)).queue_position


def _assert_state(slot: QqSlot, state: SlotState, fault: SlotFault | None = None, step: SlotStep | None = None) -> None:
    assert (slot.state, slot.fault, slot.fault_step) == (state, fault, step or "")


def _hang(monkeypatch: pytest.MonkeyPatch, method: str) -> asyncio.Event:
    """让网关的一个方法一直不返回；返回「已经进入」的事件。"""
    entered = asyncio.Event()

    async def hang(*_: object, **__: object) -> None:
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(LlbotGateway, method, hang)
    return entered


# ---------- 分配 ----------


async def test_provision_order(slot_env, make_user, monkeypatch) -> None:
    env = slot_env(1)
    context = await env.open_context()
    env.llbot[1].startup_not_ready_calls = 2
    user = await make_user(username="alice")
    await _store_proxy(context, user.id)
    seen = []
    restart = LlbotGateway.restart_instance

    async def spy(gateway: LlbotGateway, name: str):
        connects = env.llbot[1].default.plugin(ONEBOT_PLUGIN).config["connect"]
        seen.append((list(env.sidecars[1].applied), (await _slot(context)).state, list(connects)))
        return await restart(gateway, name)

    monkeypatch.setattr(LlbotGateway, "restart_instance", spy)
    async with _sidecars(env):
        assert await context.slots.request_slot(user.id) == SlotRequestOutcome.ASSIGNED
        assert await context.slots.request_slot(user.id) == SlotRequestOutcome.ALREADY_HAS_SLOT
        await context.slots.wait_idle()

    slot = await _slot(context)
    _assert_state(slot, SlotState.ASSIGNED)
    token = context.secret_box.decrypt(slot.onebot_token_cipher)
    endpoint = {
        "type": "ws",
        "enable": True,
        "host": SLOT_ONEBOT_WS_HOST,
        "port": SLOT_ONEBOT_WS_PORT,
        "token": token,
    }
    # 第一次重启之前边车已经按新代理生效；token 写好、再重启一次之后才进入 assigned
    applied = [f"mode=proxy\nproxy={PROXY}\n".encode()]
    assert seen == [
        (applied, SlotState.PROVISIONING, []),
        (applied, SlotState.PROVISIONING, [endpoint]),
    ]
    assert runtime_of(context, user.id) is not None
    assert await context.slots.view_for_user(user.id) == UserSlotView(
        1, SlotState.ASSIGNED, has_egress=True, ordinal=MIN_SLOT_ORDINAL
    )
    [audit] = await _audits(context, AuditAction.SLOT_ASSIGN)
    assert audit.target_user_id == user.id


async def test_slot_without_sidecar_uses_builtin_proxy(slot_env, make_user) -> None:
    env = slot_env(1, has_egress=False)
    context = await env.open_context()
    user = await make_user(username="alice")
    env.llbot[1].default.plugin(PROXY_PLUGIN).config["proxyAgent"] = "http://9.9.9.9:3128"
    await context.slots.request_slot(user.id)
    await context.slots.wait_idle()
    _assert_state(await _slot(context), SlotState.ASSIGNED)
    # 没配代理时写空串，清掉残留的地址
    assert env.llbot[1].default.plugin(PROXY_PLUGIN).config["proxyAgent"] == ""


async def test_last_free_slot_goes_to_one_user(slot_env, make_user) -> None:
    env = slot_env(1)
    context = await env.open_context()
    users = [await make_user(username=name) for name in ("alice", "bob")]
    async with _sidecars(env):
        outcomes = await asyncio.gather(*(context.slots.request_slot(user.id) for user in users))
        await context.slots.wait_idle()
    assert sorted(outcomes) == [SlotRequestOutcome.ASSIGNED, SlotRequestOutcome.QUEUED]
    winner, loser = (users[outcomes.index(o)] for o in (SlotRequestOutcome.ASSIGNED, SlotRequestOutcome.QUEUED))
    assert (await _slot(context)).user_id == winner.id
    assert await _position(context, loser.id) == 1 and await _position(context, winner.id) is None


async def test_proxied_user_never_gets_slot_without_sidecar(slot_env, make_user) -> None:
    env = slot_env(1, has_egress=False)
    context = await env.open_context()
    proxied, plain = await make_user(username="proxied"), await make_user(username="plain")
    await _store_proxy(context, proxied.id)
    assert await context.slots.request_slot(proxied.id) == SlotRequestOutcome.QUEUED
    with pytest.raises(InvalidInputError):
        await context.slots.assign(1, proxied.id)
    _assert_state(await _slot(context), SlotState.FREE)
    # 不挡后面的人
    assert await context.slots.request_slot(plain.id) == SlotRequestOutcome.ASSIGNED
    await context.slots.wait_idle()
    assert (await _slot(context)).user_id == plain.id


async def test_incompatible_proxy_is_refused_before_claiming(slot_env, make_user) -> None:
    context = await slot_env(1).open_context()
    user = await make_user(username="alice")
    await _store_proxy(context, user.id, INCOMPATIBLE_PROXY)
    for action in (context.slots.request_slot(user.id), context.slots.assign(1, user.id)):
        with pytest.raises(InvalidInputError) as caught:
            await action
        assert str(caught.value) and "9.9.9.9" not in str(caught.value)
    _assert_state(await _slot(context), SlotState.FREE)
    assert await _position(context, user.id) is None


@pytest.mark.parametrize(
    ("break_it", "step"),
    [
        (lambda env: setattr(env.sidecars[1], "is_responding", False), SlotStep.EGRESS_APPLY),
        (lambda env: setattr(env.sidecars[1], "proxy_state", SidecarState.FIREWALL_ERROR), SlotStep.WRITE_EGRESS),
        (lambda env: setattr(env.llbot[1], "is_down", True), SlotStep.START_INSTANCE),
        (lambda env: setattr(env.llbot[1], "startup_not_ready_calls", NEVER_READY), SlotStep.WAIT_READY),
        (lambda env: setattr(env.llbot[1], "auth_token", secrets.token_hex(8)), SlotStep.VERIFY_FRESH),
        (lambda env: env.llbot[1].known_accounts.append({"uin": UIN}), SlotStep.VERIFY_FRESH),
        (
            lambda env: setattr(env.llbot[1].default.plugin(PROTOCOL_PLUGIN), "state", "pending"),
            SlotStep.VERIFY_FRESH,
        ),
        (
            lambda env: env.llbot[1].default.plugins.pop(env.llbot[1].default.plugin(ONEBOT_PLUGIN).id),
            SlotStep.CONFIGURE_ONEBOT,
        ),
    ],
)
async def test_provision_failure_is_explicit(slot_env, make_user, break_it, step) -> None:
    env = slot_env(1)
    context = await env.open_context()
    user = await make_user(username="alice")
    await _store_proxy(context, user.id)
    break_it(env)
    async with _sidecars(env):
        await context.slots.request_slot(user.id)
        await context.slots.wait_idle()
        _assert_state(await _slot(context), SlotState.PROVISIONING, SlotFault.PROVISION_FAILED, step)
        # 等管理员处理，收敛任务不自动重试
        await context.slots.reconcile()
        await context.slots.wait_idle()
    _assert_state(await _slot(context), SlotState.PROVISIONING, SlotFault.PROVISION_FAILED, step)
    assert runtime_of(context, user.id) is None
    if step in (SlotStep.EGRESS_APPLY, SlotStep.WRITE_EGRESS):
        assert f"POST {RESTART}" not in env.llbot[1].requests
    view = await context.slots.view_for_user(user.id)
    assert view.has_fault and view.state == SlotState.PROVISIONING


async def test_provision_retry_succeeds(slot_env, make_user) -> None:
    env = slot_env(1)
    context = await env.open_context()
    user = await make_user(username="alice")
    env.llbot[1].is_down = True
    async with _sidecars(env):
        await context.slots.assign(1, user.id)
        await context.slots.wait_idle()
        env.llbot[1].is_down = False
        await context.slots.retry(1)
        await context.slots.wait_idle()
    _assert_state(await _slot(context), SlotState.ASSIGNED)
    with pytest.raises(InvalidInputError):
        await context.slots.retry(1)


async def test_unusable_proxy_does_not_block_provisioning(slot_env, make_user) -> None:
    """代理不通时边车断网，不会泄露服务器 IP；槽位照常分好，由页面提示修代理。"""
    env = slot_env(1)
    context = await env.open_context()
    user = await make_user(username="alice")
    await _store_proxy(context, user.id)
    env.sidecars[1].proxy_state = SidecarState.PROXY_UNREACHABLE
    async with _sidecars(env):
        await context.slots.request_slot(user.id)
        await context.slots.wait_idle()
    _assert_state(await _slot(context), SlotState.ASSIGNED)


async def test_step_timeout_ends_in_fault(slot_env, make_user, monkeypatch) -> None:
    env = slot_env(1)
    context = await env.open_context()
    user = await make_user(username="alice")
    _hang(monkeypatch, "restart_instance")
    monkeypatch.setattr(slot_service, "STEP_TIMEOUT_SECONDS", 0.3)
    async with _sidecars(env):
        await context.slots.request_slot(user.id)
        await context.slots.wait_idle()
    _assert_state(await _slot(context), SlotState.PROVISIONING, SlotFault.PROVISION_FAILED, SlotStep.START_INSTANCE)


# ---------- 排队 ----------


async def test_queue_moves_up_and_head_gets_reclaimed_slot(slot_env, make_user, make_slot_user) -> None:
    env = slot_env(1)
    context = await env.open_context()
    holder = await make_slot_user(context, 1, username="holder")
    first, second, third = [await make_user(username=name) for name in ("first", "second", "third")]
    for user in (first, second, third):
        assert await context.slots.request_slot(user.id) == SlotRequestOutcome.QUEUED
    assert [await _position(context, user.id) for user in (first, second, third)] == [1, 2, 3]
    assert await context.slots.cancel_request(first.id) and not await context.slots.cancel_request(first.id)
    assert [await _position(context, user.id) for user in (first, second, third)] == [None, 1, 2]
    async with _sidecars(env):
        await context.slots.reclaim(1, reason=SlotReleaseReason.ADMIN)
        await context.slots.wait_idle()
    slot = await _slot(context)
    _assert_state(slot, SlotState.ASSIGNED)
    assert slot.user_id == second.id and await _position(context, third.id) == 1
    assert not (await context.slots.view_for_user(holder.id)).has_slot


async def test_enabling_slot_serves_the_queue(slot_env, make_user) -> None:
    env = slot_env(1)
    context = await env.open_context()
    assert await context.slots.set_disabled(1, is_disabled=True)
    assert not await context.slots.set_disabled(1, is_disabled=True)
    user = await make_user(username="alice")
    assert await context.slots.request_slot(user.id) == SlotRequestOutcome.QUEUED
    async with _sidecars(env):
        assert await context.slots.set_disabled(1, is_disabled=False)
        await context.slots.wait_idle()
    assert (await _slot(context)).user_id == user.id


# ---------- 暂停与恢复 ----------


async def test_inactive_slot_is_suspended_then_resumed(slot_env, make_slot_user) -> None:
    env = slot_env(1)
    context = await env.open_context()
    now = context.slots._clock()
    user = await make_slot_user(context, 1, username="alice", start=True)
    old = now - (IDLE_DAYS + 1) * MILLIS_PER_DAY
    await _set(context, AppUser, user.id, last_login_at=old)
    await _set(context, QqSlot, 1, assigned_at=old, qq_last_online_at=old)
    await context.system_settings.set_slot_policy(IDLE_DAYS, RECLAIM_DAYS)
    env.llbot[1].sign_in(UIN)
    before = _files(env)

    report = await context.slots.run_inactivity()
    assert report.suspended == (1,)
    slot = await _slot(context)
    _assert_state(slot, SlotState.SUSPENDED)
    assert slot.suspended_at is not None and runtime_of(context, user.id) is None
    assert env.llbot[1].default.phase == LlbotInstancePhase.STOPPED
    assert before and before <= _files(env)

    async with _sidecars(env):
        await context.slots.resume(user.id)
    _assert_state(await _slot(context), SlotState.ASSIGNED)
    assert env.llbot[1].default.phase == LlbotInstancePhase.RUNNING
    assert runtime_of(context, user.id) is not None
    with pytest.raises(InvalidInputError):
        await context.slots.resume(user.id)

    # 恢复后重新计满 N 天：登录与 QQ 在线时间都还是旧的，也不会马上又被暂停
    assert (await _slot(context)).resumed_at >= now
    assert (await context.slots.run_inactivity()).suspended == ()
    await _set(context, QqSlot, 1, resumed_at=old)
    assert (await context.slots.run_inactivity()).suspended == (1,)


@pytest.mark.parametrize("recent", ["login", "qq", "resumed", "assigned"])
async def test_latest_activity_decides(slot_env, make_slot_user, recent) -> None:
    """四个时间里只要有一个在期限内就不暂停；那一个也过期后才暂停。"""
    context = await slot_env(1).open_context()
    now = context.slots._clock()
    old = now - (IDLE_DAYS + 1) * MILLIS_PER_DAY
    user = await make_slot_user(context, 1, username="alice")
    await context.system_settings.set_slot_policy(IDLE_DAYS, RECLAIM_DAYS)

    async def apply(moment: int) -> None:
        await _set(context, AppUser, user.id, last_login_at=moment if recent == "login" else old)
        times = {"qq": "qq_last_online_at", "resumed": "resumed_at", "assigned": "assigned_at"}
        await _set(context, QqSlot, 1, **{name: moment if recent == key else old for key, name in times.items()})

    await apply(now - (IDLE_DAYS - 1) * MILLIS_PER_DAY)
    assert (await context.slots.run_inactivity()).suspended == ()
    await apply(old)
    assert (await context.slots.run_inactivity()).suspended == (1,)


def _files(env, slot_id: int = 1) -> set[str]:
    root = env.specs[slot_id - 1].data_dir
    return {str(path.relative_to(root)) for path in root.rglob("*") if path.is_file()}


async def test_active_or_new_slot_is_not_suspended(slot_env, make_slot_user) -> None:
    context = await slot_env(2).open_context()
    now = context.slots._clock()
    old = now - (IDLE_DAYS + 1) * MILLIS_PER_DAY
    await context.system_settings.set_slot_policy(IDLE_DAYS, RECLAIM_DAYS)
    active = await make_slot_user(context, 1, username="active")
    await _set(context, AppUser, active.id, last_login_at=now)
    await _set(context, QqSlot, 1, assigned_at=old, qq_last_online_at=now)
    # 刚分到、还没扫码：从分配时算起
    fresh = await make_slot_user(context, 2, username="fresh")
    await _set(context, AppUser, fresh.id, last_login_at=old)
    assert (await context.slots.run_inactivity()).suspended == ()
    await _set(context, QqSlot, 1, qq_last_online_at=old)
    await context.system_settings.set_slot_policy(SLOT_POLICY_OFF, RECLAIM_DAYS)
    assert (await context.slots.run_inactivity()).suspended == ()


async def test_resume_rewrites_egress_before_starting(slot_env, make_slot_user, monkeypatch) -> None:
    env = slot_env(1)
    context = await env.open_context()
    user = await make_slot_user(context, 1, username="alice")
    await context.slots.suspend(1)
    # 暂停期间配上代理：只标记待同步，恢复时先写进边车再启动实例
    await context.user_settings.update_proxy(user.id, PROXY)
    seen = []
    start = LlbotGateway.start_instance

    async def spy(gateway: LlbotGateway, name: str):
        seen.append(list(env.sidecars[1].applied))
        return await start(gateway, name)

    monkeypatch.setattr(LlbotGateway, "start_instance", spy)
    async with _sidecars(env):
        await context.slots.resume(user.id)
    assert seen == [[f"mode=proxy\nproxy={PROXY}\n".encode()]]
    assert not (await _slot(context)).is_proxy_sync_pending


@pytest.mark.parametrize("cause", ["timeout", "incompatible"])
async def test_resume_keeps_suspended_when_egress_fails(slot_env, make_slot_user, cause) -> None:
    env = slot_env(1)
    context = await env.open_context()
    user = await make_slot_user(context, 1, username="alice")
    await context.slots.suspend(1)
    await _store_proxy(context, user.id, PROXY if cause == "timeout" else INCOMPATIBLE_PROXY)
    env.sidecars[1].is_responding = cause != "timeout"
    async with _sidecars(env):
        with pytest.raises(SlotOperationError) as caught:
            await context.slots.resume(user.id)
    assert caught.value.is_egress_failure and isinstance(caught.value, LlbotError)
    assert caught.value.step == (SlotStep.EGRESS_APPLY if cause == "timeout" else SlotStep.WRITE_EGRESS)
    _assert_state(await _slot(context), SlotState.SUSPENDED)
    assert f"POST {START}" not in env.llbot[1].requests
    assert env.llbot[1].default.phase == LlbotInstancePhase.STOPPED


async def test_resume_failure_after_start_stops_the_instance(slot_env, make_slot_user) -> None:
    env = slot_env(1)
    context = await env.open_context()
    user = await make_slot_user(context, 1, username="alice")
    await context.slots.suspend(1)
    env.llbot[1].startup_not_ready_calls = NEVER_READY
    async with _sidecars(env):
        with pytest.raises(SlotOperationError) as caught:
            await context.slots.resume(user.id)
    assert caught.value.step == SlotStep.WAIT_READY and not caught.value.is_egress_failure
    _assert_state(await _slot(context), SlotState.SUSPENDED)
    assert env.llbot[1].default.phase == LlbotInstancePhase.STOPPED


async def test_failed_suspend_keeps_running(slot_env, make_slot_user) -> None:
    env = slot_env(1)
    context = await env.open_context()
    user = await make_slot_user(context, 1, username="alice", start=True)
    env.llbot[1].failures[("POST", STOP)] = FAILURE
    with pytest.raises(SlotOperationError):
        await context.slots.suspend(1)
    _assert_state(await _slot(context), SlotState.ASSIGNED)
    assert runtime_of(context, user.id) is not None


async def test_disabling_user_suspends_and_reconcile_retries(slot_env, make_slot_user) -> None:
    env = slot_env(1)
    context = await env.open_context()
    user = await make_slot_user(context, 1, username="alice", start=True)
    env.llbot[1].failures[("POST", STOP)] = FAILURE
    await _set(context, AppUser, user.id, status=UserStatus.DISABLED)
    await context.slots.on_user_disabled(user.id)
    _assert_state(await _slot(context), SlotState.ASSIGNED)
    assert runtime_of(context, user.id) is None
    env.llbot[1].failures.clear()
    await context.slots.reconcile()
    _assert_state(await _slot(context), SlotState.SUSPENDED)
    assert env.llbot[1].default.phase == LlbotInstancePhase.STOPPED


async def test_operations_hold_the_shared_slot_lock(slot_env, make_slot_user) -> None:
    env = slot_env(1)
    context = await env.open_context()
    await make_slot_user(context, 1, username="alice")
    async with context.gateways.slot_lock(1):
        suspending = asyncio.create_task(context.slots.suspend(1))
        await asyncio.sleep(0.05)
        assert not suspending.done() and f"POST {STOP}" not in env.llbot[1].requests
    await suspending
    _assert_state(await _slot(context), SlotState.SUSPENDED)


async def test_proxy_saved_while_provisioning_is_applied(slot_env, make_user, monkeypatch) -> None:
    """分配途中保存代理：等分配放开锁之后再同步，不死锁，最后生效的是新设置。"""
    env = slot_env(1)
    context = await env.open_context()
    user = await make_user(username="alice")
    entered, release = asyncio.Event(), asyncio.Event()
    restart = LlbotGateway.restart_instance

    async def slow(gateway: LlbotGateway, name: str):
        entered.set()
        await release.wait()
        return await restart(gateway, name)

    monkeypatch.setattr(LlbotGateway, "restart_instance", slow)
    async with _sidecars(env), asyncio.timeout(10):
        await context.slots.request_slot(user.id)
        await entered.wait()
        saving = asyncio.create_task(context.user_settings.update_proxy(user.id, PROXY))
        await asyncio.sleep(0.05)
        assert not saving.done()
        release.set()
        await saving
        await context.slots.wait_idle()
    _assert_state(await _slot(context), SlotState.ASSIGNED)
    assert env.sidecars[1].applied == [b"mode=direct\n", f"mode=proxy\nproxy={PROXY}\n".encode()]


# ---------- 回收 ----------

MUST_DELETE = (
    "instances/default/plugins.json",
    f"{PROTOCOL_DATA_DIR}/auth_token.txt",
    f"{PROTOCOL_DATA_DIR}/machine_guid.bin",
    f"{PROTOCOL_DATA_DIR}/linux_device.json",
    f"{PROTOCOL_DATA_DIR}/windows-devices/device.json",
    f"{PROTOCOL_DATA_DIR}/qq-session-{UIN}.json",
    f"{PROTOCOL_DATA_DIR}/database/{UIN}.v3.db",
    f"{PROTOCOL_DATA_DIR}/packets/1.bin",
    "temp/image.png",
    "logs/llbot-1.log",
)
MUST_KEEP = ("webui_token.txt", "manager.json", "plugins/installed/package.json")


async def _fill(env) -> None:
    """留下上一个占用者的全部痕迹。"""
    fake, root = env.llbot[1], env.specs[0].data_dir
    fake.auth_token = secrets.token_hex(8)
    fake.sign_in(UIN)
    for relative in (*MUST_DELETE, *MUST_KEEP, "logs/webui_access.log"):
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if relative != "webui_token.txt" or not path.exists():
            path.write_text(CONTENT, encoding="utf-8")


@pytest.mark.parametrize("is_instance_missing", [False, True])
async def test_reclaim_leaves_a_fresh_stopped_slot(slot_env, make_slot_user, is_instance_missing) -> None:
    env = slot_env(1)
    context = await env.open_context()
    user = await make_slot_user(context, 1, username="alice", start=True)
    await (await context.gateways.client_for(1)).get_auth_token_status()
    await _fill(env)
    if is_instance_missing:
        # 删除实例返回 404，而 instances/default 仍有残留
        del env.llbot[1].instances["default"]
    root = env.specs[0].data_dir
    password = (root / "webui_token.txt").read_text(encoding="utf-8")
    async with _sidecars(env):
        if not is_instance_missing:
            await context.user_settings.update_proxy(user.id, PROXY)
        await context.slots.reclaim(1, reason=SlotReleaseReason.ADMIN)
        assert runtime_of(context, user.id) is None
        await context.slots.wait_idle()
    assert [path for path in MUST_DELETE if (root / path).exists()] == []
    assert [path for path in MUST_KEEP if not (root / path).exists()] == []
    assert (root / "webui_token.txt").read_text(encoding="utf-8") == password
    assert (root / "logs/webui_access.log").read_text(encoding="utf-8") == ""
    assert not (env.specs[0].egress_dir / "egress.conf").exists()
    slot = await _slot(context)
    _assert_state(slot, SlotState.FREE)
    assert slot.user_id is None and slot.onebot_token_cipher is None
    assert env.llbot[1].default.phase == LlbotInstancePhase.STOPPED and not env.llbot[1].auth_token
    started, finished = _details(await _audits(context, AuditAction.SLOT_RECLAIM))
    assert (started["stage"], finished["stage"]) == (ReclaimStage.STARTED, ReclaimStage.FINISHED)
    assert started["reason"] == finished["reason"] == SlotReleaseReason.ADMIN


@pytest.mark.parametrize(
    ("broken", "step"),
    [
        ("DELETE", SlotStep.DELETE_INSTANCE),
        ("down", SlotStep.DELETE_INSTANCE),
        ("wipe", SlotStep.WIPE_FILES),
        ("create", SlotStep.CREATE_INSTANCE),
        ("never_ready", SlotStep.WAIT_READY),
        ("token", SlotStep.VERIFY_FRESH),
        ("stop", SlotStep.STOP_INSTANCE),
    ],
)
async def test_failed_reclaim_is_never_handed_out(slot_env, make_user, make_slot_user, broken, step) -> None:
    env = slot_env(1)
    context = await env.open_context()
    await make_slot_user(context, 1, username="alice")
    waiting = await make_user(username="waiting")
    await context.slots.request_slot(waiting.id)
    await _fill(env)
    fake = env.llbot[1]
    with pytest.MonkeyPatch.context() as patch:
        if broken == "wipe":

            def fail(*_: object, **__: object) -> None:
                raise SlotFilesError("cannot wipe")

            patch.setattr(slot_service, "wipe_user_data", fail)
        failures = {"DELETE": ("DELETE", INSTANCE), "create": ("POST", INSTANCES), "stop": ("POST", STOP)}
        if broken in failures:
            fake.failures[failures[broken]] = FAILURE
        fake.is_down = broken == "down"
        fake.token_survives_wipe = broken == "token"
        fake.startup_not_ready_calls = NEVER_READY if broken == "never_ready" else 0
        await context.slots.reclaim(1, reason=SlotReleaseReason.ADMIN)
        await context.slots.wait_idle()
        for _ in range(2):
            _assert_state(await _slot(context), SlotState.RECLAIMING, SlotFault.RECLAIM_FAILED, step)
            assert await context.slots.process_queue() == 0
            await context.slots.reconcile()
            await context.slots.wait_idle()
        assert await _position(context, waiting.id) == 1
    fake.failures.clear()
    fake.is_down = fake.token_survives_wipe = False
    fake.startup_not_ready_calls = 0
    async with _sidecars(env):
        await context.slots.retry(1)
        await context.slots.wait_idle()
    # 重试通过校验后变成空闲，随即分给排队的人
    slot = await _slot(context)
    _assert_state(slot, SlotState.ASSIGNED)
    assert slot.user_id == waiting.id
    assert _details(await _audits(context, AuditAction.SLOT_RECLAIM))[-1]["stage"] == ReclaimStage.FINISHED


async def test_reclaim_does_not_follow_links(slot_env, make_slot_user, tmp_path) -> None:
    env = slot_env(1)
    context = await env.open_context()
    await make_slot_user(context, 1, username="alice")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "precious.txt").write_text(CONTENT, encoding="utf-8")
    root = env.specs[0].data_dir
    (root / "plugin-data").mkdir()
    (root / "plugin-data" / "link").symlink_to(outside)
    (root / "temp").symlink_to(outside)
    await context.slots.reclaim(1, reason=SlotReleaseReason.ADMIN)
    await context.slots.wait_idle()
    assert (outside / "precious.txt").read_text(encoding="utf-8") == CONTENT


async def test_data_dir_outside_root_is_refused(slot_env, make_slot_user, tmp_path) -> None:
    context = await slot_env(1).open_context()
    await make_slot_user(context, 1, username="alice")
    precious = tmp_path / "elsewhere" / "temp" / "precious.txt"
    precious.parent.mkdir(parents=True)
    precious.write_text(CONTENT, encoding="utf-8")
    await _set(context, QqSlot, 1, data_dir=str(tmp_path / "elsewhere"))
    await context.slots.reclaim(1, reason=SlotReleaseReason.ADMIN)
    await context.slots.wait_idle()
    _assert_state(await _slot(context), SlotState.RECLAIMING, SlotFault.RECLAIM_FAILED, SlotStep.WIPE_FILES)
    assert precious.exists()


@pytest.mark.parametrize("mail", ["none", "sent", "failed"])
async def test_reclaim_notice_then_reclaim(slot_env, make_slot_user, monkeypatch, caplog, mail) -> None:
    caplog.set_level(logging.DEBUG)
    env = slot_env(1)
    context = await env.open_context()
    user = await make_slot_user(context, 1, username="alice")
    await _set(context, AppUser, user.id, is_email_verified=True)
    await context.system_settings.set_slot_policy(IDLE_DAYS, RECLAIM_DAYS)
    sent = []

    async def config() -> SmtpConfig | None:
        return None if mail == "none" else SmtpConfig("smtp.invalid", 465, "bot@smtp.invalid", secrets.token_hex(8))

    async def send(_: SmtpConfig, message: object) -> None:
        if mail == "failed":
            raise MailError("refused")
        sent.append(message)

    monkeypatch.setattr(context.system_settings, "get_smtp_config", config)
    monkeypatch.setattr(mailer, "send_email", send)
    await context.slots.suspend(1)
    suspended_at = (await _slot(context)).suspended_at
    now = suspended_at
    context.slots._clock = lambda: now

    notice_at = suspended_at + (RECLAIM_DAYS - SLOT_RECLAIM_NOTICE_DAYS) * MILLIS_PER_DAY
    now = notice_at - 1
    assert (await context.slots.run_inactivity()).warned == ()
    now = notice_at
    assert (await context.slots.run_inactivity()).warned == (1,)
    assert len(sent) == (mail == "sent")
    [notice] = _details(await _audits(context, AuditAction.SLOT_RECLAIM))
    assert notice["stage"] == ReclaimStage.NOTICE and notice["is_mailed"] is (mail == "sent")
    due = suspended_at + RECLAIM_DAYS * MILLIS_PER_DAY
    assert (await context.slots.view_for_user(user.id)).reclaim_at == due
    now = due - 1
    report = await context.slots.run_inactivity()
    assert report.warned == report.reclaimed == ()
    now = due
    assert (await context.slots.run_inactivity()).reclaimed == (1,)
    await context.slots.wait_idle()
    _assert_state(await _slot(context), SlotState.FREE)
    assert user.email not in caplog.text


async def test_release_for_deleted_user(slot_env, make_user, make_slot_user) -> None:
    env = slot_env(1)
    context = await env.open_context()
    user = await make_slot_user(context, 1, username="alice", start=True)
    waiting = await make_user(username="waiting")
    await context.slots.request_slot(waiting.id)
    # 只在排队的人被删除：离开队列
    await context.slots.release_for_user(waiting.id, reason=SlotReleaseReason.USER_DELETED)
    assert await _position(context, waiting.id) is None
    await context.slots.release_for_user(user.id, reason=SlotReleaseReason.ACCOUNT_DELETED)
    assert runtime_of(context, user.id) is None
    async with context.session_factory() as session:
        await session.delete(await session.get(AppUser, user.id))
        await session.commit()
    await context.slots.wait_idle()
    _assert_state(await _slot(context), SlotState.FREE)


async def test_ownerless_slot_is_reclaimed(slot_env, make_slot_user) -> None:
    context = await slot_env(1).open_context()
    await make_slot_user(context, 1, username="alice")
    await _set(context, QqSlot, 1, user_id=None)
    await context.slots.reconcile()
    await context.slots.wait_idle()
    _assert_state(await _slot(context), SlotState.FREE)


# ---------- 清单同步与异常 ----------


async def test_manifest_sync(slot_env, make_slot_user) -> None:
    env = slot_env(3)
    context = await env.open_context()
    user = await make_slot_user(context, 1, username="alice")
    legacy = legacy_slot_spec(context.settings)
    report = await context.slots.sync_manifest([legacy, env.specs[1]])
    assert (report.missing, report.removed, report.updated) == ((1,), (3,), (0, 2))
    _assert_state(await _slot(context), SlotState.ASSIGNED, SlotFault.MANIFEST_MISSING)
    assert await start_runtime_of(context, user.id) is None
    # 只由清单同步清除；这期间不能手动清、不能重试
    assert not await context.slots.clear_fault(1)
    with pytest.raises(InvalidInputError):
        await context.slots.retry(1)
    report = await context.slots.sync_manifest([legacy, *env.specs])
    assert (report.recovered, report.added) == ((1,), (3,))
    slot = await _slot(context)
    _assert_state(slot, SlotState.ASSIGNED)
    assert slot.user_id == user.id


async def test_release_of_missing_slot_waits_for_the_manifest(slot_env, make_slot_user) -> None:
    env = slot_env(1)
    context = await env.open_context()
    user = await make_slot_user(context, 1, username="alice")
    legacy = legacy_slot_spec(context.settings)
    await context.slots.sync_manifest([legacy])
    await context.slots.release_for_user(user.id, reason=SlotReleaseReason.USER_DELETED)
    await context.slots.wait_idle()
    _assert_state(await _slot(context), SlotState.RECLAIMING, SlotFault.MANIFEST_MISSING)
    assert env.llbot[1].requests == []
    await context.slots.sync_manifest([legacy, *env.specs])
    await context.slots.reconcile()
    await context.slots.wait_idle()
    _assert_state(await _slot(context), SlotState.FREE)


@pytest.mark.parametrize("is_missing_first", [False, True])
async def test_lost_sidecar_stops_proxied_slot(slot_env, make_slot_user, is_missing_first) -> None:
    env = slot_env(1)
    context = await env.open_context()
    user = await make_slot_user(context, 1, username="alice", start=True)
    await _store_proxy(context, user.id)
    specs = [legacy_slot_spec(context.settings), replace(env.specs[0], egress_dir=None)]
    assert (await context.slots.sync_manifest(specs)).egress_removed == (1,)
    if is_missing_first:
        # 异常被 manifest_missing 盖掉之后重新出现，仍要认出没有边车
        await context.slots.sync_manifest(specs[:1])
        assert (await context.slots.sync_manifest(specs)).egress_removed == (1,)
    _assert_state(await _slot(context), SlotState.ASSIGNED, SlotFault.EGRESS_REMOVED)
    await context.slots.reconcile()
    assert env.llbot[1].default.phase == LlbotInstancePhase.STOPPED and runtime_of(context, user.id) is None
    # 仍配着代理时不能清；清掉代理之后可以，实例与运行时随之恢复
    assert not await context.slots.clear_fault(1)
    async with context.session_factory() as session:
        await user_setting_dao.delete_values(session, user.id, {UserSettingKey.PROXY_URL})
        await session.commit()
    assert await context.slots.clear_fault(1)
    await context.slots.wait_idle()
    _assert_state(await _slot(context), SlotState.ASSIGNED)
    assert env.llbot[1].default.phase == LlbotInstancePhase.RUNNING and runtime_of(context, user.id) is not None


# ---------- 0 号槽位 ----------


async def test_legacy_slot_is_never_pooled_suspended_or_reclaimed(slot_env, make_user) -> None:
    env = slot_env(0)
    context = await env.open_context()
    owner, other = await make_user(username="owner"), await make_user(username="other")
    await _set(context, QqSlot, LEGACY_SLOT_ID, state=SlotState.FREE)
    assert await context.slots.request_slot(other.id) == SlotRequestOutcome.QUEUED
    with pytest.raises(InvalidInputError):
        await context.slots.assign(LEGACY_SLOT_ID, other.id)
    await bind_legacy_slot(context, owner.id)
    await _set(context, QqSlot, LEGACY_SLOT_ID, assigned_at=1, qq_last_online_at=1)
    await _set(context, AppUser, owner.id, last_login_at=1)
    report = await context.slots.run_inactivity()
    assert report.suspended == report.warned == report.reclaimed == ()
    with pytest.raises(InvalidInputError):
        await context.slots.suspend(LEGACY_SLOT_ID)
    with pytest.raises(InvalidInputError):
        await context.slots.reclaim(LEGACY_SLOT_ID, reason=SlotReleaseReason.ADMIN)
    assert not await context.slots.set_disabled(LEGACY_SLOT_ID, is_disabled=True)
    # 禁用占用者只停运行时
    await context.slots.on_user_disabled(owner.id)
    _assert_state(await _slot(context, LEGACY_SLOT_ID), SlotState.ASSIGNED)
    assert runtime_of(context, owner.id) is None
    assert env.llbot[LEGACY_SLOT_ID].default.phase == LlbotInstancePhase.RUNNING


async def test_legacy_occupant_deleted(slot_env, make_user) -> None:
    env = slot_env(0)
    context = await env.open_context()
    owner = await make_user(username="owner")
    await bind_legacy_slot(context, owner.id)
    fake = env.llbot[LEGACY_SLOT_ID]
    fake.sign_in(UIN)
    fake.failures[("POST", STOP)] = FAILURE
    await context.slots.release_for_user(owner.id, reason=SlotReleaseReason.USER_DELETED)
    await context.slots.wait_idle()
    _assert_state(
        await _slot(context, LEGACY_SLOT_ID), SlotState.DISABLED, SlotFault.RECLAIM_FAILED, SlotStep.STOP_INSTANCE
    )
    fake.failures.clear()
    await context.slots.retry(LEGACY_SLOT_ID)
    await context.slots.wait_idle()
    _assert_state(await _slot(context, LEGACY_SLOT_ID), SlotState.DISABLED)
    assert fake.default.phase == LlbotInstancePhase.STOPPED and not fake.online_uin
    assert (fake.data_dir / PROTOCOL_DATA_DIR / f"qq-session-{UIN}.json").exists()
    assert f"DELETE {INSTANCE}" not in fake.requests


# ---------- 进程重启 ----------


@pytest.mark.parametrize("method", ["restart_instance", "wait_instance_ready"])
async def test_provisioning_continues_after_restart(slot_env, make_user, method) -> None:
    env = slot_env(1)
    context = await env.open_context()
    user = await make_user(username="alice")
    async with _sidecars(env), asyncio.timeout(10):
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(slot_service, "SLOT_READY_TIMEOUT_SECONDS", 30)
            entered = _hang(patch, method)
            await context.slots.request_slot(user.id)
            await entered.wait()
            # 流程还在进行时收敛任务不会重复启动它
            await context.slots.reconcile()
            await context.close()
        restarted = await env.open_context()
        _assert_state(await _slot(restarted), SlotState.PROVISIONING)
        await restarted.slots.reconcile()
        await restarted.slots.wait_idle()
    slot = await _slot(restarted)
    _assert_state(slot, SlotState.ASSIGNED)
    connects = env.llbot[1].default.plugin(ONEBOT_PLUGIN).config["connect"]
    assert [c["token"] for c in connects] == [restarted.secret_box.decrypt(slot.onebot_token_cipher)]
    assert runtime_of(restarted, user.id) is not None


@pytest.mark.parametrize("method", ["delete_instance", "create_instance", "wait_instance_ready", "stop_instance"])
async def test_reclaiming_continues_after_restart(slot_env, make_slot_user, method) -> None:
    env = slot_env(1)
    context = await env.open_context()
    await make_slot_user(context, 1, username="alice")
    await _fill(env)
    async with asyncio.timeout(10):
        with pytest.MonkeyPatch.context() as patch:
            entered = _hang(patch, method)
            await context.slots.reclaim(1, reason=SlotReleaseReason.ADMIN)
            await entered.wait()
            await context.close()
        restarted = await env.open_context()
        _assert_state(await _slot(restarted), SlotState.RECLAIMING)
        await restarted.slots.reconcile()
        await restarted.slots.wait_idle()
    _assert_state(await _slot(restarted), SlotState.FREE)
    assert [path for path in MUST_DELETE if (env.specs[0].data_dir / path).exists()] == []
    assert env.llbot[1].default.phase == LlbotInstancePhase.STOPPED


async def test_unreachable_host_does_not_break_reconcile(slot_env, make_slot_user) -> None:
    """一个槽位失败不影响其他槽位。"""
    env = slot_env(2)
    context = await env.open_context()
    first = await make_slot_user(context, 1, username="first", status=UserStatus.DISABLED)
    second = await make_slot_user(context, 2, username="second")
    env.llbot[1].is_down = True
    await context.slots.reconcile()
    assert runtime_of(context, first.id) is None and runtime_of(context, second.id) is not None
