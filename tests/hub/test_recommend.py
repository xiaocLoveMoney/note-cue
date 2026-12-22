"""推荐哪个版本：纯函数 ``recommend``，以及带名额分配的 ``ReleaseService.recommend_for``。"""

import asyncio
from itertools import product
from typing import Any

import pytest
from sqlalchemy import event

from note_cue.consts.setting_consts import SystemSettingKey
from note_cue.dao import app_setting_dao
from note_cue_hub.app_context import HubContext
from note_cue_hub.consts.node_consts import UpdateResult
from note_cue_hub.consts.release_consts import OFFER_TIMEOUT_MINUTES, ROLLOUT_CONCURRENCY, ReleaseState
from note_cue_hub.dao import node_dao, release_dao
from note_cue_hub.model.orm import Node, Release
from note_cue_hub.service.recommend import RECOMMENDABLE_STATES, recommend
from tests.fakes import TestUser
from tests.hub.conftest import MakeHubUser, MakeNode
from tests.hub.release_fakes import HOUR, MINUTE, NOW, make_release, memory_node, node_values, offered, reported

HIDDEN_STATES = (
    ReleaseState.AVAILABLE,
    ReleaseState.PAUSED,
    ReleaseState.WITHDRAWN,
    ReleaseState.SUPERSEDED,
)


def picked(node: Node, *releases: Release, **options: bool) -> int | None:
    best = recommend(node, releases, **options)
    return best.sequence if best is not None else None


@pytest.mark.parametrize("auto", [True, False])
@pytest.mark.parametrize("state", HIDDEN_STATES)
def test_hidden_states_are_never_recommended(state: ReleaseState, auto: bool) -> None:
    node = memory_node(1, 1, auto=auto)
    options = {"is_canary_owner": True, "has_rollout_slot": True}
    assert picked(node, make_release(2, state), **options) is None


@pytest.mark.parametrize(
    ("state", "auto", "is_canary_owner", "has_slot", "is_offered"),
    [
        (ReleaseState.COMPLETED, True, False, False, True),
        (ReleaseState.COMPLETED, False, False, False, True),
        (ReleaseState.CANARY, True, True, False, True),
        (ReleaseState.CANARY, True, False, True, False),
        (ReleaseState.CANARY, False, True, True, False),
        (ReleaseState.ROLLING, True, False, True, True),
        (ReleaseState.ROLLING, True, True, False, False),
        (ReleaseState.ROLLING, False, False, False, True),
    ],
)
def test_state_and_policy(
    state: ReleaseState, auto: bool, is_canary_owner: bool, has_slot: bool, is_offered: bool
) -> None:
    best = picked(
        memory_node(1, 1, auto=auto),
        make_release(2, state),
        is_canary_owner=is_canary_owner,
        has_rollout_slot=has_slot,
    )
    assert best == (2 if is_offered else None)


def test_newest_wins_regardless_of_order() -> None:
    assert picked(memory_node(1, 1), make_release(3), make_release(4), make_release(2)) == 4


def test_old_version_gets_the_intermediate_release_first() -> None:
    releases = (make_release(3), make_release(5), make_release(9, min_sequence=5))
    assert picked(memory_node(1, 2), *releases) == 5
    assert picked(memory_node(1, 5), *releases) == 9


def test_locally_rolled_back_release_is_not_recommended_again() -> None:
    node = memory_node(1, 3, highest_sequence=5)
    assert picked(node, make_release(4), make_release(5)) is None
    assert picked(node, make_release(5), make_release(6)) == 6


# ---------- recommend_for ----------


async def save(context: HubContext, *releases: Release) -> None:
    async with context.session_factory() as session:
        session.add_all(releases)
        await session.commit()


async def beat(context: HubContext, node: Node, now: int = NOW, **values: Any) -> int | None:
    """模拟一次上报：先写入上报内容，再取推荐，一起提交。"""
    async with context.session_factory() as session:
        row = await node_dao.get_by_public_id(session, node.public_id)
        assert row is not None
        for name, value in {"last_seen_at": now, **values}.items():
            setattr(row, name, value)
        await session.flush()
        best = await context.releases.recommend_for(session, row, now)
        await session.commit()
    return best.sequence if best is not None else None


async def reload(context: HubContext, node: Node) -> Node:
    async with context.session_factory() as session:
        row = await node_dao.get_by_public_id(session, node.public_id)
    assert row is not None
    return row


@pytest.fixture
async def user(make_hub_user: MakeHubUser) -> TestUser:
    return await make_hub_user()


async def test_offer_is_recorded_once(hub_context: HubContext, make_node: MakeNode, user: TestUser) -> None:
    await save(hub_context, make_release(2))
    node = await make_node(user, **node_values(1))
    assert await beat(hub_context, node) == 2
    assert await beat(hub_context, node, NOW + MINUTE) == 2
    row = await reload(hub_context, node)
    assert (row.offered_sequence, row.offered_at) == (2, NOW)


async def test_nothing_to_recommend(hub_context: HubContext, make_node: MakeNode, user: TestUser) -> None:
    node = await make_node(user, **node_values(2))
    assert await beat(hub_context, node) is None
    await save(hub_context, make_release(2))
    assert await beat(hub_context, node) is None
    assert (await reload(hub_context, node)).offered_sequence is None


async def test_canary_goes_only_to_the_initial_owner(
    hub_context: HubContext, make_node: MakeNode, make_hub_user: MakeHubUser, user: TestUser
) -> None:
    owner = await make_hub_user()
    async with hub_context.session_factory() as session:
        await app_setting_dao.upsert_value(session, SystemSettingKey.INITIAL_OWNER_ID, str(owner.id), NOW)
        await session.commit()
    await save(hub_context, make_release(2, ReleaseState.CANARY, canary_started_at=NOW))
    assert await beat(hub_context, await make_node(owner, **node_values(1))) == 2
    assert await beat(hub_context, await make_node(owner, **node_values(1, auto=False))) is None
    assert await beat(hub_context, await make_node(user, **node_values(1))) is None


async def nodes_of_different_users(
    make_node: MakeNode, make_hub_user: MakeHubUser, count: int, **values: Any
) -> list[Node]:
    """每人一台装着旧版本的自动更新服务器；名额按用户计。"""
    return [await make_node(await make_hub_user(), **node_values(1, **values)) for _ in range(count)]


async def test_rolling_is_offered_in_batches(
    hub_context: HubContext, make_node: MakeNode, make_hub_user: MakeHubUser, user: TestUser
) -> None:
    await save(hub_context, make_release(2, ReleaseState.ROLLING, rollout_started_at=NOW))
    nodes = await nodes_of_different_users(make_node, make_hub_user, ROLLOUT_CONCURRENCY + 2)
    batch, waiting = nodes[:ROLLOUT_CONCURRENCY], nodes[ROLLOUT_CONCURRENCY:]
    assert [await beat(hub_context, node) for node in batch] == [2] * ROLLOUT_CONCURRENCY
    assert await beat(hub_context, waiting[0]) is None
    # 手动更新的不占名额，也不受名额限制
    manual = await make_node(user, **node_values(1, auto=False))
    assert await beat(hub_context, manual) == 2
    assert (await reload(hub_context, manual)).offered_sequence is None
    # 已经轮到的再次上报，结果不变
    assert await beat(hub_context, batch[0], NOW + MINUTE) == 2
    # 有一台有了结果，让出一个名额
    done = {**node_values(2), **reported(2, UpdateResult.SUCCEEDED, NOW + MINUTE)}
    assert await beat(hub_context, batch[0], NOW + 2 * MINUTE, **done) is None
    assert await beat(hub_context, waiting[0], NOW + 2 * MINUTE) == 2
    assert await beat(hub_context, waiting[1], NOW + 2 * MINUTE) is None
    # 超时没有结果的也让出名额，自己仍然能拿到
    later = NOW + OFFER_TIMEOUT_MINUTES * MINUTE
    assert await beat(hub_context, waiting[1], later) == 2
    assert await beat(hub_context, batch[1], later) == 2


async def test_concurrent_heartbeats_do_not_exceed_the_batch(
    hub_context: HubContext, make_node: MakeNode, make_hub_user: MakeHubUser
) -> None:
    await save(hub_context, make_release(2, ReleaseState.ROLLING, rollout_started_at=NOW))
    nodes = await nodes_of_different_users(make_node, make_hub_user, ROLLOUT_CONCURRENCY * 3)
    results = await asyncio.gather(*(beat(hub_context, node) for node in nodes))
    assert results.count(2) == ROLLOUT_CONCURRENCY


async def test_one_user_gets_one_offer_at_a_time(hub_context: HubContext, make_node: MakeNode, user: TestUser) -> None:
    await save(hub_context, make_release(2, ReleaseState.ROLLING, rollout_started_at=NOW))
    nodes = [await make_node(user, **node_values(1)) for _ in range(ROLLOUT_CONCURRENCY)]
    results = await asyncio.gather(*(beat(hub_context, node) for node in nodes))
    assert results.count(2) == 1


async def test_waiting_node_still_gets_the_completed_release(
    hub_context: HubContext, make_node: MakeNode, make_hub_user: MakeHubUser, user: TestUser
) -> None:
    await save(hub_context, make_release(2), make_release(3, ReleaseState.ROLLING, rollout_started_at=NOW))
    for node in await nodes_of_different_users(make_node, make_hub_user, ROLLOUT_CONCURRENCY):
        assert await beat(hub_context, node) == 3
    assert await beat(hub_context, await make_node(user, **node_values(1))) == 2


async def test_rolled_back_node_keeps_the_offer_without_a_slot(
    hub_context: HubContext, make_node: MakeNode, make_hub_user: MakeHubUser, user: TestUser
) -> None:
    """更新失败并自动恢复的不会自动重试，但主人可以在本机点重试，所以仍要推荐；它不占名额。"""
    await save(hub_context, make_release(2, ReleaseState.ROLLING, rollout_started_at=NOW))
    failed = {**node_values(1), **offered(2, NOW - HOUR), **reported(2, UpdateResult.ROLLED_BACK, NOW - MINUTE)}
    node = await make_node(user, **failed)
    assert await beat(hub_context, node) == 2
    batch = await nodes_of_different_users(make_node, make_hub_user, ROLLOUT_CONCURRENCY)
    assert [await beat(hub_context, item) for item in batch] == [2] * ROLLOUT_CONCURRENCY


class _Statements:
    """记下期间执行的 SQL。"""

    def __init__(self, context: HubContext) -> None:
        self._engine = context.engine.sync_engine
        self.seen: list[str] = []

    def _record(self, _connection: Any, _cursor: Any, statement: str, *_: Any) -> None:
        self.seen.append(statement)

    def __enter__(self) -> list[str]:
        event.listen(self._engine, "before_cursor_execute", self._record)
        return self.seen

    def __exit__(self, *_: object) -> None:
        event.remove(self._engine, "before_cursor_execute", self._record)


async def test_candidate_query_matches_the_pure_rules(hub_context: HubContext) -> None:
    """候选版本在 SQL 里先筛过；结果必须与把全部版本交给 ``recommend`` 一致。"""
    states = list(ReleaseState)
    releases = [
        make_release(sequence, states[sequence % len(states)], min_sequence=minimum)
        for sequence, minimum in enumerate((0, 0, 1, 0, 3, 2, 5, 0, 7, 4, 9, 11, 6, 0, 13), start=1)
    ]
    await save(hub_context, *releases)
    async with hub_context.session_factory() as session:
        for current in range(len(releases) + 1):
            for highest in range(current, len(releases) + 1):
                found = await release_dao.list_candidates(
                    session, RECOMMENDABLE_STATES, highest_sequence=highest, current_sequence=current
                )
                for auto, is_owner, has_slot in product((True, False), repeat=3):
                    node = memory_node(1, current, highest_sequence=highest, auto=auto)
                    options = {"is_canary_owner": is_owner, "has_rollout_slot": has_slot}
                    assert picked(node, *found, **options) == picked(node, *releases, **options)


async def test_up_to_date_node_reads_no_release_and_no_owner(
    hub_context: HubContext, make_node: MakeNode, user: TestUser
) -> None:
    await save(hub_context, *(make_release(n, notes="说明") for n in range(1, 6)))
    node = await make_node(user, **node_values(5))
    async with hub_context.session_factory() as session:
        found = await release_dao.list_candidates(session, RECOMMENDABLE_STATES, highest_sequence=5, current_sequence=5)
    assert found == []
    with _Statements(hub_context) as seen:
        assert await beat(hub_context, node) is None
    assert [statement for statement in seen if "app_setting" in statement] == []
    assert [statement for statement in seen if "notes" in statement] == []


async def test_latest_installable_is_the_newest_completed(hub_context: HubContext) -> None:
    async def latest() -> int | None:
        async with hub_context.session_factory() as session:
            release = await hub_context.releases.latest_installable(session)
        return release.sequence if release is not None else None

    await save(hub_context, make_release(5, ReleaseState.ROLLING), make_release(6, ReleaseState.WITHDRAWN))
    assert await latest() is None
    await save(hub_context, make_release(3), make_release(4))
    assert await latest() == 4
