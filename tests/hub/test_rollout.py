"""灰度与分批推荐的规则（纯函数）：状态图里由调度器触发的每条边，以及停在原处的每种原因。"""

from dataclasses import replace
from typing import Any

import pytest

from note_cue_hub.consts.node_consts import NODE_STALE_MINUTES, UpdateResult
from note_cue_hub.consts.release_consts import (
    OFFER_TIMEOUT_MINUTES,
    ROLLOUT_ABSENT_HOURS,
    ROLLOUT_CONCURRENCY,
    ROLLOUT_MAX_FAILED_USERS,
    PauseReason,
    ReleaseState,
)
from note_cue_hub.model.orm import Node, Release
from note_cue_hub.service.rollout import (
    CanaryHold,
    RolloutPlan,
    RolloutPolicy,
    has_free_slot,
    needs_slot,
    plan_rollout,
)
from tests.hub.release_fakes import HOUR, MINUTE, NOW, OWNER_ID, make_release, memory_node, offered, reported

CANARY_HOURS = 24
POLICY = RolloutPolicy(initial_owner_id=OWNER_ID, canary_hours=CANARY_HOURS)
SEQUENCE = 5
STARTED = NOW - 48 * HOUR
OTHER_USER = 2
FAILURES = (UpdateResult.FAILED, UpdateResult.ROLLED_BACK)


def canary() -> Release:
    return make_release(SEQUENCE, ReleaseState.CANARY, canary_started_at=STARTED)


def rolling(**values: Any) -> Release:
    return make_release(SEQUENCE, ReleaseState.ROLLING, **{"rollout_started_at": STARTED, **values})


def updated(node_id: int, *, at: int = STARTED, **values: Any) -> Node:
    """已经装好这个版本的服务器。"""
    return memory_node(node_id, SEQUENCE, **{**reported(SEQUENCE, UpdateResult.SUCCEEDED, at), **values})


def failed(node_id: int, result: UpdateResult = UpdateResult.FAILED, at: int = NOW, **values: Any) -> Node:
    return memory_node(node_id, 1, **{**reported(SEQUENCE, result, at), **values})


def plan(release: Release, *nodes: Node, policy: RolloutPolicy = POLICY, now: int = NOW) -> RolloutPlan:
    return plan_rollout(release, nodes, policy, now)


@pytest.mark.parametrize("state", set(ReleaseState) - {ReleaseState.CANARY, ReleaseState.ROLLING})
def test_other_states_never_move_by_themselves(state: ReleaseState) -> None:
    assert plan(make_release(SEQUENCE, state), updated(1)) == RolloutPlan()


# ---------- CANARY ----------


@pytest.mark.parametrize(
    "nodes",
    [
        (),
        (memory_node(1, 1, auto=False),),
        (memory_node(1, 1, user_id=OTHER_USER),),
        (memory_node(1, 1, token_hash=None),),
        (memory_node(1, 1, last_seen_at=NOW - (NODE_STALE_MINUTES + 1) * MINUTE),),
        (memory_node(1, 1, last_seen_at=None),),
    ],
    ids=["none", "manual", "not-owner", "revoked", "stale", "never-seen"],
)
def test_canary_without_usable_node_stays_and_says_why(nodes: tuple[Node, ...]) -> None:
    result = plan(canary(), *nodes)
    assert (result.next_state, result.hold, result.total) == (None, CanaryHold.NO_NODE, 0)


def test_canary_without_recorded_owner_has_no_node() -> None:
    assert plan(canary(), updated(1), policy=replace(POLICY, initial_owner_id=None)).hold == CanaryHold.NO_NODE


def test_canary_waits_until_every_node_is_updated() -> None:
    result = plan(canary(), updated(1), memory_node(2, 1, **offered(SEQUENCE, NOW)))
    assert (result.next_state, result.hold) == (None, CanaryHold.UPDATING)
    assert (result.total, result.updated, result.settled, result.in_flight) == (2, 1, 1, 1)


def test_canary_observes_from_the_last_success() -> None:
    last = NOW - CANARY_HOURS * HOUR + 1
    nodes = (updated(1), updated(2, at=last))
    result = plan(canary(), *nodes)
    assert (result.next_state, result.hold) == (None, CanaryHold.OBSERVING)
    assert result.observe_until == last + CANARY_HOURS * HOUR
    assert plan(canary(), *nodes, now=NOW + 1).next_state == ReleaseState.ROLLING


@pytest.mark.parametrize(
    ("at", "expected"),
    [(0, STARTED), (NOW + 1000 * HOUR, NOW)],
    ids=["clock-behind", "clock-ahead"],
)
def test_node_clock_cannot_shift_the_observation(at: int, expected: int) -> None:
    release = make_release(SEQUENCE, ReleaseState.CANARY, canary_started_at=STARTED)
    result = plan(release, updated(1, at=at), policy=replace(POLICY, canary_hours=100))
    assert result.observe_until == expected + 100 * HOUR


def test_node_already_on_the_release_is_observed_from_the_start() -> None:
    node = memory_node(1, SEQUENCE)
    assert plan(canary(), node).observe_until == STARTED + CANARY_HOURS * HOUR


@pytest.mark.parametrize(
    "values",
    [
        {"is_healthy": False},
        {"last_seen_at": NOW - (NODE_STALE_MINUTES + 1) * MINUTE, **offered(SEQUENCE, STARTED)},
    ],
    ids=["unhealthy", "silent-after-update"],
)
def test_canary_does_not_pass_unless_all_are_healthy(values: dict[str, Any]) -> None:
    result = plan(canary(), updated(1), updated(2, **values))
    assert (result.next_state, result.hold) == (None, CanaryHold.UNHEALTHY)


@pytest.mark.parametrize("result", FAILURES)
def test_canary_failure_pauses(result: UpdateResult) -> None:
    outcome = plan(canary(), updated(1), failed(2, result))
    assert (outcome.next_state, outcome.pause_reason) == (ReleaseState.PAUSED, PauseReason.CANARY_FAILED)


def test_canary_rolled_back_by_hand_counts_as_failure() -> None:
    node = memory_node(1, 1, highest_sequence=SEQUENCE)
    assert plan(canary(), node).pause_reason == PauseReason.CANARY_FAILED


def test_failure_before_the_canary_started_is_ignored() -> None:
    assert plan(canary(), failed(1, at=STARTED - 1)).hold == CanaryHold.UPDATING


def test_other_users_do_not_affect_the_canary() -> None:
    others = [failed(n, user_id=n) for n in range(2, 6)]
    assert plan(canary(), updated(1), *others).next_state == ReleaseState.ROLLING


# ---------- ROLLING ----------


def test_rolling_completes_when_every_auto_node_has_a_result() -> None:
    waiting = memory_node(3, 1, user_id=3)
    nodes = (updated(1), failed(2, user_id=2))
    assert plan(rolling(), *nodes, waiting).next_state is None
    assert plan(rolling(), *nodes).next_state == ReleaseState.COMPLETED


def test_rolling_without_auto_nodes_completes() -> None:
    assert plan(rolling(), memory_node(1, 1, auto=False)).next_state == ReleaseState.COMPLETED


@pytest.mark.parametrize(
    "values",
    [
        {"auto": False},
        {"token_hash": None},
        {"last_seen_at": NOW - (ROLLOUT_ABSENT_HOURS * HOUR + 1)},
        {"last_seen_at": None},
    ],
    ids=["manual", "revoked", "absent", "never-seen"],
)
def test_nodes_that_rolling_does_not_wait_for(values: dict[str, Any]) -> None:
    result = plan(rolling(), updated(1), memory_node(2, 1, **values))
    assert (result.next_state, result.total) == (ReleaseState.COMPLETED, 1)


def test_short_silence_still_holds_the_release() -> None:
    """管理后台停机几小时后重启，不能因为大家都「没有消息」就算推荐完了。"""
    node = memory_node(1, 1, last_seen_at=NOW - (NODE_STALE_MINUTES + 1) * MINUTE)
    assert plan(rolling(), node).next_state is None


def test_node_too_old_for_the_release_is_not_waited_for() -> None:
    old = memory_node(1, 1)
    assert plan(rolling(min_sequence=3), old).next_state == ReleaseState.COMPLETED


def test_timed_out_offer_counts_as_settled_but_not_failed() -> None:
    timeout = OFFER_TIMEOUT_MINUTES * MINUTE
    node = memory_node(1, 1, **offered(SEQUENCE, NOW - timeout + 1))
    before = plan(rolling(), node)
    assert (before.next_state, before.in_flight) == (None, 1)
    after = plan(rolling(), node, now=NOW + 1)
    assert (after.next_state, after.in_flight, after.failed_users) == (ReleaseState.COMPLETED, 0, 0)


@pytest.mark.parametrize("result", FAILURES)
@pytest.mark.parametrize("auto", [True, False])
def test_failures_of_enough_users_pause(result: UpdateResult, auto: bool) -> None:
    """手动更新的服务器不计进度，但它们的失败照样计入。"""
    nodes = [failed(n, result, user_id=n, auto=auto) for n in range(1, ROLLOUT_MAX_FAILED_USERS + 1)]
    waiting = [memory_node(n, 1, user_id=n) for n in range(90, 90 + ROLLOUT_MAX_FAILED_USERS)]
    assert plan(rolling(), *waiting, *nodes[:-1]).next_state is None
    outcome = plan(rolling(), *waiting, *nodes)
    assert (outcome.next_state, outcome.pause_reason) == (ReleaseState.PAUSED, PauseReason.ROLLOUT_FAILED)


@pytest.mark.parametrize("result", FAILURES)
@pytest.mark.parametrize(
    ("participants", "failures", "limit", "expected"),
    [
        (1, 1, 1, ReleaseState.PAUSED),
        (2, 2, 2, ReleaseState.PAUSED),
        (2, 1, 2, ReleaseState.COMPLETED),
        (3, 2, 3, ReleaseState.COMPLETED),
        (5, 3, 3, ReleaseState.PAUSED),
        (5, 2, 3, ReleaseState.COMPLETED),
    ],
)
def test_failure_limit_follows_the_number_of_participants(
    result: UpdateResult, participants: int, failures: int, limit: int, expected: ReleaseState
) -> None:
    """参与的人不足上限时，全部失败才暂停，不能当作推荐完成。"""
    nodes = [failed(n, result, user_id=n) for n in range(1, failures + 1)]
    nodes += [updated(n, user_id=n) for n in range(failures + 1, participants + 1)]
    outcome = plan(rolling(), *nodes)
    assert (outcome.next_state, outcome.failed_users, outcome.failed_users_limit) == (expected, failures, limit)
    is_paused = expected == ReleaseState.PAUSED
    assert outcome.pause_reason == (PauseReason.ROLLOUT_FAILED if is_paused else None)


def test_participants_are_counted_by_user() -> None:
    """两个人、三台服务器：一个人的两台都失败，只算一个人失败。"""
    nodes = (failed(1, user_id=1), failed(2, user_id=1), updated(3, user_id=2))
    outcome = plan(rolling(), *nodes)
    assert (outcome.next_state, outcome.failed_users_limit) == (ReleaseState.COMPLETED, 2)


@pytest.mark.parametrize(
    ("autos", "limit", "expected"), [(0, 1, ReleaseState.PAUSED), (1, 1, ReleaseState.PAUSED), (2, 2, None)]
)
def test_manual_failure_counts_but_its_owner_is_not_a_participant(
    autos: int, limit: int, expected: ReleaseState | None
) -> None:
    waiting = [memory_node(n, 1, user_id=n) for n in range(1, autos + 1)]
    outcome = plan(rolling(), failed(99, user_id=99, auto=False), *waiting)
    assert (outcome.next_state, outcome.failed_users, outcome.failed_users_limit) == (expected, 1, limit)


def test_one_user_with_many_failures_counts_once() -> None:
    nodes = [failed(n, user_id=OTHER_USER) for n in range(1, 2 * ROLLOUT_MAX_FAILED_USERS)]
    result = plan(rolling(), memory_node(99, 1, user_id=99), *nodes)
    assert (result.next_state, result.failed_users) == (None, 1)


def test_failures_before_resuming_do_not_count() -> None:
    nodes = [failed(n, at=STARTED - 1, user_id=n) for n in range(1, ROLLOUT_MAX_FAILED_USERS + 1)]
    assert plan(rolling(), memory_node(99, 1), *nodes).failed_users == 0


def test_failures_of_other_releases_do_not_count() -> None:
    nodes = [
        memory_node(n, 1, user_id=n, **reported(SEQUENCE - 1, UpdateResult.FAILED, NOW))
        for n in range(1, ROLLOUT_MAX_FAILED_USERS + 1)
    ]
    assert plan(rolling(), *nodes).failed_users == 0


# ---------- 名额 ----------


def test_slot_limit_counts_only_other_auto_nodes_without_result() -> None:
    release = rolling()
    busy = [memory_node(n, 1, user_id=n, **offered(SEQUENCE, NOW)) for n in range(1, ROLLOUT_CONCURRENCY + 1)]
    node = memory_node(99, 1, user_id=99)
    assert not has_free_slot(node, release, busy, NOW)
    assert has_free_slot(busy[0], release, busy, NOW)
    free = (
        memory_node(1, 1, auto=False, **offered(SEQUENCE, NOW)),
        memory_node(1, 1, token_hash=None, **offered(SEQUENCE, NOW)),
        memory_node(1, 1, **offered(SEQUENCE - 1, NOW)),
        memory_node(1, 1, **offered(SEQUENCE, NOW - OFFER_TIMEOUT_MINUTES * MINUTE)),
        failed(1, at=NOW, **offered(SEQUENCE, NOW - MINUTE)),
        updated(1, **offered(SEQUENCE, NOW - MINUTE)),
    )
    for item in free:
        assert has_free_slot(node, release, [item, *busy[1:]], NOW)


def test_failure_older_than_the_offer_does_not_free_the_slot() -> None:
    retrying = [
        failed(n, at=NOW - HOUR, user_id=n, **offered(SEQUENCE, NOW)) for n in range(1, ROLLOUT_CONCURRENCY + 1)
    ]
    assert not has_free_slot(memory_node(99, 1, user_id=99), rolling(), retrying, NOW)


def test_one_user_takes_at_most_one_slot() -> None:
    release = rolling()
    waiting = memory_node(2, 1, user_id=OTHER_USER)
    first = memory_node(1, 1, user_id=OTHER_USER, **offered(SEQUENCE, NOW))
    assert not has_free_slot(waiting, release, [first], NOW)
    # 别人不受影响；这一台有结果或超时之后才轮到下一台
    assert has_free_slot(memory_node(3, 1, user_id=3), release, [first], NOW)
    assert has_free_slot(waiting, release, [first], NOW + OFFER_TIMEOUT_MINUTES * MINUTE)
    for done in (updated(1, user_id=OTHER_USER), failed(1, user_id=OTHER_USER)):
        done.offered_sequence, done.offered_at = SEQUENCE, NOW
        assert has_free_slot(waiting, release, [done], NOW)


def test_slots_are_counted_by_user() -> None:
    """同一个人名下即使有几台都在更新，也只算一个名额。"""
    busy = [memory_node(n, 1, user_id=OTHER_USER, **offered(SEQUENCE, NOW)) for n in range(1, ROLLOUT_CONCURRENCY + 1)]
    assert has_free_slot(memory_node(99, 1, user_id=99), rolling(), busy, NOW)


def test_revoking_frees_the_slot_for_others_but_not_for_the_owner() -> None:
    release = rolling()
    revoked = memory_node(1, 1, user_id=OTHER_USER, token_hash=None, **offered(SEQUENCE, NOW))
    others = [memory_node(n, 1, user_id=n, **offered(SEQUENCE, NOW)) for n in range(10, 9 + ROLLOUT_CONCURRENCY)]
    assert has_free_slot(memory_node(99, 1, user_id=99), release, [revoked, *others], NOW)
    waiting = memory_node(2, 1, user_id=OTHER_USER)
    assert not has_free_slot(waiting, release, [revoked], NOW)
    assert has_free_slot(waiting, release, [revoked], NOW + OFFER_TIMEOUT_MINUTES * MINUTE)


def test_who_has_to_queue_for_a_slot() -> None:
    release = rolling()
    assert needs_slot(memory_node(1, 1), release)
    assert needs_slot(memory_node(1, 1, **offered(SEQUENCE - 1, NOW)), release)
    assert needs_slot(memory_node(1, 1, **offered(SEQUENCE, STARTED - 1)), release)
    assert not needs_slot(memory_node(1, 1, **offered(SEQUENCE, STARTED)), release)
    assert not needs_slot(failed(1, UpdateResult.ROLLED_BACK), release)
