"""托管开关：关闭时普通用户不能开通、排队不分配；已有的槽位、恢复、回收与管理员手动分配照常。"""

import pytest

from note_cue.consts.slot_consts import LEGACY_SLOT_ID, SlotReleaseReason, SlotRequestOutcome, SlotState
from note_cue.dao import qq_slot_dao
from note_cue.service.slot_service import HostedSlotsClosedError
from tests.fakes_llbot import bind_legacy_slot, runtime_of


async def _states(context) -> dict[int, tuple[str, int | None]]:
    async with context.session_factory() as session:
        return {slot.id: (slot.state, slot.user_id) for slot in await qq_slot_dao.list_slots(session)}


async def test_closed_site_refuses_requests(slot_env, make_user) -> None:
    context = await slot_env(1).open_context(is_hosted_open=False)
    user = await make_user()
    with pytest.raises(HostedSlotsClosedError):
        await context.slots.request_slot(user.id)
    views = await context.slots.views_for_user(user.id)
    assert views.queue_position is None and not views.can_request
    assert (await _states(context))[1] == (SlotState.FREE, None)


async def test_queue_waits_while_closed(slot_env, make_user, make_slot_user) -> None:
    context = await slot_env(1, has_egress=False).open_context()
    await make_slot_user(context, 1)
    waiting = await make_user()
    assert await context.slots.request_slot(waiting.id) == SlotRequestOutcome.QUEUED

    await context.system_settings.set_hosted_slots_enabled(False)
    await context.slots.reclaim(1, reason=SlotReleaseReason.ADMIN)
    await context.slots.wait_idle()
    # 回收照常完成，空出来的槽位不分配，排队的位置保留
    assert await context.slots.process_queue() == 0
    assert (await _states(context))[1] == (SlotState.FREE, None)
    assert (await context.slots.view_for_user(waiting.id)).queue_position == 1

    await context.system_settings.set_hosted_slots_enabled(True)
    assert await context.slots.process_queue() == 1
    await context.slots.wait_idle()
    assert (await _states(context))[1] == (SlotState.ASSIGNED, waiting.id)


async def test_queued_user_can_leave_while_closed(slot_env, make_user) -> None:
    context = await slot_env(0).open_context()
    user = await make_user()
    await context.slots.request_slot(user.id)
    await context.system_settings.set_hosted_slots_enabled(False)
    assert await context.slots.cancel_request(user.id)


async def test_existing_slots_and_admin_assignment_are_unaffected(slot_env, make_user, make_slot_user) -> None:
    context = await slot_env(2, has_egress=False).open_context(is_hosted_open=False)
    holder, chosen, owner = await make_slot_user(context, 1, start=True), await make_user(), await make_user()
    await bind_legacy_slot(context, owner.id)
    assert runtime_of(context, holder.id) is not None
    await context.slots.suspend(1)
    await context.slots.resume(holder.id)
    await context.slots.assign(2, chosen.id)
    await context.slots.wait_idle()
    states = await _states(context)
    assert states == {
        LEGACY_SLOT_ID: (SlotState.ASSIGNED, owner.id),
        1: (SlotState.ASSIGNED, holder.id),
        2: (SlotState.ASSIGNED, chosen.id),
    }
    assert all(runtime_of(context, user.id) is not None for user in (holder, chosen, owner))
