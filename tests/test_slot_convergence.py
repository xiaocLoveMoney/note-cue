"""槽位状态与容器实际状态的一致性：容器重启、失去边车、清单变更、并发操作之后，不该运行的实例不能运行。

对应第二期安全审阅（``R2-phase2-review.md``）的 M1–M3 与 L2–L5。
"""

import asyncio
import contextlib
from collections.abc import AsyncIterator, Sequence
from dataclasses import replace

import pytest

from note_cue.app_context import AppContext
from note_cue.clock import now_millis
from note_cue.consts.auth_consts import UserStatus
from note_cue.consts.llbot_consts import LlbotInstancePhase
from note_cue.consts.setting_consts import UserSettingKey
from note_cue.consts.slot_consts import LEGACY_SLOT_ID, SlotFault, SlotReleaseReason, SlotState
from note_cue.dao import qq_slot_dao, user_setting_dao
from note_cue.manager import egress_sidecar, llbot_client
from note_cue.manager.egress_sidecar import EGRESS_CONFIG_NAME
from note_cue.manager.slot_manifest import SlotSpec, legacy_slot_spec
from note_cue.model.orm import AppUser, QqSlot
from note_cue.service import slot_egress_service, slot_service
from note_cue.service.slot_service import SlotBusyError, SlotOccupantChangedError, SlotOperationError
from tests.fakes_llbot import PROTOCOL_DATA_DIR, bind_legacy_slot, runtime_of

INSTANCE = "/api/manager/instances/default"
START, STOP = f"POST {INSTANCE}/start", f"POST {INSTANCE}/stop"
PROXY = "socks5h://9.9.9.9:1080"
UIN = "10001"
NEVER_READY = 1_000_000
FAILURE = (500, "boom")


@pytest.fixture(autouse=True)
def fast_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(egress_sidecar, "EGRESS_STATUS_POLL_SECONDS", 0.01)
    monkeypatch.setattr(slot_egress_service, "EGRESS_APPLY_TIMEOUT_SECONDS", 0.5)
    monkeypatch.setattr(llbot_client, "INSTANCE_READY_POLL_SECONDS", 0.001)
    monkeypatch.setattr(slot_service, "SLOT_READY_TIMEOUT_SECONDS", 0.2)


@contextlib.asynccontextmanager
async def _sidecars(env) -> AsyncIterator[None]:
    async with contextlib.AsyncExitStack() as stack:
        for sidecar in env.sidecars.values():
            await stack.enter_async_context(sidecar.run())
        yield


async def _slot(context: AppContext, slot_id: int = 1) -> QqSlot | None:
    async with context.session_factory() as session:
        return await qq_slot_dao.get_slot(session, slot_id)


async def _set(context: AppContext, model: type, key: int, **values: object) -> None:
    async with context.session_factory() as session:
        row = await session.get(model, key)
        for name, value in values.items():
            setattr(row, name, value)
        await session.commit()


async def _store_proxy(context: AppContext, user_id: int) -> None:
    cipher = context.secret_box.for_user(user_id).encrypt(PROXY)
    async with context.session_factory() as session:
        await user_setting_dao.upsert_value(session, user_id, UserSettingKey.PROXY_URL, cipher, now_millis())
        await session.commit()


async def _sync(context: AppContext, specs: Sequence[SlotSpec]):
    return await context.slots.sync_manifest([legacy_slot_spec(context.settings), *specs])


def _phase(env, slot_id: int = 1) -> LlbotInstancePhase:
    return env.llbot[slot_id].default.phase


# ---------- M1：失去边车 ----------


@pytest.mark.parametrize("state", [SlotState.ASSIGNED, SlotState.SUSPENDED])
async def test_slot_without_its_sidecar_is_stopped_at_startup(slot_env, make_slot_user, state) -> None:
    """占用者配了代理而槽位失去边车：不管什么状态，启动时就停掉实例，不等定时对账。"""
    env = slot_env(1)
    context = await env.open_context()
    user = await make_slot_user(context, 1, username="alice")
    await _store_proxy(context, user.id)
    await _set(context, QqSlot, 1, state=state)
    env.specs[0] = replace(env.specs[0], egress_dir=None)
    env.llbot[1].reboot()
    assert _phase(env) == LlbotInstancePhase.RUNNING

    restarted = await env.open_context()
    assert (await _slot(restarted)).fault == SlotFault.EGRESS_REMOVED
    restarted.slots.start_background_converge()
    await restarted.slots.wait_idle()
    assert _phase(env) == LlbotInstancePhase.STOPPED
    # 之后容器再重启也不会自己起来
    env.llbot[1].reboot()
    assert _phase(env) == LlbotInstancePhase.STOPPED


async def test_reconcile_alone_stops_a_suspended_slot_without_sidecar(slot_env, make_slot_user) -> None:
    env = slot_env(1)
    context = await env.open_context()
    user = await make_slot_user(context, 1, username="alice")
    await _store_proxy(context, user.id)
    await _set(context, QqSlot, 1, state=SlotState.SUSPENDED)
    await _sync(context, [replace(env.specs[0], egress_dir=None)])
    await context.slots.reconcile()
    assert _phase(env) == LlbotInstancePhase.STOPPED


async def test_running_instance_never_starts_before_its_sidecar_is_checked(slot_env, make_slot_user) -> None:
    """正常槽位：容器重启后实例停着，边车没就绪时不启动；就绪后先写好出口配置再启动。"""
    env = slot_env(1)
    context = await env.open_context()
    user = await make_slot_user(context, 1, username="alice")
    await _store_proxy(context, user.id)
    await context.slots.converge_instances()
    assert _phase(env) == LlbotInstancePhase.RUNNING and STOP not in env.llbot[1].requests
    env.llbot[1].reboot()
    assert _phase(env) == LlbotInstancePhase.STOPPED

    await context.slots.converge_instances()
    assert _phase(env) == LlbotInstancePhase.STOPPED and START not in env.llbot[1].requests
    assert not (await _slot(context)).is_proxy_sync_pending
    env.sidecars[1].step()
    async with _sidecars(env):
        await context.slots.converge_instances()
    assert _phase(env) == LlbotInstancePhase.RUNNING
    assert env.sidecars[1].applied == [f"mode=proxy\nproxy={PROXY}\n".encode()]


async def test_unsynced_proxy_keeps_the_instance_stopped(slot_env, make_slot_user) -> None:
    """代理没同步成功而停掉的实例，核对时不能抢先启动。"""
    env = slot_env(1)
    context = await env.open_context()
    await make_slot_user(context, 1, username="alice")
    await _set(context, QqSlot, 1, is_proxy_sync_pending=True)
    env.llbot[1].default.phase = LlbotInstancePhase.STOPPED
    async with _sidecars(env):
        await context.slots.converge_instances()
    assert _phase(env) == LlbotInstancePhase.STOPPED


# ---------- M2：暂停与禁用在容器重启后仍然有效 ----------


@pytest.mark.parametrize("cause", ["suspended", "disabled_user"])
async def test_suspension_survives_a_container_restart(slot_env, make_slot_user, cause) -> None:
    env = slot_env(1)
    context = await env.open_context()
    user = await make_slot_user(context, 1, username="alice", start=True)
    if cause == "suspended":
        await context.slots.suspend(1)
    else:
        await _set(context, AppUser, user.id, status=UserStatus.DISABLED)
        await context.slots.on_user_disabled(user.id)
    assert (await _slot(context)).state == SlotState.SUSPENDED
    env.llbot[1].reboot()
    assert _phase(env) == LlbotInstancePhase.STOPPED


@pytest.mark.parametrize(
    ("state", "fault"),
    [
        (SlotState.SUSPENDED, None),
        (SlotState.FREE, None),
        (SlotState.DISABLED, None),
        (SlotState.RECLAIMING, SlotFault.RECLAIM_FAILED),
        (SlotState.PROVISIONING, SlotFault.PROVISION_FAILED),
        (SlotState.ASSIGNED, SlotFault.MANIFEST_MISSING),
        (SlotState.ASSIGNED, SlotFault.EGRESS_REMOVED),
    ],
)
async def test_converge_stops_what_should_not_run(slot_env, make_slot_user, state, fault) -> None:
    """容器数据是旧的或被手动启动过：不该运行的实例停掉，并关掉自动启动。"""
    env = slot_env(1)
    context = await env.open_context()
    if state in (SlotState.FREE, SlotState.DISABLED):
        await _set(context, QqSlot, 1, state=state)
    else:
        await make_slot_user(context, 1, username="alice")
        await _set(context, QqSlot, 1, state=state, fault=fault)
    assert env.llbot[1].default.autostart and _phase(env) == LlbotInstancePhase.RUNNING
    await context.slots.converge_instances()
    assert _phase(env) == LlbotInstancePhase.STOPPED and not env.llbot[1].default.autostart
    count = len(env.llbot[1].requests)
    await context.slots.converge_instances()
    # 已经一致时只读一次实例列表
    assert env.llbot[1].requests[count:] == ["GET /api/manager/instances"]


async def test_converge_leaves_legacy_and_unreachable_slots(slot_env, make_user, make_slot_user, caplog) -> None:
    env = slot_env(2)
    context = await env.open_context()
    owner = await make_user(username="owner")
    await bind_legacy_slot(context, owner.id)
    await make_slot_user(context, 1, username="alice")
    await _set(context, QqSlot, 1, state=SlotState.SUSPENDED)
    env.llbot[1].is_down = True
    await context.slots.converge_instances()
    assert env.llbot[LEGACY_SLOT_ID].requests == []
    assert "slot instance not checked, slot_id=1" in caplog.text
    # 一个连不上，不影响其他槽位
    assert _phase(env, 2) == LlbotInstancePhase.STOPPED
    env.llbot[1].is_down = False
    await context.slots.converge_instances()
    assert _phase(env) == LlbotInstancePhase.STOPPED


async def test_provision_and_reclaim_leave_autostart_off(slot_env, make_user) -> None:
    env = slot_env(1)
    context = await env.open_context()
    user = await make_user(username="alice")
    async with _sidecars(env):
        await context.slots.request_slot(user.id)
        await context.slots.wait_idle()
        assert (await _slot(context)).state == SlotState.ASSIGNED
        assert not env.llbot[1].default.autostart and _phase(env) == LlbotInstancePhase.RUNNING
        await context.slots.reclaim(1, reason=SlotReleaseReason.ADMIN)
        await context.slots.wait_idle()
    assert (await _slot(context)).state == SlotState.FREE
    env.llbot[1].reboot()
    assert _phase(env) == LlbotInstancePhase.STOPPED


# ---------- M3：没清理干净的槽位 ----------


async def test_uncleaned_slot_stays_uncleaned_across_the_manifest(slot_env, make_user, make_slot_user) -> None:
    env = slot_env(1)
    context = await env.open_context()
    user = await make_slot_user(context, 1, username="alice")
    env.llbot[1].sign_in(UIN)
    env.llbot[1].is_down = True
    await context.slots.release_for_user(user.id, reason=SlotReleaseReason.USER_DELETED)
    await context.slots.wait_idle()
    await _set(context, QqSlot, 1, user_id=None)
    assert (await _slot(context)).fault == SlotFault.RECLAIM_FAILED

    report = await _sync(context, [])
    assert (report.removed, report.missing) == ((), (1,))
    await _sync(context, env.specs)
    slot = await _slot(context)
    assert (slot.state, slot.fault) == (SlotState.RECLAIMING, None)
    # 清理完成、通过校验之后才空闲
    env.llbot[1].is_down = False
    session_file = env.specs[0].data_dir / PROTOCOL_DATA_DIR / f"qq-session-{UIN}.json"
    assert session_file.exists()
    await context.slots.reconcile()
    await context.slots.wait_idle()
    assert (await _slot(context)).state == SlotState.FREE and not session_file.exists()


async def test_new_slot_with_leftover_messages_is_cleaned_first(slot_env, make_user) -> None:
    """库里没有记录、数据目录却有上一个人的消息库（没有会话，登录状态看不出来）。"""
    env = slot_env(1)
    database = env.specs[0].data_dir / PROTOCOL_DATA_DIR / "database" / f"{UIN}.v3.db"
    database.parent.mkdir(parents=True)
    database.write_text("old messages", encoding="utf-8")
    context = await env.open_context()
    assert (await _slot(context)).state == SlotState.RECLAIMING
    user = await make_user(username="alice")
    async with _sidecars(env):
        await context.slots.request_slot(user.id)
        await context.slots.reconcile()
        await context.slots.wait_idle()
    slot = await _slot(context)
    assert (slot.state, slot.user_id) == (SlotState.ASSIGNED, user.id) and not database.exists()


async def test_provisioning_refuses_leftover_messages(slot_env, make_user) -> None:
    env = slot_env(1)
    context = await env.open_context()
    database = env.specs[0].data_dir / PROTOCOL_DATA_DIR / "database" / f"{UIN}.v3.db"
    database.parent.mkdir(parents=True)
    database.write_text("old messages", encoding="utf-8")
    user = await make_user(username="alice")
    async with _sidecars(env):
        await context.slots.request_slot(user.id)
        await context.slots.wait_idle()
    slot = await _slot(context)
    assert (slot.state, slot.fault) == (SlotState.PROVISIONING, SlotFault.PROVISION_FAILED)


# ---------- L2：恢复 ----------


async def test_concurrent_resumes_start_the_instance_once(slot_env, make_slot_user) -> None:
    env = slot_env(1)
    context = await env.open_context()
    user = await make_slot_user(context, 1, username="alice")
    await context.slots.suspend(1)
    env.llbot[1].startup_not_ready_calls = NEVER_READY
    async with _sidecars(env):
        results = await asyncio.gather(*(context.slots.resume(user.id) for _ in range(4)), return_exceptions=True)
    assert env.llbot[1].requests.count(START) == 1
    assert [type(result) for result in results].count(SlotBusyError) == 3
    assert [type(result) for result in results].count(SlotOperationError) == 1


# ---------- L3：回收分配失败的槽位 ----------


async def test_reclaimed_failure_goes_to_the_next_in_line(slot_env, make_user) -> None:
    env = slot_env(1)
    context = await env.open_context()
    first, second = await make_user(username="alice"), await make_user(username="bob")
    env.llbot[1].failures[("POST", f"{INSTANCE}/restart")] = FAILURE
    async with _sidecars(env):
        await context.slots.request_slot(first.id)
        await context.slots.wait_idle()
        assert (await _slot(context)).fault == SlotFault.PROVISION_FAILED
        await context.slots.request_slot(second.id)
        env.llbot[1].failures.clear()
        await context.slots.reclaim(1, reason=SlotReleaseReason.ADMIN)
        await context.slots.wait_idle()
    assert (await _slot(context)).user_id == second.id
    assert (await context.slots.view_for_user(first.id)).queue_position is None


async def test_reclaim_checks_the_expected_occupant(slot_env, make_slot_user) -> None:
    env = slot_env(1)
    context = await env.open_context()
    user = await make_slot_user(context, 1, username="alice")
    for expected in (user.id + 1, None):
        with pytest.raises(SlotOccupantChangedError):
            await context.slots.reclaim(1, reason=SlotReleaseReason.ADMIN, expected_user_id=expected)
    assert (await _slot(context)).state == SlotState.ASSIGNED
    await context.slots.reclaim(1, reason=SlotReleaseReason.ADMIN, expected_user_id=user.id)
    assert (await _slot(context)).state == SlotState.RECLAIMING


# ---------- L4：边车目录里的代理口令 ----------


async def test_proxy_config_is_removed_with_the_sidecar(slot_env, make_slot_user) -> None:
    env = slot_env(1)
    context = await env.open_context()
    user = await make_slot_user(context, 1, username="alice")
    config = env.specs[0].egress_dir / EGRESS_CONFIG_NAME
    async with _sidecars(env):
        await context.user_settings.update_proxy(user.id, PROXY)
    assert config.exists()
    without_sidecar = [replace(env.specs[0], egress_dir=None)]
    await _sync(context, without_sidecar)
    assert not config.exists()

    # 旧版本已经留下的：没有占用者的槽位重新带上边车时删掉
    await _set(context, QqSlot, 1, user_id=None, state=SlotState.FREE, fault=None)
    config.write_text(f"mode=proxy\nproxy={PROXY}\n", encoding="utf-8")
    await _sync(context, env.specs)
    assert not config.exists()


async def test_occupied_slot_gaining_a_sidecar_gets_its_config(slot_env, make_slot_user) -> None:
    """新边车没有配置时断网：清单同步后标记待同步，由对账写好。"""
    env = slot_env(1)
    context = await env.open_context()
    await _sync(context, [replace(env.specs[0], egress_dir=None)])
    await make_slot_user(context, 1, username="alice")
    await _sync(context, env.specs)
    assert (await _slot(context)).is_proxy_sync_pending
    async with _sidecars(env):
        await context.slots.reconcile()
    assert (env.specs[0].egress_dir / EGRESS_CONFIG_NAME).read_bytes() == b"mode=direct\n"
    assert not (await _slot(context)).is_proxy_sync_pending


# ---------- L5：暂停过程中对账 ----------


async def test_reconcile_during_suspend_leaves_no_runtime(slot_env, make_slot_user, monkeypatch) -> None:
    env = slot_env(1)
    context = await env.open_context()
    user = await make_slot_user(context, 1, username="alice", start=True)
    gateway = await context.slots._gateways.for_slot(1)
    stop = gateway.stop_instance

    async def stop_while_reconciling(name: str):
        assert runtime_of(context, user.id) is None
        await context.slots.reconcile()
        return await stop(name)

    monkeypatch.setattr(gateway, "stop_instance", stop_while_reconciling)
    await context.slots.suspend(1)
    assert (await _slot(context)).state == SlotState.SUSPENDED and runtime_of(context, user.id) is None


async def test_missing_runtime_is_still_restored(slot_env, make_slot_user) -> None:
    context = await slot_env(1).open_context()
    user = await make_slot_user(context, 1, username="alice")
    await context.slots.reconcile()
    assert runtime_of(context, user.id) is not None
