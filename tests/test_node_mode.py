"""节点模式下的槽位：整台服务器的总数上限、不使用 0 号槽位、忽略托管开关。"""

import asyncio

import pytest

from note_cue.consts import slot_consts
from note_cue.consts.setting_consts import SystemSettingKey
from note_cue.consts.slot_consts import (
    LEGACY_SLOT_ID,
    MAX_ACCOUNT_SLOTS,
    MIN_SLOT_ORDINAL,
    NODE_SLOT_LIMIT,
    SlotRequestOutcome,
    SlotState,
)
from note_cue.dao import app_setting_dao, qq_slot_dao, user_qq_dao
from note_cue.service.errors import InvalidInputError
from tests.fakes_llbot import bind_legacy_slot

NODE = {"node_mode": True}
GROUP_ID = 900000001
SELF_ID = 800000001


async def _slots(context) -> dict:
    async with context.session_factory() as session:
        return {slot.id: slot for slot in await qq_slot_dao.list_slots(session)}


@pytest.mark.parametrize("is_node", [True, False])
async def test_total_limit_across_accounts(slot_env, make_user, is_node) -> None:
    """清单在启动时已限制为 3 个；这里直接同步 4 个，只验证占用时的那次核对。"""
    context = await slot_env(NODE_SLOT_LIMIT + 1, has_egress=False).open_context(
        settings_overrides={"node_mode": is_node}
    )
    users = [await make_user() for _ in range(NODE_SLOT_LIMIT + 1)]
    outcomes = await asyncio.gather(*(context.slots.request_slot(user.id) for user in users))
    await context.slots.wait_idle()
    expected = NODE_SLOT_LIMIT if is_node else NODE_SLOT_LIMIT + 1
    assert outcomes.count(SlotRequestOutcome.ASSIGNED) == expected
    slots = await _slots(context)
    assert [slot.state for slot in slots.values()].count(SlotState.ASSIGNED) == expected
    if is_node:
        [spare] = [slot.id for slot in slots.values() if slot.state == SlotState.FREE]
        # 管理员手动分配也受总数限制；没分到的人仍在排队
        loser = users[outcomes.index(SlotRequestOutcome.QUEUED)]
        with pytest.raises(InvalidInputError):
            await context.slots.assign(spare, loser.id)
        assert (await context.slots.view_for_user(loser.id)).queue_position == 1


async def test_legacy_slot_is_unbound_and_never_contacted(slot_env, owner_user) -> None:
    env = slot_env(1, has_egress=False)
    hosted = await env.open_context()
    await bind_legacy_slot(hosted, owner_user.id)
    async with hosted.session_factory() as session:
        account = await user_qq_dao.ensure_account(session, owner_user.id, SELF_ID, 1)
        await qq_slot_dao.bind_user_qq(session, LEGACY_SLOT_ID, owner_user.id, account.id, 1)
        await user_qq_dao.replace_joined_groups(session, account.id, [GROUP_ID], 1)
        await app_setting_dao.upsert_value(session, SystemSettingKey.INITIAL_OWNER_ID, str(owner_user.id), 1)
        await session.commit()
    await hosted.close()
    env.llbot[LEGACY_SLOT_ID].requests.clear()

    node = await env.open_context(settings_overrides=NODE, is_hosted_open=False)
    legacy = (await _slots(node))[LEGACY_SLOT_ID]
    assert (legacy.state, legacy.user_id, legacy.ordinal, legacy.user_qq_id) == (SlotState.DISABLED, None, None, None)
    async with node.session_factory() as session:
        assert await user_qq_dao.map_group_seqs(session, owner_user.id) == {}
    assert await node.tenants.start_all() == 0

    # owner 从 1 号开始用，不受托管开关限制
    assert await node.slots.request_slot(owner_user.id) == SlotRequestOutcome.ASSIGNED
    await node.slots.wait_idle()
    await node.slots.converge_instances()
    await node.slots.reconcile()
    first = (await _slots(node))[1]
    assert (first.state, first.user_id, first.ordinal) == (SlotState.ASSIGNED, owner_user.id, MIN_SLOT_ORDINAL)
    assert [runtime.slot_id for runtime in node.tenants.for_user(owner_user.id)] == [1]
    assert env.llbot[LEGACY_SLOT_ID].requests == []


async def test_missing_legacy_row_is_created_unbound(slot_env, owner_user) -> None:
    env = slot_env(0)
    context = await env.open_context()
    async with context.session_factory() as session:
        await session.delete(await qq_slot_dao.get_slot(session, LEGACY_SLOT_ID))
        await app_setting_dao.upsert_value(session, SystemSettingKey.INITIAL_OWNER_ID, str(owner_user.id), 1)
        await session.commit()
    node = await env.open_context(settings_overrides=NODE)
    legacy = (await _slots(node))[LEGACY_SLOT_ID]
    assert (legacy.state, legacy.user_id) == (SlotState.DISABLED, None)


async def test_owner_opens_every_slot(slot_env, owner_user, monkeypatch) -> None:
    """总闸放开之后：节点默认每个账号 3 个，一次开一个。"""
    monkeypatch.setattr(slot_consts, "ACCOUNT_SLOT_LIMIT_CAP", MAX_ACCOUNT_SLOTS)
    context = await slot_env(NODE_SLOT_LIMIT, has_egress=False).open_context(
        settings_overrides=NODE, is_hosted_open=False
    )
    for _ in range(NODE_SLOT_LIMIT):
        assert await context.slots.request_slot(owner_user.id) == SlotRequestOutcome.ASSIGNED
        await context.slots.wait_idle()
    assert await context.slots.request_slot(owner_user.id) == SlotRequestOutcome.ALREADY_HAS_SLOT
    views = await context.slots.views_for_user(owner_user.id)
    assert [view.ordinal for view in views.slots] == [1, 2, 3] and not views.can_request
