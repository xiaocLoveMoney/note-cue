"""sync_cursor 表数据访问。"""

from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.dao.errors import wrap_dao_errors
from note_cue.model.orm import SyncCursor


@wrap_dao_errors
async def get_cursor(session: AsyncSession, group_id: int) -> SyncCursor | None:
    """查询某个群的同步进度。"""
    return await session.get(SyncCursor, group_id)


@wrap_dao_errors
async def save_cursor(session: AsyncSession, cursor: SyncCursor) -> None:
    """新增或更新同步进度（调用方负责提交）。"""
    await session.merge(cursor)
