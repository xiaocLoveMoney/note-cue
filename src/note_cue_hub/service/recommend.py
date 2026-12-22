"""给一台服务器推荐哪个版本：纯函数，不读库、不看时间。

灰度进行中的版本能不能给这台服务器，由调用方（``release_service``）按 ``rollout`` 的规则算好后传进来。
"""

from collections.abc import Iterable

from note_cue_hub.consts.node_consts import UpdatePolicy
from note_cue_hub.consts.release_consts import ReleaseState
from note_cue_hub.model.orm import Node, Release

RECOMMENDABLE_STATES = (ReleaseState.CANARY, ReleaseState.ROLLING, ReleaseState.COMPLETED)
"""可能推荐出去的状态；其余状态对任何服务器都不推荐。"""


def is_eligible(node: Node, release: Release) -> bool:
    """只看序号，这台服务器能不能装这个版本。

    ``highest_sequence`` 在本机回滚后不降低，所以成功装过又回滚的版本不会再推荐。

    Args:
        node: 服务器。
        release: 版本。
    """
    return release.sequence > node.highest_sequence and release.min_sequence <= node.sequence


def recommend(
    node: Node, releases: Iterable[Release], *, is_canary_owner: bool = False, has_rollout_slot: bool = False
) -> Release | None:
    """在允许推荐给它的版本里，取序号最大且装得上的一个；版本太旧时因此先得到中间版本。

    Args:
        node: 服务器，内容应是最近一次上报的。
        releases: 候选版本，可以包含任何状态的。
        is_canary_owner: 主人是不是初始 owner；只有它的自动更新服务器能收到 ``CANARY`` 的版本。
        has_rollout_slot: 分批推荐是否轮到它；只对自动更新的服务器和 ``ROLLING`` 的版本有意义。

    Returns:
        推荐的版本；没有合适的返回 None。
    """
    is_auto = node.update_policy == UpdatePolicy.AUTO
    allowed = {ReleaseState.COMPLETED}
    if not is_auto or has_rollout_slot:
        allowed.add(ReleaseState.ROLLING)
    if is_auto and is_canary_owner:
        allowed.add(ReleaseState.CANARY)
    candidates = [release for release in releases if release.state in allowed and is_eligible(node, release)]
    return max(candidates, key=lambda release: release.sequence, default=None)
