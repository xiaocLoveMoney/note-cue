"""一个账号占几个槽位时的生命周期与出口：占用、排队、释放、禁用、转让、代理同步，以及一个出问题不影响其余的。

托管模式默认每个账号一个（由 ``test_slot_lifecycle`` 覆盖），这里按需调高系统默认配额。
"""

import asyncio
import contextlib
import json
import logging
import secrets
from collections.abc import AsyncIterator

import httpx
import pytest
from sqlalchemy import select

from note_cue.api.app import create_app
from note_cue.app_context import AppContext
from note_cue.consts.auth_consts import AuditAction, Role, UserStatus
from note_cue.consts.llbot_consts import LlbotInstancePhase
from note_cue.consts.quota_consts import QuotaKey
from note_cue.consts.setting_consts import UserSettingKey
from note_cue.consts.slot_consts import (
    LEGACY_SLOT_ID,
    SLOT_RECLAIM_NOTICE_DAYS,
    SidecarState,
    SlotFault,
    SlotReleaseReason,
    SlotRequestOutcome,
    SlotState,
)
from note_cue.consts.time_consts import MILLIS_PER_DAY
from note_cue.dao import app_setting_dao, qq_slot_dao, user_qq_dao, user_setting_dao
from note_cue.manager import egress_sidecar, llbot_client, mailer
from note_cue.manager.egress_sidecar import EGRESS_CONFIG_NAME
from note_cue.manager.mailer import SmtpConfig
from note_cue.model.orm import AppUser, AuditLog, QqSlot
from note_cue.service import slot_egress_service, slot_service
from note_cue.service.errors import InvalidInputError
from note_cue.service.slot_egress_service import SIDECAR_STATE_HINTS, SYNC_PENDING_HINT
from tests.conftest import TEST_BASE_URL
from tests.fakes import login_as
from tests.fakes_llbot import bind_legacy_slot

INSTANCE = "/api/manager/instances/default"
START, STOP, RESTART = (("POST", f"{INSTANCE}/{action}") for action in ("start", "stop", "restart"))
FAILURE = (500, "boom")
PROXY = "socks5h://9.9.9.9:1080"
PRIVATE_PROXY = "socks5://10.0.0.9:1080"
SELF_ID = 800000001
GROUP_ID = 900000001
IDLE_DAYS = 40
RECLAIM_DAYS = 30
ALL_SLOTS = (1, 2, 3)


@pytest.fixture(autouse=True)
def fast_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(egress_sidecar, "EGRESS_STATUS_POLL_SECONDS", 0.01)
    monkeypatch.setattr(slot_egress_service, "EGRESS_APPLY_TIMEOUT_SECONDS", 0.5)
    monkeypatch.setattr(llbot_client, "INSTANCE_READY_POLL_SECONDS", 0.001)
    monkeypatch.setattr(slot_service, "SLOT_READY_TIMEOUT_SECONDS", 0.5)


@contextlib.asynccontextmanager
async def _sidecars(env) -> AsyncIterator[None]:
    async with contextlib.AsyncExitStack() as stack:
        for sidecar in env.sidecars.values():
            await stack.enter_async_context(sidecar.run())
        yield


async def _set_limit(context: AppContext, limit: int) -> None:
    async with context.session_factory() as session:
        await app_setting_dao.upsert_value(session, QuotaKey.SLOT_LIMIT, str(limit), 1)
        await session.commit()


async def _slot(context: AppContext, slot_id: int) -> QqSlot:
    async with context.session_factory() as session:
        return await qq_slot_dao.get_slot(session, slot_id)


async def _states(context: AppContext) -> list[str]:
    async with context.session_factory() as session:
        return [slot.state for slot in await qq_slot_dao.list_slots(session) if slot.id != LEGACY_SLOT_ID]


async def _owned(context: AppContext, user_id: int) -> list[tuple[int, int]]:
    async with context.session_factory() as session:
        return [(slot.ordinal, slot.id) for slot in await qq_slot_dao.list_by_user(session, user_id)]


async def _set(context: AppContext, model: type, key: int, **values: object) -> None:
    async with context.session_factory() as session:
        row = await session.get(model, key)
        for name, value in values.items():
            setattr(row, name, value)
        await session.commit()


async def _details(context: AppContext, action: AuditAction) -> list[dict]:
    async with context.session_factory() as session:
        rows = await session.scalars(select(AuditLog.detail).where(AuditLog.action == action).order_by(AuditLog.id))
        return [json.loads(row) if isinstance(row, str) else row for row in rows]


async def _position(context: AppContext, user_id: int) -> int | None:
    return (await context.slots.views_for_user(user_id)).queue_position


def _config(env, slot_id: int) -> bytes:
    return (env.specs[slot_id - 1].egress_dir / EGRESS_CONFIG_NAME).read_bytes()


def _phase(env, slot_id: int) -> LlbotInstancePhase:
    return env.llbot[slot_id].default.phase


@pytest.fixture
def make_triple(make_slot_user):
    """一个账号占着 1–3 号槽位，位置依次是 1–3，运行时都已启动。"""

    async def _make(context: AppContext, **kwargs):
        user = await make_slot_user(context, 1, start=True, **kwargs)
        for slot_id in ALL_SLOTS[1:]:
            await make_slot_user(context, slot_id, user=user, start=True)
        return user

    return _make


# ---------- 占用与排队 ----------


async def test_concurrent_requests_never_exceed_the_limit(slot_env, make_user) -> None:
    context = await slot_env(4, has_egress=False).open_context()
    await _set_limit(context, 2)
    user = await make_user()
    await asyncio.gather(*(context.slots.request_slot(user.id) for _ in range(6)))
    await context.slots.wait_idle()
    for _ in range(2):
        await context.slots.request_slot(user.id)
    await context.slots.wait_idle()
    assert [ordinal for ordinal, _ in await _owned(context, user.id)] == [1, 2]
    assert await context.slots.request_slot(user.id) == SlotRequestOutcome.ALREADY_HAS_SLOT
    # 占满之后不会留下永远等不到的排队记录
    assert await _position(context, user.id) is None


async def test_one_request_takes_one_slot_while_provisioning(slot_env, make_user, monkeypatch) -> None:
    """陷阱 1：分配还没完成时反复跑队列，也只占一个。"""
    context = await slot_env(3, has_egress=False).open_context()
    await _set_limit(context, 3)
    user = await make_user()
    entered, release = asyncio.Event(), asyncio.Event()
    prepare = context.slots._prepare  # noqa: SLF001

    async def slow(slot: QqSlot, user_id: int) -> None:
        entered.set()
        await release.wait()
        await prepare(slot, user_id)

    monkeypatch.setattr(context.slots, "_prepare", slow)
    assert await context.slots.request_slot(user.id) == SlotRequestOutcome.ASSIGNED
    await entered.wait()
    assert [await context.slots.process_queue() for _ in range(3)] == [0, 0, 0]
    assert await _owned(context, user.id) == [(1, 1)] and await _position(context, user.id) is None
    release.set()
    await context.slots.wait_idle()
    assert await _states(context) == [SlotState.ASSIGNED, SlotState.FREE, SlotState.FREE]


async def test_finishing_one_slot_keeps_the_request_for_another(slot_env, make_user, monkeypatch) -> None:
    """第 1 个准备完成、恢复完成时，都不能把排着的第 2 个请求删掉。"""
    context = await slot_env(1, has_egress=False).open_context()
    await _set_limit(context, 2)
    user = await make_user()
    entered, release = asyncio.Event(), asyncio.Event()
    prepare = context.slots._prepare  # noqa: SLF001

    async def slow(slot: QqSlot, user_id: int) -> None:
        entered.set()
        await release.wait()
        await prepare(slot, user_id)

    monkeypatch.setattr(context.slots, "_prepare", slow)
    await context.slots.request_slot(user.id)
    await entered.wait()
    assert await context.slots.request_slot(user.id) == SlotRequestOutcome.QUEUED
    release.set()
    await context.slots.wait_idle()
    assert await _position(context, user.id) == 1
    await context.slots.suspend(1)
    await context.slots.resume(user.id, 1)
    assert await _position(context, user.id) == 1
    # 已有槽位的人也能取消排队
    assert await context.slots.cancel_request(user.id) and await _position(context, user.id) is None


async def test_lowered_limit_keeps_existing_slots(slot_env, make_user, make_slot_user) -> None:
    context = await slot_env(3, has_egress=False).open_context()
    await _set_limit(context, 3)
    user, other = await make_slot_user(context, 1), await make_user()
    await make_slot_user(context, 2, user=user)
    await make_slot_user(context, 3)
    assert await context.slots.request_slot(user.id) == SlotRequestOutcome.QUEUED
    assert await context.slots.request_slot(other.id) == SlotRequestOutcome.QUEUED
    await _set_limit(context, 1)
    await context.slots.reclaim(3, reason=SlotReleaseReason.ADMIN)
    await context.slots.wait_idle()
    # 已有的不动；排着的那次不再有效，轮到后面的人
    assert await _owned(context, user.id) == [(1, 1), (2, 2)] and await _position(context, user.id) is None
    assert await _owned(context, other.id) == [(1, 3)]
    with pytest.raises(InvalidInputError):
        await context.slots.assign(3, user.id)


async def test_admin_assignment_consumes_the_request(slot_env, make_user, make_slot_user) -> None:
    context = await slot_env(2, has_egress=False).open_context(is_hosted_open=False)
    await _set_limit(context, 2)
    user = await make_slot_user(context, 1)
    async with context.session_factory() as session:
        await qq_slot_dao.enqueue_request(session, user.id, 1)
        await session.commit()
    await context.slots.assign(2, user.id)
    assert await _position(context, user.id) is None
    await context.slots.wait_idle()
    assert await _owned(context, user.id) == [(1, 1), (2, 2)]


# ---------- 释放、回收 ----------


async def test_release_one_position(slot_env, make_triple, make_user) -> None:
    env = slot_env(3, has_egress=False)
    context = await env.open_context()
    await _set_limit(context, 3)
    user, stranger = await make_triple(context), await make_user()
    async with context.session_factory() as session:
        accounts = [await user_qq_dao.ensure_account(session, user.id, SELF_ID + n, 1) for n in range(3)]
        for slot_id, account in zip(ALL_SLOTS, accounts, strict=True):
            await qq_slot_dao.bind_user_qq(session, slot_id, user.id, account.id, 1)
            await user_qq_dao.replace_joined_groups(session, account.id, [GROUP_ID], 1)
        await session.commit()
    with pytest.raises(InvalidInputError):
        await context.slots.release(stranger.id, 2)
    assert await _states(context) == [SlotState.ASSIGNED] * 3

    await context.slots.release(user.id, 2)
    assert [runtime.ordinal for runtime in context.tenants.for_user(user.id)] == [1, 3]
    with pytest.raises(InvalidInputError):
        await context.slots.release(user.id, 2)
    await context.slots.wait_idle()
    assert await _owned(context, user.id) == [(1, 1), (3, 3)]
    assert env.llbot[1].requests == [] and env.llbot[3].requests == []
    details = await _details(context, AuditAction.SLOT_RECLAIM)
    assert {detail["reason"] for detail in details} == {SlotReleaseReason.USER_REQUEST}
    async with context.session_factory() as session:
        # 回收的那个 QQ 不再算在群里，档案保留
        assert await user_qq_dao.map_group_seqs(session, user.id) == {GROUP_ID: (1, 3)}
        assert len(await user_qq_dao.list_accounts(session, user.id)) == 3
    # 空出来的位置可以再用
    await context.slots.request_slot(user.id)
    await context.slots.wait_idle()
    assert await _owned(context, user.id) == [(1, 1), (2, 2), (3, 3)]


async def test_legacy_slot_cannot_be_released(slot_env, make_user) -> None:
    context = await slot_env(0).open_context()
    owner = await make_user()
    await bind_legacy_slot(context, owner.id)
    with pytest.raises(InvalidInputError):
        await context.slots.release(owner.id, 1)
    assert (await _slot(context, LEGACY_SLOT_ID)).state == SlotState.ASSIGNED


async def test_disabling_covers_all_even_if_one_fails(slot_env, make_triple) -> None:
    env = slot_env(3, has_egress=False)
    context = await env.open_context()
    user = await make_triple(context)
    env.llbot[1].failures[STOP] = FAILURE
    await _set(context, AppUser, user.id, status=UserStatus.DISABLED)
    await context.slots.on_user_disabled(user.id)
    assert await _states(context) == [SlotState.ASSIGNED, SlotState.SUSPENDED, SlotState.SUSPENDED]
    assert context.tenants.for_user(user.id) == ()
    env.llbot[1].failures.clear()
    await context.slots.reconcile()
    assert await _states(context) == [SlotState.SUSPENDED] * 3


async def test_unexpected_error_does_not_skip_the_rest(slot_env, make_triple, monkeypatch) -> None:
    context = await slot_env(3, has_egress=False).open_context()
    user = await make_triple(context)
    suspend = context.slots.suspend

    async def flaky(slot_id: int) -> None:
        if slot_id == 1:
            raise RuntimeError("unexpected")
        await suspend(slot_id)

    monkeypatch.setattr(context.slots, "suspend", flaky)
    await context.slots.on_user_disabled(user.id)
    assert await _states(context) == [SlotState.ASSIGNED, SlotState.SUSPENDED, SlotState.SUSPENDED]


async def test_deleting_covers_all_even_if_one_fails(slot_env, make_triple) -> None:
    env = slot_env(3, has_egress=False)
    context = await env.open_context()
    user = await make_triple(context)
    env.llbot[2].is_down = True
    await context.slots.release_for_user(user.id, reason=SlotReleaseReason.ACCOUNT_DELETED)
    assert context.tenants.for_user(user.id) == ()
    async with context.session_factory() as session:
        await session.delete(await session.get(AppUser, user.id))
        await session.commit()
    await context.slots.wait_idle()
    assert await _states(context) == [SlotState.FREE, SlotState.RECLAIMING, SlotState.FREE]
    assert (await _slot(context, 2)).fault == SlotFault.RECLAIM_FAILED


# ---------- 隔离、不活跃与回收邮件 ----------


async def test_failed_provisioning_leaves_the_others_alone(slot_env, make_slot_user) -> None:
    env = slot_env(2, has_egress=False)
    context = await env.open_context()
    await _set_limit(context, 2)
    user = await make_slot_user(context, 1, start=True)
    env.llbot[2].failures[RESTART] = FAILURE
    await context.slots.request_slot(user.id)
    await context.slots.wait_idle()
    first, second = await _slot(context, 1), await _slot(context, 2)
    assert (first.state, first.fault) == (SlotState.ASSIGNED, None)
    assert second.fault == SlotFault.PROVISION_FAILED
    assert [runtime.slot_id for runtime in context.tenants.for_user(user.id)] == [1]
    assert env.llbot[1].requests == []


async def test_inactivity_counts_each_slot_on_its_own(slot_env, make_slot_user) -> None:
    context = await slot_env(2, has_egress=False).open_context()
    await context.system_settings.set_slot_policy(IDLE_DAYS, RECLAIM_DAYS)
    now = context.slots._clock()  # noqa: SLF001
    old = now - (IDLE_DAYS + 1) * MILLIS_PER_DAY
    user = await make_slot_user(context, 1, start=True)
    await make_slot_user(context, 2, user=user, start=True)
    await _set(context, AppUser, user.id, last_login_at=old)
    await _set(context, QqSlot, 1, assigned_at=old, qq_last_online_at=now)
    await _set(context, QqSlot, 2, assigned_at=old, qq_last_online_at=old)
    assert (await context.slots.run_inactivity()).suspended == (2,)
    assert [runtime.slot_id for runtime in context.tenants.for_user(user.id)] == [1]
    await context.slots.resume(user.id, 2)
    assert [runtime.ordinal for runtime in context.tenants.for_user(user.id)] == [1, 2]


@pytest.mark.parametrize(
    ("label", "is_bound", "expected"),
    [
        ("小号", True, "小号（*0001，第 2 个位置）"),
        (None, True, "QQ 1（*0001，第 2 个位置）"),
        (None, False, "第 2 个位置"),
    ],
)
async def test_reclaim_mail_names_the_qq(slot_env, make_slot_user, monkeypatch, label, is_bound, expected) -> None:
    context = await slot_env(2, has_egress=False).open_context()
    user = await make_slot_user(context, 1)
    await make_slot_user(context, 2, user=user)
    await _set(context, AppUser, user.id, is_email_verified=True)
    if is_bound:
        async with context.session_factory() as session:
            account = await user_qq_dao.ensure_account(session, user.id, SELF_ID, 1)
            await user_qq_dao.set_label(session, user.id, account.seq, label, 1)
            await qq_slot_dao.bind_user_qq(session, 2, user.id, account.id, 1)
            await session.commit()
    await context.system_settings.set_slot_policy(IDLE_DAYS, RECLAIM_DAYS)
    sent = []

    async def config() -> SmtpConfig:
        return SmtpConfig("smtp.invalid", 465, "bot@smtp.invalid", secrets.token_hex(8))

    async def send(_: SmtpConfig, message) -> None:
        sent.append(message.get_content())

    monkeypatch.setattr(context.system_settings, "get_smtp_config", config)
    monkeypatch.setattr(mailer, "send_email", send)
    await context.slots.suspend(2)
    notice_at = (await _slot(context, 2)).suspended_at + (RECLAIM_DAYS - SLOT_RECLAIM_NOTICE_DAYS) * MILLIS_PER_DAY
    context.slots._clock = lambda: notice_at  # noqa: SLF001
    assert (await context.slots.run_inactivity()).warned == (2,)
    [body] = sent
    assert expected in body and str(SELF_ID) not in body


# ---------- Auth Token ----------


async def test_token_is_pushed_after_provisioning(slot_env, make_user, monkeypatch) -> None:
    env = slot_env(1, has_egress=False)
    context = await env.open_context()
    user = await make_user()
    pushed = []

    async def push(slot_id: int) -> bool:
        slot = await _slot(context, slot_id)
        assert context.gateways.slot_lock(slot_id).locked()
        pushed.append((slot_id, slot.state, slot.is_token_sync_pending, _phase(env, slot_id)))
        raise RuntimeError("unexpected")

    monkeypatch.setattr(context.qq_tokens, "push_to_slot", push)
    async with context.session_factory() as session:
        cipher = context.secret_box.for_user(user.id).encrypt(secrets.token_hex(8))
        await user_setting_dao.upsert_value(session, user.id, UserSettingKey.LLBOT_AUTH_TOKEN, cipher, 1)
        await session.commit()
    await context.slots.request_slot(user.id)
    await context.slots.wait_idle()
    # 先标上待下发再动手：中途退出也由核对任务补上；下发失败不影响槽位可用
    assert pushed == [(1, SlotState.ASSIGNED, True, LlbotInstancePhase.RUNNING)]
    assert len(context.tenants.for_user(user.id)) == 1


async def test_token_replaced_while_suspended_is_pushed_on_resume(slot_env, make_slot_user) -> None:
    """暂停期间换了 Token：恢复时立即换上，不等下一次核对。"""
    env = slot_env(2, has_egress=False)
    context = await env.open_context()
    user = await make_slot_user(context, 1, start=True)
    await make_slot_user(context, 2, user=user, start=True)
    await context.slots.suspend(2)
    token = secrets.token_hex(16)
    await context.qq_tokens.save(user.id, token)
    assert env.llbot[1].auth_token == token != env.llbot[2].auth_token
    assert (await _slot(context, 2)).is_token_sync_pending
    await context.slots.resume(user.id, 2)
    assert env.llbot[2].auth_token == token and not (await _slot(context, 2)).is_token_sync_pending


async def test_reconcile_retries_tokens_without_holding_locks(slot_env, make_slot_user, monkeypatch) -> None:
    context = await slot_env(1, has_egress=False).open_context()
    user = await make_slot_user(context, 1)
    calls = []

    async def retry() -> int:
        calls.append(context.gateways.slot_lock(1).locked())
        raise RuntimeError("unexpected")

    monkeypatch.setattr(context.qq_tokens, "retry_pending", retry)
    await context.slots.reconcile()
    assert calls == [False] and len(context.tenants.for_user(user.id)) == 1


# ---------- 出口 ----------


async def test_proxy_reaches_every_slot_and_failures_stay_local(slot_env, make_triple) -> None:
    env = slot_env(3)
    context = await env.open_context()
    user = await make_triple(context)
    env.sidecars[1].is_responding = False
    async with _sidecars(env):
        await context.user_settings.update_proxy(user.id, PROXY)
        assert [(await _slot(context, n)).is_proxy_sync_pending for n in ALL_SLOTS] == [True, False, False]
        # 哪个没生效就停哪个
        assert [_phase(env, n) for n in ALL_SLOTS] == [LlbotInstancePhase.STOPPED] + [LlbotInstancePhase.RUNNING] * 2
        assert all(b"mode=proxy" in _config(env, n) for n in (2, 3))
        views = await context.slot_egress.views_for_user(user.id)
        assert [view.ordinal for view in views] == [1, 2, 3]
        assert [view.is_healthy for view in views] == [False, True, True]
        env.sidecars[1].is_responding = True
        await context.slots.reconcile()
        assert _phase(env, 1) == LlbotInstancePhase.RUNNING
        await context.user_settings.clear_proxy(user.id)
    assert {_config(env, n) for n in ALL_SLOTS} == {b"mode=direct\n"}


async def test_unexpected_egress_error_does_not_skip_the_rest(slot_env, make_triple, monkeypatch) -> None:
    env = slot_env(3)
    context = await env.open_context()
    user = await make_triple(context)
    apply = context.slot_egress._apply_sidecar  # noqa: SLF001

    async def flaky(slot: QqSlot, user_id: int):
        if slot.id == 1:
            raise RuntimeError("unexpected")
        return await apply(slot, user_id)

    monkeypatch.setattr(context.slot_egress, "_apply_sidecar", flaky)
    async with _sidecars(env):
        await context.user_settings.update_proxy(user.id, PROXY)
    assert [(await _slot(context, n)).is_proxy_sync_pending for n in ALL_SLOTS] == [True, False, False]


async def test_transfer_rewrites_every_slot_of_both_sides(slot_env, make_triple, make_slot_user) -> None:
    """漏掉一个，原 owner 的那个 QQ 就能继续访问内网。"""
    env = slot_env(5)
    context = await env.open_context()
    old = await make_triple(context, role=Role.OWNER, username="old_owner")
    new = await make_slot_user(context, 4, username="new_owner")
    await make_slot_user(context, 5, user=new)
    async with _sidecars(env):
        await context.user_settings.update_proxy(old.id, PRIVATE_PROXY)
        await context.user_settings.update_proxy(new.id, PROXY)
        assert all(b"allow_private=1" in _config(env, n) for n in ALL_SLOTS)
        await _set(context, AppUser, old.id, role=Role.ADMIN)
        await _set(context, AppUser, new.id, role=Role.OWNER)
        # 1 号正被别的流程占着时，其余的不等它
        async with context.gateways.slot_lock(1):
            await context.slots.on_owner_transferred(old.id, new.id)
            async with asyncio.timeout(10):
                while any((env.specs[n - 1].egress_dir / EGRESS_CONFIG_NAME).exists() for n in (2, 3)):
                    await asyncio.sleep(0.01)
        await context.slots.wait_idle()
    for slot_id in ALL_SLOTS:
        assert not (env.specs[slot_id - 1].egress_dir / EGRESS_CONFIG_NAME).exists()
        assert _phase(env, slot_id) == LlbotInstancePhase.STOPPED
    assert all(b"allow_private=1" in _config(env, n) for n in (4, 5))


async def test_network_tab_lists_each_qq(slot_env, make_slot_user, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    env = slot_env(2)
    context = await env.open_context()
    user = await make_slot_user(context, 1)
    transport = httpx.ASGITransport(app=create_app(context))
    async with httpx.AsyncClient(transport=transport, base_url=TEST_BASE_URL) as client, _sidecars(env):
        await login_as(client, user)
        await context.user_settings.update_proxy(user.id, PROXY)
        page = (await client.get("/settings?tab=network")).text
        assert "data-slot-egress" not in page

        await make_slot_user(context, 2, user=user)
        async with context.session_factory() as session:
            account = await user_qq_dao.ensure_account(session, user.id, SELF_ID, 1)
            await user_qq_dao.set_label(session, user.id, account.seq, "<b>小号</b>", 1)
            await qq_slot_dao.bind_user_qq(session, 2, user.id, account.id, 1)
            await session.commit()
        env.sidecars[2].is_responding = False
        await context.user_settings.update_proxy(user.id, "socks5h://9.9.9.8:1080")
        page = (await client.get("/settings?tab=network")).text
    assert page.count("data-slot-egress") == 2
    assert SIDECAR_STATE_HINTS[SidecarState.ACTIVE] in page and "第 1 个位置" in page
    assert "&lt;b&gt;小号&lt;/b&gt;" in page and "*0001" in page and str(SELF_ID) not in page
    assert SYNC_PENDING_HINT in page or "QQ 的网络出口出了问题" in page
    assert str(SELF_ID) not in caplog.text
