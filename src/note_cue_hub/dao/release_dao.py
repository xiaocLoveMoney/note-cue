"""release 表数据访问。状态变化一律用带条件的 UPDATE：调度器与管理员同时操作时只有一个生效。"""

from collections.abc import Collection
from dataclasses import dataclass
from typing import Any

from sqlalchemy import and_, case, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from note_cue.dao.errors import wrap_dao_errors
from note_cue_hub.consts.node_consts import FAILURE_RESULTS, UpdatePolicy
from note_cue_hub.consts.release_consts import ReleaseState
from note_cue_hub.dao.page import Page
from note_cue_hub.model.orm import Node, Release


@dataclass(frozen=True, slots=True)
class ReleaseResults:
    """一个版本在各服务器上的结果，手动与自动更新的都算，按最近一次上报统计。

    Attributes:
        succeeded: 装着这个版本或更新版本的台数。
        failed: 更新到这个版本失败、之后也没装上的台数。
    """

    succeeded: int = 0
    failed: int = 0


@wrap_dao_errors
async def get_release(session: AsyncSession, sequence: int) -> Release | None:
    """按发布序号取版本；不存在返回 None。"""
    return await session.scalar(
        select(Release).where(Release.sequence == sequence).execution_options(populate_existing=True)
    )


@wrap_dao_errors
async def list_conflicting(session: AsyncSession, sequence: int, version: str) -> list[Release]:
    """序号或版本号与给定值相同的版本，最多两条。"""
    statement = select(Release).where(or_(Release.sequence == sequence, Release.version == version))
    return list(await session.scalars(statement))


@wrap_dao_errors
async def list_page(session: AsyncSession, *, page: int, size: int) -> Page[Release]:
    """分页列出版本，新的在前。

    Args:
        session: 数据库会话。
        page: 页码，从 1 开始。
        size: 每页条数；上限由 Web 层校验。
    """
    total = int(await session.scalar(select(func.count()).select_from(Release)) or 0)
    statement = select(Release).order_by(Release.sequence.desc()).offset((page - 1) * size).limit(size)
    return Page(list(await session.scalars(statement)), total, page, size)


@wrap_dao_errors
async def list_by_states(session: AsyncSession, states: Collection[ReleaseState]) -> list[Release]:
    """处于这些状态的版本，新的在前；总是读库里的最新内容。"""
    statement = (
        select(Release)
        .where(Release.state.in_([state.value for state in states]))
        .order_by(Release.sequence.desc())
        .execution_options(populate_existing=True)
    )
    return list(await session.scalars(statement))


@wrap_dao_errors
async def list_candidates(
    session: AsyncSession, states: Collection[ReleaseState], *, highest_sequence: int, current_sequence: int
) -> list[Release]:
    """处于这些状态、只看序号这台服务器装得上的版本，新的在前；总是读库里的最新内容。

    每次上报都查一遍，所以条件写在语句里，已经最新的服务器一行都不读；条件与 ``recommend.is_eligible`` 相同。
    不取更新说明，读它会报错。

    Args:
        session: 数据库会话。
        states: 版本的状态。
        highest_sequence: 服务器装过的最高序号。
        current_sequence: 服务器现在的序号。
    """
    statement = (
        select(Release)
        .options(defer(Release.notes, raiseload=True))
        .where(
            Release.state.in_([state.value for state in states]),
            Release.sequence > highest_sequence,
            Release.min_sequence <= current_sequence,
        )
        .order_by(Release.sequence.desc())
        .execution_options(populate_existing=True)
    )
    return list(await session.scalars(statement))


@wrap_dao_errors
async def get_newest(session: AsyncSession, state: ReleaseState | None = None) -> Release | None:
    """序号最大的版本；给了状态时只在该状态里找。"""
    statement = select(Release).order_by(Release.sequence.desc()).limit(1)
    if state is not None:
        statement = statement.where(Release.state == state.value)
    return await session.scalar(statement)


@wrap_dao_errors
async def insert_release(session: AsyncSession, release: Release) -> None:
    """新增一个版本（调用方负责提交）。"""
    session.add(release)
    await session.flush()


@wrap_dao_errors
async def lock_release(session: AsyncSession, sequence: int) -> None:
    """锁住版本行直到事务结束，让分配名额的事务排队。

    用一条不改内容的 UPDATE 而不是 ``FOR UPDATE``：SQLite 会忽略后者，前者在两种数据库上都会拿到写锁。
    """
    await session.execute(
        update(Release)
        .where(Release.sequence == sequence)
        .values(gmt_modified=Release.gmt_modified)
        .execution_options(synchronize_session=False)
    )


@wrap_dao_errors
async def change_state(
    session: AsyncSession, sequence: int, *, from_states: Collection[ReleaseState], values: dict[str, Any]
) -> bool:
    """版本仍处于 ``from_states`` 时写入 ``values``（调用方负责提交）。

    Args:
        session: 调用方的会话。
        sequence: 发布序号。
        from_states: 允许的当前状态。
        values: 要写入的列，含新的 ``state``。

    Returns:
        是否改到了。
    """
    result = await session.execute(
        update(Release)
        .where(Release.sequence == sequence, Release.state.in_([state.value for state in from_states]))
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    return result.rowcount > 0


@wrap_dao_errors
async def supersede_older(
    session: AsyncSession, sequence: int, *, from_states: Collection[ReleaseState], now: int
) -> list[int]:
    """把更旧的、仍处于 ``from_states`` 的版本标为被取代（调用方负责提交）。返回它们的序号。"""
    statement = (
        update(Release)
        .where(Release.sequence < sequence, Release.state.in_([state.value for state in from_states]))
        .values(state=ReleaseState.SUPERSEDED.value, gmt_modified=now)
        .returning(Release.sequence)
        .execution_options(synchronize_session=False)
    )
    return sorted((await session.execute(statement)).scalars())


@wrap_dao_errors
async def list_rollout_nodes(session: AsyncSession, sequence: int) -> list[Node]:
    """推进灰度要看的服务器：还有令牌，且是自动更新的，或最近一次更新就是这个版本。"""
    statement = (
        select(Node)
        .where(
            Node.token_hash.is_not(None),
            or_(Node.update_policy == UpdatePolicy.AUTO.value, Node.last_update_sequence == sequence),
        )
        .order_by(Node.id)
        .execution_options(populate_existing=True)
    )
    return list(await session.scalars(statement))


@wrap_dao_errors
async def list_offered_nodes(session: AsyncSession, sequence: int) -> list[Node]:
    """最近一次推荐的就是这个版本的服务器，含已断开的。"""
    statement = select(Node).where(Node.offered_sequence == sequence).execution_options(populate_existing=True)
    return list(await session.scalars(statement))


@wrap_dao_errors
async def count_results(session: AsyncSession, sequences: Collection[int]) -> dict[int, ReleaseResults]:
    """统计这些版本的成功与失败台数，不含已吊销的服务器；没有任何结果的版本不在返回值里。"""
    has_succeeded = Node.sequence >= Release.sequence
    has_failed = and_(
        Node.sequence < Release.sequence,
        Node.last_update_sequence == Release.sequence,
        Node.last_update_result.in_([result.value for result in FAILURE_RESULTS]),
    )
    statement = (
        select(Release.sequence, func.sum(case((has_succeeded, 1), else_=0)), func.sum(case((has_failed, 1), else_=0)))
        .join(Node, or_(has_succeeded, has_failed))
        .where(Release.sequence.in_(sequences), Node.token_hash.is_not(None))
        .group_by(Release.sequence)
    )
    rows = await session.execute(statement)
    return {sequence: ReleaseResults(int(succeeded), int(failed)) for sequence, succeeded, failed in rows}
