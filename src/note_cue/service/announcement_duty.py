"""公告轮询的分工：同一账号的几个 QQ 同群时，只由一个在线的去拉公告。"""

from collections.abc import Callable, Mapping, Sequence

from note_cue.dao.user_qq_dao import GroupMember

IsSlotOnline = Callable[[int], bool]
"""槽位的 OneBot 是否已连上；``TenantRegistry.is_slot_online`` 满足。"""


def assigned_groups(
    group_ids: Sequence[int],
    members: Mapping[int, Sequence[GroupMember]],
    slot_id: int,
    is_slot_online: IsSlotOnline,
) -> list[int]:
    """从 ``group_ids`` 里挑出该由这个槽位轮询的群：它是在线且在群里的 QQ 中编号最小的。

    每轮重新计算，所以负责的 QQ 掉线之后，下一轮自动由别的接手。

    Args:
        group_ids: 这个 QQ 需要轮询的群。
        members: 群号 → 在群里的 QQ，按编号升序。
        slot_id: 这个 QQ 所在的槽位。
        is_slot_online: 判断槽位是否在线。

    Returns:
        该由它轮询的群，次序不变。
    """
    return [
        group_id
        for group_id in group_ids
        if next((member.slot_id for member in members.get(group_id, ()) if is_slot_online(member.slot_id)), None)
        == slot_id
    ]
