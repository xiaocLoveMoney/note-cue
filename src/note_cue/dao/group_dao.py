"""group_info 表数据访问。"""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.dao.errors import wrap_dao_errors
from note_cue.model.orm import GroupInfo


@wrap_dao_errors
async def get_group(session: AsyncSession, group_id: int) -> GroupInfo | None:
    """按群号查询。"""
    return await session.get(GroupInfo, group_id)


@wrap_dao_errors
async def list_groups(session: AsyncSession) -> list[GroupInfo]:
    """列出全部群，按群号排序。"""
    result = await session.scalars(select(GroupInfo).order_by(GroupInfo.group_id))
    return list(result)


@wrap_dao_errors
async def get_group_names(session: AsyncSession) -> dict[int, str]:
    """群号到群名的映射。"""
    rows = await session.execute(select(GroupInfo.group_id, GroupInfo.name))
    return {group_id: name for group_id, name in rows}


@wrap_dao_errors
async def save_group(session: AsyncSession, group: GroupInfo) -> None:
    """新增或更新一个群（调用方负责提交）。"""
    await session.merge(group)
