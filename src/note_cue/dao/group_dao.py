"""group_info 表数据访问（按用户隔离，主键 ``(user_id, group_id)``）。"""

from collections.abc import Collection

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.dao.dialect import upsert_insert
from note_cue.dao.errors import wrap_dao_errors
from note_cue.model.orm import GroupInfo


@wrap_dao_errors
async def get_group(session: AsyncSession, user_id: int, group_id: int) -> GroupInfo | None:
    """按群号查询该用户的群。"""
    statement = select(GroupInfo).where(GroupInfo.user_id == user_id, GroupInfo.group_id == group_id)
    return await session.scalar(statement)


@wrap_dao_errors
async def list_groups(session: AsyncSession, user_id: int) -> list[GroupInfo]:
    """列出该用户的全部群，按群号排序。"""
    statement = select(GroupInfo).where(GroupInfo.user_id == user_id).order_by(GroupInfo.group_id)
    return list(await session.scalars(statement))


@wrap_dao_errors
async def get_group_names(session: AsyncSession, user_id: int) -> dict[int, str]:
    """群号到群名的映射。"""
    rows = await session.execute(select(GroupInfo.group_id, GroupInfo.name).where(GroupInfo.user_id == user_id))
    return {group_id: name for group_id, name in rows}


@wrap_dao_errors
async def get_group_labels(session: AsyncSession, user_id: int) -> dict[int, str]:
    """群号到显示名的映射：自己写的备注优先，其次群名；两者都空的群不在内。"""
    statement = select(GroupInfo.group_id, GroupInfo.note, GroupInfo.name).where(GroupInfo.user_id == user_id)
    rows = await session.execute(statement)
    return {group_id: note or name for group_id, note, name in rows if note or name}


@wrap_dao_errors
async def insert_if_absent(
    session: AsyncSession, user_id: int, group_id: int, *, name: str, note: str, tier: str, now: int
) -> bool:
    """群不存在时插入；已存在（含并发插入）时什么也不做（调用方负责提交）。

    Returns:
        是否插入了新行。
    """
    statement = (
        upsert_insert(session, GroupInfo)
        .values(user_id=user_id, group_id=group_id, name=name, note=note, tier=tier, gmt_create=now, gmt_modified=now)
        .on_conflict_do_nothing(index_elements=[GroupInfo.user_id, GroupInfo.group_id])
        .returning(GroupInfo.group_id)
    )
    return (await session.execute(statement)).scalar_one_or_none() is not None


@wrap_dao_errors
async def update_tier(session: AsyncSession, user_id: int, group_id: int, tier: str, now: int) -> bool:
    """修改群分级（调用方负责提交）。

    Returns:
        是否更新了；False 表示该用户没有这个群。
    """
    statement = (
        update(GroupInfo)
        .where(GroupInfo.user_id == user_id, GroupInfo.group_id == group_id)
        .values(tier=tier, gmt_modified=now)
        .execution_options(synchronize_session=False)
    )
    return (await session.execute(statement)).rowcount > 0


@wrap_dao_errors
async def list_existing_ids(session: AsyncSession, user_id: int, group_ids: Collection[int]) -> set[int]:
    """给定群号中确实属于该用户的那些（``IN`` 参数绑定）。"""
    if not group_ids:
        return set()
    statement = select(GroupInfo.group_id).where(GroupInfo.user_id == user_id, GroupInfo.group_id.in_(group_ids))
    result = await session.scalars(statement)
    return set(result)


@wrap_dao_errors
async def update_tiers(
    session: AsyncSession, user_id: int, group_ids: Collection[int], tier: str, modified_at: int
) -> int:
    """把该用户的一批群设为同一分级，返回实际更新的行数。不提交，事务由调用方控制。"""
    if not group_ids:
        return 0
    statement = (
        update(GroupInfo)
        .where(GroupInfo.user_id == user_id, GroupInfo.group_id.in_(group_ids))
        .values(tier=tier, gmt_modified=modified_at)
        .execution_options(synchronize_session=False)
    )
    result = await session.execute(statement)
    return result.rowcount
