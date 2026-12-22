"""announcement 表数据访问（系统公告，全站共用）。"""

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.dao.errors import wrap_dao_errors
from note_cue.model.orm import Announcement


@wrap_dao_errors
async def insert_announcement(session: AsyncSession, announcement: Announcement) -> Announcement:
    """新增公告并刷新出 id（调用方负责提交）。"""
    session.add(announcement)
    await session.flush()
    return announcement


@wrap_dao_errors
async def get_announcement(session: AsyncSession, announcement_id: int) -> Announcement | None:
    """按 id 查询。"""
    return await session.scalar(select(Announcement).where(Announcement.id == announcement_id))


@wrap_dao_errors
async def list_active(session: AsyncSession, limit: int) -> list[Announcement]:
    """生效中的公告，新的在前，最多 ``limit`` 条（每个页面顶部显示）。"""
    statement = (
        select(Announcement)
        .where(Announcement.is_active.is_(True))
        .order_by(Announcement.gmt_create.desc(), Announcement.id.desc())
        .limit(limit)
    )
    return list(await session.scalars(statement))


@wrap_dao_errors
async def list_page(session: AsyncSession, page: int, page_size: int) -> tuple[list[Announcement], int]:
    """分页列出全部公告，新的在前。

    Returns:
        (当前页公告, 总数)。
    """
    total = int(await session.scalar(select(func.count()).select_from(Announcement)) or 0)
    statement = (
        select(Announcement)
        .order_by(Announcement.gmt_create.desc(), Announcement.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    return list(await session.scalars(statement)), total


@wrap_dao_errors
async def update_body(session: AsyncSession, announcement_id: int, body: str, now: int) -> bool:
    """修改公告正文。"""
    statement = (
        update(Announcement)
        .where(Announcement.id == announcement_id)
        .values(body=body, gmt_modified=now)
        .execution_options(synchronize_session=False)
    )
    return (await session.execute(statement)).rowcount > 0


@wrap_dao_errors
async def set_active(session: AsyncSession, announcement_id: int, *, is_active: bool, now: int) -> bool:
    """启用或停用公告。"""
    statement = (
        update(Announcement)
        .where(Announcement.id == announcement_id)
        .values(is_active=is_active, gmt_modified=now)
        .execution_options(synchronize_session=False)
    )
    return (await session.execute(statement)).rowcount > 0


@wrap_dao_errors
async def delete_announcement(session: AsyncSession, announcement_id: int) -> bool:
    """删除公告。"""
    return (await session.execute(delete(Announcement).where(Announcement.id == announcement_id))).rowcount > 0
