"""节点上报：写入哪些列、推荐版本、令牌失效、频控。推荐逻辑用替身。"""

import asyncio
import json
import secrets
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.api.security import WindowRateLimiter
from note_cue.clock import now_millis
from note_cue.consts.time_consts import MILLIS_PER_DAY, MILLIS_PER_HOUR, MILLIS_PER_MINUTE
from note_cue_hub.app_context import HubContext
from note_cue_hub.consts.node_consts import (
    HEARTBEAT_MAX_PER_HOUR,
    NODE_TOKEN_BYTES,
    UpdateErrorCode,
    UpdatePolicy,
    UpdateResult,
)
from note_cue_hub.consts.release_consts import SHA256_HEX_LENGTH, ReleaseState
from note_cue_hub.dao import node_dao
from note_cue_hub.model.node_schemas import NodeReport, NodeRequestInvalidError, parse_node_request
from note_cue_hub.model.orm import Node, Release
from note_cue_hub.service import heartbeat_service
from note_cue_hub.service.heartbeat_service import HeartbeatService, Recommendation
from note_cue_hub.service.node_errors import HeartbeatLimitedError, NodeTokenInvalidError
from tests.hub.conftest import MakeHubUser, MakeNode
from tests.hub.node_api_helpers import (
    StubRecommender,
    disable_user,
    enroll,
    load_node,
    register_form,
    report_body,
    report_json,
)

SEQUENCE = 7


def report(**overrides: Any) -> NodeReport:
    return parse_node_request(NodeReport, report_json(**overrides))


@pytest.fixture
def recommender() -> StubRecommender:
    return StubRecommender()


@pytest.fixture
def heartbeats(hub_context: HubContext, recommender: StubRecommender) -> HeartbeatService:
    return HeartbeatService(hub_context.session_factory, recommender, WindowRateLimiter(HEARTBEAT_MAX_PER_HOUR))


async def test_heartbeat_stores_report(
    hub_context: HubContext, heartbeats: HeartbeatService, make_hub_user: MakeHubUser, make_node: MakeNode
) -> None:
    user = await make_hub_user()
    node = await make_node(user)
    untouched = await make_node(user)
    token = await enroll(hub_context, user.id, node.public_id)
    before = now_millis()
    last = {
        "sequence": SEQUENCE,
        "result": UpdateResult.ROLLED_BACK.value,
        "error_code": UpdateErrorCode.HEALTH_FAILED.value,
        "finished_at": before,
    }
    assert await heartbeats.handle(token, report(update_policy="auto", last_update=last)) is None
    row = await load_node(hub_context, node.id)
    body = report_body()
    for name in ("arch", "version", "sequence", "highest_sequence", "is_healthy", "slots_total", "slots_used"):
        assert getattr(row, name) == body[name], name
    assert row.update_policy == UpdatePolicy.AUTO
    assert (row.last_update_sequence, row.last_update_result, row.last_update_error, row.last_update_at) == (
        SEQUENCE,
        "rolled_back",
        "health_failed",
        before,
    )
    assert row.last_seen_at is not None and row.last_seen_at >= before
    assert (await load_node(hub_context, untouched.id)).last_seen_at is None

    await heartbeats.handle(token, report(last_update=None, slots_total=None, slots_used=None))
    row = await load_node(hub_context, node.id)
    assert (row.last_update_sequence, row.last_update_result, row.last_update_error, row.last_update_at) == (
        None,
        "",
        "",
        None,
    )
    assert (row.slots_total, row.slots_used) == (None, None)


async def _stored_time(context: HubContext, node_id: int) -> int:
    row = await load_node(context, node_id)
    assert row.last_update_at is not None
    return row.last_update_at


async def test_future_finish_time_is_clamped_and_stays(
    hub_context: HubContext,
    heartbeats: HeartbeatService,
    make_hub_user: MakeHubUser,
    make_node: MakeNode,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """完成时间是服务器自报的：不能晚于收到的时刻，重复上报同一条结果也不能把它往后推。"""
    clock = [now_millis()]
    monkeypatch.setattr(heartbeat_service, "now_millis", lambda: clock[0])
    user = await make_hub_user()
    node = await make_node(user)
    token = await enroll(hub_context, user.id, node.public_id)
    received = clock[0]
    forged = _last_update(result="failed", error_code="disk_full", finished_at=received + MILLIS_PER_DAY)
    for _ in range(3):
        await heartbeats.handle(token, report(last_update=forged))
        assert await _stored_time(hub_context, node.id) == received
        clock[0] += MILLIS_PER_HOUR
    # 同一个版本真的又失败了一次：时间更新且不在将来，是新的一条
    clock[0] = received + 2 * MILLIS_PER_DAY
    again = {**forged, "finished_at": clock[0] - MILLIS_PER_MINUTE}
    await heartbeats.handle(token, report(last_update=again))
    assert await _stored_time(hub_context, node.id) == again["finished_at"]
    # 比记下的早，不往前拉
    await heartbeats.handle(token, report(last_update={**forged, "finished_at": received}))
    assert await _stored_time(hub_context, node.id) == again["finished_at"]
    # 结果或序号变了，按新的一条记，同样收拢到收到的时刻
    for changed in ({"result": "rolled_back"}, {"result": "rolled_back", "sequence": 2}):
        clock[0] += MILLIS_PER_HOUR
        future = {**forged, **changed, "finished_at": clock[0] + MILLIS_PER_DAY}
        await heartbeats.handle(token, report(last_update=future))
        assert await _stored_time(hub_context, node.id) == clock[0]


async def test_recommendation_runs_in_same_transaction(
    hub_context: HubContext,
    heartbeats: HeartbeatService,
    recommender: StubRecommender,
    make_hub_user: MakeHubUser,
    make_node: MakeNode,
) -> None:
    user = await make_hub_user()
    node = await make_node(user)
    token = await enroll(hub_context, user.id, node.public_id)
    recommender.release = Release(version="v1.4.0", sequence=SEQUENCE + 1)
    assert await heartbeats.handle(token, report()) == Recommendation("v1.4.0", SEQUENCE + 1)
    # 替身看到的是写入之后的节点，它记下的推荐也一起提交
    assert recommender.seen_versions == [report_body()["version"]]
    assert (await load_node(hub_context, node.id)).offered_sequence == SEQUENCE + 1


async def test_wired_service_recommends_stored_release(
    hub_context: HubContext, make_hub_user: MakeHubUser, make_node: MakeNode
) -> None:
    """容器里接的是真正的推荐服务：推荐完成的版本能走到响应里。"""
    now = now_millis()
    async with hub_context.session_factory() as session:
        session.add(
            Release(
                version="v1.4.0",
                sequence=SEQUENCE + 1,
                min_sequence=0,
                security_sequence=0,
                install_sha256="0" * SHA256_HEX_LENGTH,
                state=ReleaseState.COMPLETED,
                created_at=now,
                gmt_create=now,
                gmt_modified=now,
            )
        )
        await session.commit()
    user = await make_hub_user()
    token = await enroll(hub_context, user.id, (await make_node(user)).public_id)
    for policy in UpdatePolicy:
        answer = await hub_context.heartbeats.handle(token, report(update_policy=policy.value))
        assert answer == Recommendation("v1.4.0", SEQUENCE + 1)
    assert await hub_context.heartbeats.handle(token, report(highest_sequence=SEQUENCE + 1)) is None


async def test_recommend_failure_keeps_old_state(
    hub_context: HubContext, make_hub_user: MakeHubUser, make_node: MakeNode
) -> None:
    class Broken:
        async def recommend_for(self, _session: AsyncSession, _node: Node, _now: int) -> Release | None:
            raise RuntimeError("recommend failed")

    user = await make_hub_user()
    node = await make_node(user)
    token = await enroll(hub_context, user.id, node.public_id)
    service = HeartbeatService(hub_context.session_factory, Broken(), WindowRateLimiter(HEARTBEAT_MAX_PER_HOUR))
    with pytest.raises(RuntimeError):
        await service.handle(token, report())
    assert (await load_node(hub_context, node.id)).last_seen_at is None


async def test_revoked_rotated_and_unknown_tokens_are_refused(
    hub_context: HubContext, heartbeats: HeartbeatService, make_hub_user: MakeHubUser, make_node: MakeNode
) -> None:
    user = await make_hub_user()
    node = await make_node(user)
    old = await enroll(hub_context, user.id, node.public_id)
    pending = await hub_context.node_enroll.issue_token(user.id, node.public_id)
    await heartbeats.handle(old, report())
    new = await hub_context.node_enroll.register(register_form(pending.plain))
    await heartbeats.handle(new, report())
    for token in (old, secrets.token_urlsafe(NODE_TOKEN_BYTES)):
        with pytest.raises(NodeTokenInvalidError):
            await heartbeats.handle(token, report())
    async with hub_context.session_factory() as session:
        await node_dao.revoke_for_user(session, user.id, now_millis())
        await session.commit()
    with pytest.raises(NodeTokenInvalidError):
        await heartbeats.handle(new, report())
    # 重新登记即可恢复
    assert await heartbeats.handle(await enroll(hub_context, user.id, node.public_id), report()) is None


async def test_heartbeat_racing_with_disable_keeps_revocation(
    hub_context: HubContext, heartbeats: HeartbeatService, make_hub_user: MakeHubUser, make_node: MakeNode
) -> None:
    user = await make_hub_user()
    node = await make_node(user)
    token = await enroll(hub_context, user.id, node.public_id)
    results = await asyncio.gather(
        *(heartbeats.handle(token, report()) for _ in range(5)),
        disable_user(hub_context, user.id),
        return_exceptions=True,
    )
    assert all(result is None or isinstance(result, NodeTokenInvalidError) for result in results)
    assert (await load_node(hub_context, node.id)).token_hash is None


async def test_limit_is_per_token(
    hub_context: HubContext, heartbeats: HeartbeatService, make_hub_user: MakeHubUser, make_node: MakeNode
) -> None:
    user = await make_hub_user()
    first = await enroll(hub_context, user.id, (await make_node(user)).public_id)
    second = await enroll(hub_context, user.id, (await make_node(user)).public_id)
    for _ in range(HEARTBEAT_MAX_PER_HOUR):
        await heartbeats.handle(first, report())
    with pytest.raises(HeartbeatLimitedError):
        await heartbeats.handle(first, report())
    assert await heartbeats.handle(second, report()) is None


def _last_update(**overrides: Any) -> dict[str, Any]:
    return {"sequence": 1, "result": "succeeded", "error_code": "", "finished_at": 1, **overrides}


@pytest.mark.parametrize(
    "overrides",
    [
        {"protocol": 2},
        {"protocol": True},
        {"protocol": "1"},
        {"arch": "riscv64"},
        {"version": "1.2.3"},
        {"version": "v1.2.3\n"},
        {"version": "v01.2.3"},
        {"version": None},
        {"sequence": -1},
        {"sequence": 1_000_001},
        {"sequence": 1.0},
        {"highest_sequence": "3"},
        {"update_policy": "never"},
        {"is_healthy": 1},
        {"slots_total": 1000},
        {"slots_used": -1},
        {"unknown": 1},
        {"last_update": {}},
        {"last_update": _last_update(result="unknown")},
        {"last_update": _last_update(error_code="disk exploded")},
        {"last_update": _last_update(error_code=None)},
        {"last_update": _last_update(finished_at=-1)},
        {"last_update": _last_update(finished_at=2**63)},
        {"last_update": _last_update(message="text")},
    ],
    ids=str,
)
def test_bad_report_is_refused(overrides: dict[str, Any]) -> None:
    with pytest.raises(NodeRequestInvalidError):
        report(**overrides)


@pytest.mark.parametrize("name", sorted(report_body()))
def test_every_field_is_required(name: str) -> None:
    body = report_body()
    del body[name]
    with pytest.raises(NodeRequestInvalidError):
        parse_node_request(NodeReport, json.dumps(body).encode("utf-8"))


def test_empty_version_and_success_are_accepted() -> None:
    parsed = report(version="", last_update=_last_update())
    assert parsed.version == ""
    assert parsed.last_update is not None and parsed.last_update.error_code == ""
