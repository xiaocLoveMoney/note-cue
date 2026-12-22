"""Auth Token：按账号加密保存一份，逐个下发到名下的槽位；失败只标记那一个，由重试补上。

明文只允许出现在发给 LLBot 的请求里：库、日志、页面、审计都搜不到。
"""

import asyncio
import logging
import secrets
import time

import httpx
import pytest
from sqlalchemy import select

from note_cue.api.app import create_app
from note_cue.clock import now_millis
from note_cue.consts.auth_consts import Role, UserStatus
from note_cue.consts.setting_consts import SecretSource, UserSettingKey
from note_cue.consts.slot_consts import SlotFault, SlotState
from note_cue.dao import qq_slot_dao, user_setting_dao
from note_cue.manager.llbot_client import LlbotClient
from note_cue.model.orm import AppUser, AuditLog, QqSlot, UserSetting
from tests.conftest import TEST_BASE_URL
from tests.fakes import login_as

TOKEN_WRITE = ("POST", "/i/default/api/auth-token")
SLOT_COUNT = 3
HANG_SECONDS = 20
PROMPT_SECONDS = 5


def _new_token() -> str:
    return secrets.token_hex(16)


async def _pending(context) -> dict[int, bool]:
    async with context.session_factory() as session:
        return {slot.id: slot.is_token_sync_pending for slot in await qq_slot_dao.list_slots(session)}


async def _set_slot(context, slot_id: int, **values: object) -> None:
    async with context.session_factory() as session:
        slot = await session.get(QqSlot, slot_id)
        for name, value in values.items():
            setattr(slot, name, value)
        await session.commit()


@pytest.fixture
async def three(slot_env, make_slot_user):
    """alice 占着 1–3 号槽位（没有启动运行时），返回（环境, 上下文, alice）。"""
    env = slot_env(SLOT_COUNT)
    context = await env.open_context()
    alice = await make_slot_user(context, 1, username="alice", role=Role.USER)
    for slot_id in (2, 3):
        await make_slot_user(context, slot_id, user=alice)
    return env, context, alice


async def test_save_encrypts_once_and_pushes_to_every_slot(three, caplog) -> None:
    env, context, alice = three
    caplog.set_level(logging.DEBUG)
    assert await context.qq_tokens.source(alice.id) == SecretSource.UNSET
    token = _new_token()
    assert await context.qq_tokens.save(alice.id, token) == ()
    assert [env.llbot[slot_id].auth_token for slot_id in (1, 2, 3)] == [token] * SLOT_COUNT
    assert not any((await _pending(context)).values())
    assert await context.qq_tokens.source(alice.id) == SecretSource.DASHBOARD
    async with context.session_factory() as session:
        rows = list(await session.scalars(select(UserSetting).where(UserSetting.user_id == alice.id)))
        audits = list(await session.scalars(select(AuditLog)))
    assert [row.key for row in rows] == [UserSettingKey.LLBOT_AUTH_TOKEN] and token not in rows[0].value
    assert context.secret_box.for_user(alice.id).decrypt(rows[0].value) == token
    assert all(token not in repr(audit.detail) for audit in audits)
    assert token not in caplog.text


async def test_one_slot_failing_does_not_affect_the_others(three, caplog) -> None:
    env, context, alice = three
    token = _new_token()
    # LLBot 的报错里带着提交的内容：也不能进日志
    env.llbot[2].failures[TOKEN_WRITE] = (400, f"bad token {token}")
    assert await context.qq_tokens.save(alice.id, token) == (2,)
    assert [env.llbot[slot_id].auth_token for slot_id in (1, 2, 3)] == [token, "", token]
    assert await _pending(context) == {0: False, 1: False, 2: True, 3: False}
    assert await context.qq_tokens.retry_pending() == 0
    assert token not in caplog.text

    env.llbot[2].failures.clear()
    before = len(env.llbot[1].requests)
    assert await context.qq_tokens.retry_pending() == 1
    assert env.llbot[2].auth_token == token and not any((await _pending(context)).values())
    assert len(env.llbot[1].requests) == before


async def test_unreachable_slot_is_retried(three) -> None:
    env, context, alice = three
    env.llbot[3].is_down = True
    token = _new_token()
    assert await context.qq_tokens.save(alice.id, token) == (3,)
    env.llbot[3].is_down = False
    assert await context.qq_tokens.retry_pending() == 1 and env.llbot[3].auth_token == token


@pytest.mark.parametrize(
    ("values", "is_marked"),
    [
        ({"state": SlotState.SUSPENDED}, True),
        ({"state": SlotState.PROVISIONING}, True),
        ({"fault": SlotFault.PROVISION_FAILED}, True),
        ({"state": SlotState.RECLAIMING}, False),
    ],
)
async def test_slots_that_cannot_take_it_now(three, values: dict[str, object], is_marked: bool) -> None:
    """暂停、准备中、异常的槽位只做标记，不发请求；回到可用状态后由重试补上。回收中的不管。"""
    env, context, alice = three
    await _set_slot(context, 2, **values)
    token = _new_token()
    assert await context.qq_tokens.save(alice.id, token) == ((2,) if is_marked else ())
    assert env.llbot[2].requests == [] and (await _pending(context))[2] is is_marked
    assert await context.qq_tokens.retry_pending() == 0 and env.llbot[2].requests == []
    await _set_slot(context, 2, state=SlotState.ASSIGNED, fault=None)
    assert await context.qq_tokens.retry_pending() == int(is_marked)
    assert env.llbot[2].auth_token == (token if is_marked else "")


async def test_push_to_slot_runs_under_the_callers_lock(three) -> None:
    """分配流程持着锁调用：槽位还是准备中，也要下发；没有保存过时什么都不做。"""
    env, context, alice = three
    await _set_slot(context, 2, state=SlotState.PROVISIONING)
    async with context.gateways.slot_lock(2):
        assert await context.qq_tokens.push_to_slot(2) is False and env.llbot[2].requests == []
    token = _new_token()
    await context.qq_tokens.save(alice.id, token)
    async with context.gateways.slot_lock(2):
        assert await context.qq_tokens.push_to_slot(2) is True
    assert env.llbot[2].auth_token == token and not (await _pending(context))[2]


async def test_push_to_slot_marks_failure_without_raising(three) -> None:
    env, context, alice = three
    await context.qq_tokens.save(alice.id, _new_token())
    env.llbot[1].is_down = True
    assert await context.qq_tokens.push_to_slot(1) is False and (await _pending(context))[1]
    # 没有占用者、不存在的槽位
    assert await context.qq_tokens.push_to_slot(0) is False
    assert await context.qq_tokens.push_to_slot(99) is False


async def test_token_replaced_during_a_push_is_pushed_again(three, monkeypatch: pytest.MonkeyPatch) -> None:
    """下发到一半又换了 Token：先发完的那次不能把待下发标记清掉。"""
    env, context, alice = three
    await _set_slot(context, 1, state=SlotState.PROVISIONING)
    old, new = _new_token(), _new_token()
    await context.qq_tokens.save(alice.id, old)
    original = LlbotClient.set_auth_token

    async def replace_midway(client: LlbotClient, token: str) -> None:
        await original(client, token)
        monkeypatch.setattr(LlbotClient, "set_auth_token", original)
        await context.qq_tokens.save(alice.id, new)

    monkeypatch.setattr(LlbotClient, "set_auth_token", replace_midway)
    async with context.gateways.slot_lock(1):
        await context.qq_tokens.push_to_slot(1)
    assert (await _pending(context))[1]
    await _set_slot(context, 1, state=SlotState.ASSIGNED)
    assert await context.qq_tokens.retry_pending() == 1 and env.llbot[1].auth_token == new


class _HangingPushes:
    """LLBot 收下请求却一直不回。"""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.count = 0
        self.started = asyncio.Event()
        monkeypatch.setattr(LlbotClient, "set_auth_token", self._hang)

    async def _hang(self, _token: str) -> None:
        self.count += 1
        self.started.set()
        await asyncio.sleep(HANG_SECONDS)


async def _set_status(context, user_id: int, status: UserStatus) -> None:
    async with context.session_factory() as session:
        (await session.get(AppUser, user_id)).status = status
        await session.commit()


async def test_repeated_saves_do_not_queue_up_and_disabling_does_not_wait(three, monkeypatch) -> None:
    """一次下发卡住时，后来的提交只留标记、马上返回；这时禁用账号立即叫停下发，三个槽位都暂停。"""
    env, context, alice = three
    pushes = _HangingPushes(monkeypatch)
    first = asyncio.create_task(context.qq_tokens.save(alice.id, _new_token()))
    await pushes.started.wait()
    started_at = time.monotonic()
    later = await asyncio.gather(*(context.qq_tokens.save(alice.id, _new_token()) for _ in range(20)))
    assert later == [(1, 2, 3)] * len(later) and pushes.count == 1

    await _set_status(context, alice.id, UserStatus.DISABLED)
    await context.slots.on_user_disabled(alice.id)
    assert time.monotonic() - started_at < PROMPT_SECONDS
    assert await first == (1, 2, 3) and pushes.count == 1
    async with context.session_factory() as session:
        slots = await qq_slot_dao.list_by_user(session, alice.id)
    assert {slot.state for slot in slots} == {SlotState.SUSPENDED}
    pending = await _pending(context)
    assert all(pending[slot.id] for slot in slots)


async def test_disabled_account_is_not_pushed_to(three) -> None:
    """已经禁用、槽位还没来得及暂停：重试与分配流程都不下发；启用后照常补上。"""
    env, context, alice = three
    for slot_id in (1, 2, 3):
        env.llbot[slot_id].is_down = True
    token = _new_token()
    await context.qq_tokens.save(alice.id, token)
    for slot_id in (1, 2, 3):
        env.llbot[slot_id].is_down = False
    await _set_status(context, alice.id, UserStatus.DISABLED)
    assert await context.qq_tokens.retry_pending() == 0 and not await context.qq_tokens.push_to_slot(1)
    assert env.llbot[1].auth_token == ""
    await _set_status(context, alice.id, UserStatus.ACTIVE)
    assert await context.qq_tokens.retry_pending() == SLOT_COUNT and env.llbot[1].auth_token == token


async def test_interrupt_without_a_push_is_harmless(three) -> None:
    _, context, alice = three
    context.qq_tokens.interrupt([1, 2, 99])
    assert await context.qq_tokens.save(alice.id, _new_token()) == ()


async def test_clear_removes_only_the_saved_copy(three) -> None:
    env, context, alice = three
    token = _new_token()
    env.llbot[3].is_down = True
    await context.qq_tokens.save(alice.id, token)
    await context.qq_tokens.clear(alice.id)
    assert await context.qq_tokens.source(alice.id) == SecretSource.UNSET
    assert env.llbot[1].auth_token == token and not any((await _pending(context)).values())
    env.llbot[3].is_down = False
    assert await context.qq_tokens.retry_pending() == 0 and env.llbot[3].auth_token == ""


async def test_each_user_has_their_own_token(slot_env, make_slot_user) -> None:
    env = slot_env(2)
    context = await env.open_context()
    alice = await make_slot_user(context, 1, username="alice")
    bob = await make_slot_user(context, 2, username="bob")
    token = _new_token()
    await context.qq_tokens.save(alice.id, token)
    assert env.llbot[2].requests == [] and await context.qq_tokens.source(bob.id) == SecretSource.UNSET
    # 别人的密文搬过来也解不开：不下发，标为待下发
    async with context.session_factory() as session:
        cipher = await user_setting_dao.get_value(session, alice.id, UserSettingKey.LLBOT_AUTH_TOKEN)
        await user_setting_dao.upsert_value(session, bob.id, UserSettingKey.LLBOT_AUTH_TOKEN, cipher, now_millis())
        await session.commit()
    assert await context.qq_tokens.source(bob.id) == SecretSource.UNREADABLE
    assert await context.qq_tokens.push_to_slot(2) is False
    assert env.llbot[2].auth_token == "" and (await _pending(context))[2]


async def test_plaintext_is_not_in_any_page_or_export(three, make_user) -> None:
    """用户自己的页面与导出、管理端页面都搜不到明文与密文。"""
    _, context, alice = three
    admin = await make_user(role=Role.OWNER, username="owner_x")
    token = _new_token()
    await context.qq_tokens.save(alice.id, token)
    async with context.session_factory() as session:
        cipher = await user_setting_dao.get_value(session, alice.id, UserSettingKey.LLBOT_AUTH_TOKEN)
    transport = httpx.ASGITransport(app=create_app(context))
    checks = {
        alice: ("/qq", "/qq?slot=1", "/settings", "/account"),
        admin: ("/admin/users", f"/admin/users/{alice.id}", "/admin/slots", "/admin/audit"),
    }
    for user, paths in checks.items():
        async with httpx.AsyncClient(transport=transport, base_url=TEST_BASE_URL) as client:
            csrf = await login_as(client, user)
            for path in paths:
                response = await client.get(path)
                assert response.status_code == 200, path
                assert token not in response.text and cipher not in response.text, path
            if user is alice:
                response = await client.post("/account/export", data={"csrf_token": csrf})
                assert response.status_code == 200 and token not in response.text and cipher not in response.text
