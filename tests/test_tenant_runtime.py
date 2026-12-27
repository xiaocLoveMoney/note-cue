"""用户运行时与登记处：监听任务崩溃后重连、停止时的收尾与限时、启停的边界、在线记录。"""

import asyncio
import json
import logging
import secrets
from collections.abc import Callable
from typing import Any

import pyotp
import pytest
from sqlalchemy import func, select, update
from websockets.asyncio.server import ServerConnection, serve

from note_cue.consts.auth_consts import UserStatus
from note_cue.consts.onebot_consts import RECONNECT_BACKOFF_FACTOR
from note_cue.consts.slot_consts import SlotRequestOutcome, SlotState
from note_cue.dao import qq_slot_dao
from note_cue.manager.onebot_client import ConnectedHandler, EventHandler, OneBotClient
from note_cue.model.orm import AppUser, QqSlot, RawMessage
from note_cue.service import tenant_runtime
from note_cue.service.account_data_service import DeleteRequest, DeleteResult
from note_cue.service.ingest_service import IngestService
from note_cue.service.user_admin_service import Reauth
from tests.fakes import TestUser
from tests.fakes_llbot import runtime_of, start_runtime_of
from tests.onebot_process import mock_process

LOOPBACK = "127.0.0.1"
WAIT_SECONDS = 15
POLL_SECONDS = 0.02
FAST_RETRY_SECONDS = 0.01
SHORT_GRACE_SECONDS = 0.2
SELF_ID = 800000101
LISTENER_PREFIX = "onebot-listener-"


async def wait_until(condition: Callable[[], bool]) -> None:
    """等条件成立，超时报错。"""
    async with asyncio.timeout(WAIT_SECONDS):
        while not condition():
            await asyncio.sleep(POLL_SECONDS)


def listener_tasks() -> list[asyncio.Task[Any]]:
    return [task for task in asyncio.all_tasks() if task.get_name().startswith(LISTENER_PREFIX)]


class CrashingClient(OneBotClient):
    """头几次 ``run`` 抛预期之外的异常，之后空转。"""

    def __init__(self, crashes: int) -> None:
        super().__init__("ws://crashing.invalid:1")
        self.crashes = crashes
        self.runs = 0

    async def run(self, on_event: EventHandler, on_connected: ConnectedHandler | None = None) -> None:
        self.runs += 1
        if self.runs <= self.crashes:
            raise ImportError("python-socks is required")
        await asyncio.Event().wait()


async def test_crashed_listener_retries_with_backoff(slot_env, make_slot_user, monkeypatch, caplog) -> None:
    client = CrashingClient(crashes=3)
    monkeypatch.setattr(tenant_runtime, "create_onebot_client", lambda _url, _token: client)
    monkeypatch.setattr(tenant_runtime, "RECONNECT_INITIAL_DELAY_SECONDS", FAST_RETRY_SECONDS)
    delays: list[float] = []
    original_sleep = asyncio.sleep

    async def record_sleep(delay: float) -> None:
        task = asyncio.current_task()
        if task is not None and task.get_name().startswith(LISTENER_PREFIX):
            delays.append(delay)
        await original_sleep(delay)

    monkeypatch.setattr(tenant_runtime.asyncio, "sleep", record_sleep)
    context = await slot_env(1).open_context()
    user = await make_slot_user(context, 1, start=True)
    await wait_until(lambda: client.runs == 4)
    assert delays == [FAST_RETRY_SECONDS * RECONNECT_BACKOFF_FACTOR**n for n in range(3)]
    assert caplog.text.count(f"onebot listener crashed, user_id={user.id}") == 3
    await context.tenants.stop_user(user.id)
    assert listener_tasks() == []


async def _raw_count(context, user_id: int) -> int:
    async with context.session_factory() as session:
        statement = select(func.count()).select_from(RawMessage).where(RawMessage.user_id == user_id)
        return await session.scalar(statement)


GROUP_ID = 900000001
BURST = 20


def _group_event(index: int) -> dict[str, Any]:
    return {
        "post_type": "message",
        "message_type": "group",
        "group_id": GROUP_ID,
        "message_id": index,
        "user_id": 1,
        "sender": {"user_id": 1, "nickname": "n"},
        "message": [
            {"type": "at", "data": {"qq": "all"}},
            {"type": "text", "data": {"text": f"第 {index} 条：周五交材料"}},
        ],
    }


async def _bursting_onebot(ws: ServerConnection) -> None:
    """应答初始化动作；取公告（初始化的最后一步）之后一口气推一批群消息。"""
    data = {"get_login_info": {"user_id": SELF_ID}, "get_group_list": [{"group_id": GROUP_ID, "group_name": "g"}]}
    async for raw in ws:
        request = json.loads(raw)
        action = request["action"]
        result = data.get(action, {"messages": []} if "history" in action else [])
        await ws.send(json.dumps({"status": "ok", "retcode": 0, "data": result, "echo": request["echo"]}))
        if "notice" in action:
            for index in range(BURST):
                await ws.send(json.dumps(_group_event(index)))


async def _start_bursting(slot_env, make_slot_user, server) -> tuple[Any, Any]:
    port = server.sockets[0].getsockname()[1]
    context = await slot_env(1, onebot_ws_urls={1: f"ws://{LOOPBACK}:{port}"}).open_context()
    return context, await make_slot_user(context, 1, start=True)


async def test_stop_drains_received_events(slot_env, make_slot_user, monkeypatch) -> None:
    """停止时已收到、还在排队的消息落完库才返回。"""
    original = IngestService.ingest_event
    seen = asyncio.Event()

    async def slow_ingest(self: IngestService, event: dict[str, Any]) -> int | None:
        seen.set()
        await asyncio.sleep(FAST_RETRY_SECONDS)
        return await original(self, event)

    monkeypatch.setattr(IngestService, "ingest_event", slow_ingest)
    async with serve(_bursting_onebot, LOOPBACK, 0) as server:
        context, user = await _start_bursting(slot_env, make_slot_user, server)
        await asyncio.wait_for(seen.wait(), WAIT_SECONDS)
        await context.tenants.stop_user(user.id)
        assert await _raw_count(context, user.id) == BURST
        assert listener_tasks() == []


async def test_stop_is_bounded_when_handler_hangs(slot_env, make_slot_user, monkeypatch) -> None:
    monkeypatch.setattr(tenant_runtime, "LISTENER_STOP_GRACE_SECONDS", SHORT_GRACE_SECONDS)
    seen = asyncio.Event()

    async def hanging_ingest(_self: IngestService, _event: dict[str, Any]) -> None:
        seen.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(IngestService, "ingest_event", hanging_ingest)
    before = asyncio.all_tasks()
    async with serve(_bursting_onebot, LOOPBACK, 0) as server:
        context, _ = await _start_bursting(slot_env, make_slot_user, server)
        await asyncio.wait_for(seen.wait(), WAIT_SECONDS)
        async with asyncio.timeout(SHORT_GRACE_SECONDS * 10):
            await context.tenants.aclose()
    await wait_until(lambda: asyncio.all_tasks() <= before)


async def test_cancelled_stop_leaves_no_listener(slot_env, make_slot_user, monkeypatch) -> None:
    """发起停止的请求中途被取消（如浏览器断开），监听任务也不能留下。"""
    context = await slot_env(1).open_context()
    user = await make_slot_user(context, 1, start=True)
    runtime = context.tenants.require(user.id)

    async def hang() -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(runtime.onebot, "stop", hang)
    stopping = asyncio.create_task(context.tenants.stop_user(user.id))
    await wait_until(lambda: runtime_of(context, user.id) is None)
    stopping.cancel()
    await asyncio.wait([stopping])
    assert stopping.cancelled() and listener_tasks() == []


async def test_cleanup_failure_does_not_block_restart(slot_env, make_slot_user, monkeypatch, caplog) -> None:
    context = await slot_env(1).open_context()
    user = await make_slot_user(context, 1, start=True)
    old = context.tenants.require(user.id)

    async def broken_close() -> None:
        raise RuntimeError("disk full")

    monkeypatch.setattr(old.ingest, "close", broken_close)
    new = await start_runtime_of(context, user.id)
    assert new is not None and new is not old and runtime_of(context, user.id) is new
    assert "tenant runtime cleanup failed" in caplog.text and len(listener_tasks()) == 1


async def test_concurrent_starts_keep_one_runtime(slot_env, make_slot_user) -> None:
    context = await slot_env(1).open_context()
    user = await make_slot_user(context, 1)
    await asyncio.gather(*(start_runtime_of(context, user.id) for _ in range(5)))
    assert len(listener_tasks()) == 1
    await context.tenants.aclose()
    assert listener_tasks() == [] and await start_runtime_of(context, user.id) is None


@pytest.mark.parametrize("state", [SlotState.SUSPENDED, SlotState.RECLAIMING, SlotState.PROVISIONING])
async def test_start_follows_slot_state(slot_env, make_slot_user, state: SlotState) -> None:
    """R-4：槽位离开「已分配」后重启运行时只会停掉它；回到「已分配」后能建起来。"""
    context = await slot_env(1).open_context()
    user = await make_slot_user(context, 1, start=True)

    async def set_state(value: SlotState) -> None:
        async with context.session_factory() as session:
            await session.execute(update(QqSlot).where(QqSlot.id == 1).values(state=value))
            await session.commit()

    await set_state(state)
    assert await start_runtime_of(context, user.id) is None
    assert runtime_of(context, user.id) is None and listener_tasks() == []
    await set_state(SlotState.ASSIGNED)
    assert await start_runtime_of(context, user.id) is not None


async def test_disabled_user_gets_no_runtime(slot_env, make_slot_user) -> None:
    context = await slot_env(1).open_context()
    user = await make_slot_user(context, 1, start=True)
    async with context.session_factory() as session:
        await session.execute(update(AppUser).where(AppUser.id == user.id).values(status=UserStatus.DISABLED))
        await session.commit()
    assert await start_runtime_of(context, user.id) is None and await context.tenants.start_all() == 0


async def test_stop_disconnects_and_start_reconnects(slot_env, make_slot_user, allow_loopback_port) -> None:
    """R-4、R-5：停掉后不再连接；重新启动后重新连上；在线时间只记已连上的那个。"""
    async with mock_process(allow_loopback_port, "--self-id", str(SELF_ID)) as mock:
        context = await slot_env(2, onebot_ws_urls={1: mock.url}).open_context()
        online = await make_slot_user(context, 1, onebot_token=mock.token, start=True)
        offline = await make_slot_user(context, 2, start=True)
        tenants = context.tenants
        await wait_until(lambda: tenants.is_online(online.id))
        assert tenants.online_user_ids() == {online.id}
        assert await tenants.record_presence() == 1
        async with context.session_factory() as session:
            slots = {slot.user_id: slot for slot in await qq_slot_dao.list_slots(session)}
        assert slots[online.id].qq_last_online_at is not None and slots[offline.id].qq_last_online_at is None

        runtime = tenants.require(online.id)
        await tenants.stop_user(online.id)
        assert not runtime.onebot.is_connected and not tenants.is_online(online.id)
        assert await tenants.record_presence() == 0
        await start_runtime_of(context, online.id)
        await wait_until(lambda: tenants.is_online(online.id))


async def test_reconnect_is_offline_until_login_confirmed(slot_env, make_slot_user, allow_loopback_port) -> None:
    """重连后 QQ 可能已经掉线：拿到登录信息之前不算在线，也不刷新在线时间。"""
    async with mock_process(allow_loopback_port) as mock:
        context = await slot_env(1, onebot_ws_urls={1: mock.url}).open_context()
        user = await make_slot_user(context, 1, onebot_token=mock.token, start=True)
        runtime = context.tenants.require(user.id)
        await wait_until(lambda: runtime.is_connected)

        class LoggedOut:
            is_connected = True

            async def call(self, *_args: Any) -> dict[str, Any]:
                return {}

        with pytest.raises(ValueError, match="user_id"):
            await runtime.sync.on_connected(LoggedOut())
        assert not runtime.is_connected and await context.tenants.record_presence() == 0


async def test_running_job_timeout_and_cap(slot_env, make_slot_user, monkeypatch, caplog) -> None:
    """公告轮询走的 ``for_each_running``：同样有并发上限与单个用户的时限。"""
    count, cap = 4, 2
    context = await slot_env(count).open_context()
    users = [await make_slot_user(context, index + 1, start=True) for index in range(count)]
    tenants = context.tenants
    monkeypatch.setattr(tenants, "_max_concurrency", cap)
    monkeypatch.setattr(tenants, "_job_timeout_seconds", SHORT_GRACE_SECONDS)
    running, peak, done = 0, 0, []

    async def job(runtime) -> None:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        try:
            await asyncio.sleep(WAIT_SECONDS if runtime.user_id == users[0].id else FAST_RETRY_SECONDS)
            done.append(runtime.user_id)
        finally:
            running -= 1

    with caplog.at_level(logging.ERROR):
        await tenants.for_each_running(job, job_name="probe")
    assert peak == cap and sorted(done) == sorted(user.id for user in users[1:])
    assert f"timed out, job=probe, user_id={users[0].id}" in caplog.text


async def test_wrong_token_never_goes_online(slot_env, make_slot_user, allow_loopback_port) -> None:
    async with mock_process(allow_loopback_port) as mock:
        context = await slot_env(1, onebot_ws_urls={1: mock.url}).open_context()
        user = await make_slot_user(context, 1, onebot_token=secrets.token_urlsafe(), start=True)
        await asyncio.sleep(SHORT_GRACE_SECONDS * 2)
        assert not context.tenants.is_online(user.id)


# ---------- R-4：账号与槽位的动作带动运行时启停 ----------


async def _suspend(context, user: TestUser, _owner: TestUser) -> None:
    await context.slots.suspend(1)


async def _disable(context, user: TestUser, owner: TestUser) -> None:
    await context.user_admin.disable(owner, user.id)


async def _delete(context, user: TestUser, owner: TestUser) -> None:
    code = pyotp.TOTP(owner.totp_seed).now()
    await context.user_admin.delete_user(owner, user.id, Reauth(password=owner.password, totp_code=code))


async def _close_account(context, user: TestUser, _owner: TestUser) -> None:
    result = await context.account_data.delete_account(user, DeleteRequest(current=user.password, code=""))
    assert result == DeleteResult.DELETED


@pytest.mark.parametrize("action", [_suspend, _disable, _delete, _close_account])
async def test_account_and_slot_actions_stop_runtime(
    slot_env, make_slot_user, owner_user, allow_loopback_port, action
) -> None:
    """暂停、禁用、删除、注销之后运行时停掉、不再连 WS；此后不再有该用户的新数据。"""
    async with mock_process(allow_loopback_port) as mock:
        env = slot_env(1, onebot_ws_urls={1: mock.url})
        context = await env.open_context()
        user = await make_slot_user(context, 1, onebot_token=mock.token, start=True)
        runtime = context.tenants.require(user.id)
        await wait_until(lambda: runtime.is_connected)
        async with env.sidecars[1].run():
            await action(context, user, owner_user)
            assert runtime_of(context, user.id) is None and not runtime.onebot.is_connected
            assert listener_tasks() == []
            await context.slots.wait_idle()
        assert runtime_of(context, user.id) is None and listener_tasks() == []


async def test_provision_and_resume_build_runtime(slot_env, make_user) -> None:
    """分配完成、恢复之后运行时建起来。"""
    env = slot_env(1)
    context = await env.open_context()
    user = await make_user(username="newcomer")
    async with env.sidecars[1].run():
        assert await context.slots.request_slot(user.id) == SlotRequestOutcome.ASSIGNED
        await context.slots.wait_idle()
        first = runtime_of(context, user.id)
        assert first is not None and first.slot_id == 1
        await context.slots.suspend(1)
        assert runtime_of(context, user.id) is None
        await context.slots.resume(user.id)
        assert runtime_of(context, user.id) not in (None, first)
