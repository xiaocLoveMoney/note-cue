"""灰度与分批推荐的规则：纯函数，不读库。时间一律是毫秒时间戳，由调用方传入。

只有更新方式为 ``auto`` 的服务器参与灰度与分批；``manual`` 的不占名额、不计进度，但上报的失败计入失败数。
名额按用户计：同一个人同一时刻最多占一个，不能靠多登记几台占满。失败也按用户去重：参与的人够多时，一个人的几台服务器不能让发布暂停；参与的人不足上限时，全部失败才暂停。

``last_update_at`` 是服务器自己的时钟。它只用来区分「这次推荐之后的结果」和更早的结果，
偏差几分钟不影响判断；成功与否看序号，不看时间。
"""

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum

from note_cue.consts.time_consts import MILLIS_PER_HOUR, MILLIS_PER_MINUTE
from note_cue_hub.consts.node_consts import FAILURE_RESULTS, UpdatePolicy, UpdateResult
from note_cue_hub.consts.release_consts import (
    OFFER_TIMEOUT_MINUTES,
    ROLLOUT_ABSENT_HOURS,
    ROLLOUT_CONCURRENCY,
    ROLLOUT_MAX_FAILED_USERS,
    PauseReason,
    ReleaseState,
)
from note_cue_hub.model.orm import Node, Release
from note_cue_hub.service.node_state import is_stale
from note_cue_hub.service.recommend import is_eligible

OFFER_TIMEOUT_MILLIS = OFFER_TIMEOUT_MINUTES * MILLIS_PER_MINUTE
ABSENT_MILLIS = ROLLOUT_ABSENT_HOURS * MILLIS_PER_HOUR


class CanaryHold(StrEnum):
    """灰度停在 ``CANARY`` 的原因，显示在发布页上。"""

    NO_NODE = "no_node"
    """初始 owner 名下没有最近上报过的自动更新服务器。"""
    UPDATING = "updating"
    """还有灰度服务器没更新成功。"""
    OBSERVING = "observing"
    UNHEALTHY = "unhealthy"
    """观察期满，但有灰度服务器不正常或很久没有消息。"""


@dataclass(frozen=True, slots=True)
class RolloutPolicy:
    """灰度参数。

    Attributes:
        initial_owner_id: 初始 owner 的用户 id；没有记录时为 None，此时没有灰度服务器。
        canary_hours: 观察期小时数。
    """

    initial_owner_id: int | None
    canary_hours: int


@dataclass(frozen=True, slots=True)
class RolloutPlan:
    """一次判断的结论与页面要显示的进度。

    Attributes:
        next_state: 应转入的状态；None 表示维持现状。
        pause_reason: 转入 ``PAUSED`` 时的原因。
        hold: 停在 ``CANARY`` 的原因；其他情况为 None。
        observe_until: 观察期的结束时间；还没开始观察时为 None。
        total: 参与的自动更新服务器数（``CANARY`` 时是灰度服务器数）。
        updated: 其中已经装上这个版本或更新版本的台数。
        settled: 其中已有结果的台数，含失败与超时。
        in_flight: 已推荐、还没有结果的台数。
        failed_users: 上报失败的用户数，同一个人只算一次。
        failed_users_limit: ``ROLLING`` 时失败的用户达到几个就暂停；其他情况为 0。
    """

    next_state: ReleaseState | None = None
    pause_reason: PauseReason | None = None
    hold: CanaryHold | None = None
    observe_until: int | None = None
    total: int = 0
    updated: int = 0
    settled: int = 0
    in_flight: int = 0
    failed_users: int = 0
    failed_users_limit: int = 0


def plan_rollout(release: Release, nodes: Sequence[Node], policy: RolloutPolicy, now: int) -> RolloutPlan:
    """判断一个版本接下来该怎么走。

    Args:
        release: 版本；只有 ``CANARY`` 与 ``ROLLING`` 会得出状态变化。
        nodes: 全部有令牌的服务器，至少要包含全部自动更新的，以及对这个版本上报过结果的。
        policy: 灰度参数。
        now: 当前时间。
    """
    active = [node for node in nodes if node.token_hash is not None]
    if release.state == ReleaseState.CANARY:
        return _plan_canary(release, active, policy, now)
    if release.state == ReleaseState.ROLLING:
        return _plan_rolling(release, active, now)
    return RolloutPlan()


def needs_slot(node: Node, release: Release) -> bool:
    """这台自动更新的服务器要拿到 ``ROLLING`` 的版本，是否得先占一个名额。

    这一轮已经推荐过的一直有效，不重复占；更新失败并已恢复的不会自动重试，只等主人点重试，也不占。
    """
    return not (_has_standing_offer(node, release) or _is_rolled_back(node, release.sequence))


def has_free_slot(node: Node, release: Release, nodes: Sequence[Node], now: int) -> bool:
    """现在能不能让它占一个名额：主人没有别的服务器在等结果，且占着名额的用户数少于上限。

    主人断开或删除了还在等结果的服务器时，名额立即让给别人，但主人自己要等到那次推荐超时。

    Args:
        node: 要占名额的服务器。
        release: ``ROLLING`` 的版本。
        nodes: 已推荐过这个版本的服务器，含已断开的与刚删除的，可以包含更多。
        now: 当前时间。
    """
    # 刚删除的服务器的内部 id 可能已经给了新服务器，所以按公开标识比较
    others = [other for other in nodes if other.public_id != node.public_id]
    if any(other.user_id == node.user_id and is_awaiting_result(other, release.sequence, now) for other in others):
        return False
    return len({other.user_id for other in others if _is_in_flight(other, release, now)}) < ROLLOUT_CONCURRENCY


def is_awaiting_result(node: Node, sequence: int, now: int) -> bool:
    """自动更新、已推荐这个版本、没有结果，也没超时；不看令牌还在不在。

    Args:
        node: 服务器。
        sequence: 版本的发布序号。
        now: 当前时间。
    """
    if node.update_policy != UpdatePolicy.AUTO or node.offered_sequence != sequence or node.offered_at is None:
        return False
    return not _has_result(node, sequence) and now - node.offered_at < OFFER_TIMEOUT_MILLIS


def _plan_canary(release: Release, nodes: Sequence[Node], policy: RolloutPolicy, now: int) -> RolloutPlan:
    canary = [node for node in nodes if _is_canary(node, release, policy, now)]
    started_at = release.canary_started_at or 0
    updated = [node for node in canary if node.sequence >= release.sequence]
    failed = [node for node in canary if _is_canary_failure(node, release, started_at)]
    progress = {
        "total": len(canary),
        "updated": len(updated),
        "settled": len({node.id for node in (*updated, *failed)}),
        "in_flight": sum(_is_in_flight(node, release, now) for node in canary),
        "failed_users": len({node.user_id for node in failed}),
    }
    if failed:
        return RolloutPlan(ReleaseState.PAUSED, PauseReason.CANARY_FAILED, **progress)
    if not canary:
        return RolloutPlan(hold=CanaryHold.NO_NODE, **progress)
    if len(updated) < len(canary):
        return RolloutPlan(hold=CanaryHold.UPDATING, **progress)
    last_updated_at = max(_updated_at(node, release, started_at, now) for node in updated)
    observe_until = last_updated_at + policy.canary_hours * MILLIS_PER_HOUR
    if now < observe_until:
        return RolloutPlan(hold=CanaryHold.OBSERVING, observe_until=observe_until, **progress)
    if not all(node.is_healthy and not is_stale(node.last_seen_at, now) for node in canary):
        return RolloutPlan(hold=CanaryHold.UNHEALTHY, observe_until=observe_until, **progress)
    return RolloutPlan(ReleaseState.ROLLING, observe_until=observe_until, **progress)


def _plan_rolling(release: Release, nodes: Sequence[Node], now: int) -> RolloutPlan:
    started_at = release.rollout_started_at or 0
    failed_users = {node.user_id for node in nodes if _is_failure_since(node, release, started_at)}
    # 太久没消息的不等它；序号太旧、还装不上这个版本的也不等，它们先装中间版本
    participants = [
        node
        for node in nodes
        if node.update_policy == UpdatePolicy.AUTO
        and not _is_absent(node, now)
        and (node.highest_sequence >= release.sequence or is_eligible(node, release))
    ]
    settled = sum(_is_settled(node, release, now) for node in participants)
    # 只有几个人在用时凑不满固定的人数，那样全部失败也会算推荐完成
    failed_users_limit = max(1, min(ROLLOUT_MAX_FAILED_USERS, len({node.user_id for node in participants})))
    progress = {
        "total": len(participants),
        "updated": sum(node.sequence >= release.sequence for node in participants),
        "settled": settled,
        "in_flight": sum(_is_in_flight(node, release, now) for node in nodes),
        "failed_users": len(failed_users),
        "failed_users_limit": failed_users_limit,
    }
    if len(failed_users) >= failed_users_limit:
        return RolloutPlan(ReleaseState.PAUSED, PauseReason.ROLLOUT_FAILED, **progress)
    if settled == len(participants):
        return RolloutPlan(ReleaseState.COMPLETED, **progress)
    return RolloutPlan(**progress)


def _is_canary(node: Node, release: Release, policy: RolloutPolicy, now: int) -> bool:
    """灰度服务器：初始 owner 名下、自动更新、最近上报过的。

    已经推荐过这个版本的，之后没了消息也仍然算：更新后再也没上报，正是灰度要发现的问题，不能当它不存在。
    """
    is_owned = policy.initial_owner_id is not None and node.user_id == policy.initial_owner_id
    if not is_owned or node.update_policy != UpdatePolicy.AUTO:
        return False
    return node.offered_sequence == release.sequence or not is_stale(node.last_seen_at, now)


def _is_canary_failure(node: Node, release: Release, started_at: int) -> bool:
    """灰度失败：这次灰度里上报了失败，或更新后已恢复成旧版本（含主人在本机回滚）。"""
    is_reverted = node.highest_sequence >= release.sequence > node.sequence
    return is_reverted or _is_rolled_back(node, release.sequence) or _is_failure_since(node, release, started_at)


def _updated_at(node: Node, release: Release, started_at: int, now: int) -> int:
    """灰度服务器装上这个版本的时间，收拢到灰度开始与现在之间：灰度开始前就装好的从灰度开始算。"""
    if node.last_update_sequence != release.sequence or node.last_update_at is None:
        return started_at
    return min(max(node.last_update_at, started_at), now)


def _is_absent(node: Node, now: int) -> bool:
    """久到不用再等它的更新结果；比「很久没有消息」长得多。"""
    return node.last_seen_at is None or now - node.last_seen_at > ABSENT_MILLIS


def _is_failure_since(node: Node, release: Release, since: int) -> bool:
    """最近一次更新是这个版本、失败了，且发生在 ``since`` 之后：恢复推荐后不再计入以前的失败。"""
    is_failure = node.last_update_sequence == release.sequence and node.last_update_result in FAILURE_RESULTS
    return is_failure and (node.last_update_at or 0) >= since


def _is_rolled_back(node: Node, sequence: int) -> bool:
    return node.last_update_sequence == sequence and node.last_update_result == UpdateResult.ROLLED_BACK


def _has_result(node: Node, sequence: int) -> bool:
    """对这个版本有没有结果；重新推荐过的，只认这次推荐之后的。"""
    if node.highest_sequence >= sequence or _is_rolled_back(node, sequence):
        return True
    if node.last_update_sequence != sequence or not node.last_update_result:
        return False
    offered_at = node.offered_at if node.offered_sequence == sequence else None
    return offered_at is None or (node.last_update_at or 0) >= offered_at


def _is_in_flight(node: Node, release: Release, now: int) -> bool:
    """占着名额：还有令牌，正在等它的结果。"""
    return node.token_hash is not None and is_awaiting_result(node, release.sequence, now)


def _has_standing_offer(node: Node, release: Release) -> bool:
    """这一轮分批里已经推荐过；灰度期间或暂停之前的推荐不算，要重新排队。"""
    if node.offered_sequence != release.sequence or node.offered_at is None:
        return False
    return node.offered_at >= (release.rollout_started_at or 0)


def _is_settled(node: Node, release: Release, now: int) -> bool:
    """不用再等它：有了结果，或这一轮推荐给它之后超时。"""
    if _has_result(node, release.sequence):
        return True
    return _has_standing_offer(node, release) and not _is_in_flight(node, release, now)
