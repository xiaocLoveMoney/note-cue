"""接入向导的纯函数：当前屏只由库里的事实决定；跳步；服务器状态。"""

from typing import Any

import pytest

from note_cue.consts.time_consts import MILLIS_PER_MINUTE, MILLIS_PER_SECOND
from note_cue_hub.consts.node_consts import INSTALL_TOKEN_TTL_MINUTES, NODE_STALE_MINUTES, WIZARD_SLOW_MINUTES
from note_cue_hub.model.orm import Node, NodeInstallToken
from note_cue_hub.service.node_state import NodeStatus, is_stale, node_status
from note_cue_hub.service.wizard import (
    WizardState,
    WizardStatus,
    WizardStep,
    resolve_step,
    wizard_step,
)

ISSUED = 1_800_000_000_000
USED = ISSUED + 2 * MILLIS_PER_MINUTE
SEEN = USED + MILLIS_PER_SECOND
NOW = SEEN + MILLIS_PER_SECOND
VERSION = "v1.4.0"


def a_node(**values: Any) -> Node:
    defaults = {"version": "", "is_healthy": False, "last_update_result": "", "last_update_error": ""}
    return Node(name="书房", **{**defaults, **values})


def a_token(used_at: int | None = None) -> NodeInstallToken:
    expires_at = ISSUED + INSTALL_TOKEN_TTL_MINUTES * MILLIS_PER_MINUTE
    return NodeInstallToken(gmt_create=ISSUED, expires_at=expires_at, used_at=used_at)


def test_first_screens() -> None:
    assert wizard_step(None, None, NOW) == WizardState(WizardStep.NAME)
    assert wizard_step(a_node(), None, NOW) == WizardState(WizardStep.COMMAND)


def test_waiting_turns_slow_then_expired() -> None:
    slow_at = ISSUED + WIZARD_SLOW_MINUTES * MILLIS_PER_MINUTE
    waiting = wizard_step(a_node(), a_token(), slow_at)
    assert (waiting.step, waiting.status) == (WizardStep.WAIT, WizardStatus.WAITING)
    assert waiting.waited_seconds == WIZARD_SLOW_MINUTES * 60
    assert wizard_step(a_node(), a_token(), slow_at + 1).status == WizardStatus.SLOW
    expires_at = a_token().expires_at
    assert wizard_step(a_node(), a_token(), expires_at - 1).status == WizardStatus.SLOW
    assert wizard_step(a_node(), a_token(), expires_at) == WizardState(WizardStep.WAIT, WizardStatus.EXPIRED)


def test_clock_going_back_does_not_show_negative_time() -> None:
    assert wizard_step(a_node(), a_token(), ISSUED - MILLIS_PER_MINUTE).waited_seconds == 0


def test_registered_but_not_reported_keeps_waiting() -> None:
    state = wizard_step(a_node(), a_token(USED), NOW)
    assert (state.step, state.status) == (WizardStep.WAIT, WizardStatus.CONNECTED)
    # 用掉之后就无所谓过期：安装本身可能很久
    late = wizard_step(a_node(), a_token(USED), a_token().expires_at + MILLIS_PER_MINUTE)
    assert (late.step, late.status) == (WizardStep.WAIT, WizardStatus.SLOW)


def test_old_server_still_reporting_does_not_count_as_arrival() -> None:
    running = {"version": VERSION, "is_healthy": True}
    assert wizard_step(a_node(last_seen_at=NOW, **running), a_token(), NOW).step == WizardStep.WAIT
    assert wizard_step(a_node(last_seen_at=USED - 1, **running), a_token(USED), NOW).step == WizardStep.WAIT
    assert wizard_step(a_node(last_seen_at=USED, **running), a_token(USED), NOW).step == WizardStep.ACCOUNT


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        ({}, WizardState(WizardStep.DOMAIN, WizardStatus.WAITING)),
        ({"version": VERSION}, WizardState(WizardStep.DOMAIN, WizardStatus.STARTING)),
        # 没装好却说自己正常：不能往下走
        ({"is_healthy": True}, WizardState(WizardStep.DOMAIN, WizardStatus.WAITING)),
        (
            {"last_update_result": "failed", "last_update_error": "disk_full"},
            WizardState(WizardStep.DOMAIN, WizardStatus.FAILED, "disk_full"),
        ),
        (
            {"version": VERSION, "last_update_result": "rolled_back", "last_update_error": "health_failed"},
            WizardState(WizardStep.DOMAIN, WizardStatus.FAILED, "health_failed"),
        ),
        ({"version": VERSION, "is_healthy": True}, WizardState(WizardStep.ACCOUNT)),
    ],
)
def test_after_the_first_report(values: dict[str, Any], expected: WizardState) -> None:
    assert wizard_step(a_node(last_seen_at=SEEN, **values), a_token(USED), NOW) == expected


def test_revoked_server_starts_over_from_the_command() -> None:
    revoked = a_node(last_seen_at=SEEN, version=VERSION, is_healthy=True, revoked_at=NOW)
    assert wizard_step(revoked, a_token(USED), NOW) == WizardState(WizardStep.COMMAND)
    assert wizard_step(revoked, a_token(), NOW).step == WizardStep.WAIT


def test_skipping_is_brought_back_except_regenerating() -> None:
    allowed = {
        (state, asked)
        for state in WizardStep
        for asked in range(0, 7)
        if resolve_step(WizardState(state), asked) is not None
    }
    assert allowed == {(step, step.value) for step in WizardStep} | {(WizardStep.WAIT, 2), (WizardStep.DOMAIN, 2)}
    assert resolve_step(WizardState(WizardStep.DOMAIN), None) == WizardStep.DOMAIN


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        ({}, NodeStatus.NOT_READY),
        ({"last_seen_at": NOW}, NodeStatus.NOT_READY),
        ({"last_seen_at": NOW, "version": VERSION}, NodeStatus.UNHEALTHY),
        ({"last_seen_at": NOW, "version": VERSION, "is_healthy": True}, NodeStatus.HEALTHY),
        (
            {"last_seen_at": NOW - NODE_STALE_MINUTES * MILLIS_PER_MINUTE, "version": VERSION, "is_healthy": True},
            NodeStatus.HEALTHY,
        ),
        (
            {"last_seen_at": NOW - NODE_STALE_MINUTES * MILLIS_PER_MINUTE - 1, "version": VERSION, "is_healthy": True},
            NodeStatus.STALE,
        ),
        ({"last_seen_at": NOW, "version": VERSION, "is_healthy": True, "revoked_at": NOW}, NodeStatus.REVOKED),
    ],
)
def test_node_status(values: dict[str, Any], expected: NodeStatus) -> None:
    assert node_status(a_node(**values), NOW) == expected


@pytest.mark.parametrize(
    ("last_seen_at", "expected"),
    [
        (None, True),
        (NOW - NODE_STALE_MINUTES * MILLIS_PER_MINUTE, False),
        (NOW - NODE_STALE_MINUTES * MILLIS_PER_MINUTE - 1, True),
    ],
)
def test_is_stale(last_seen_at: int | None, expected: bool) -> None:
    assert is_stale(last_seen_at, NOW) == expected
