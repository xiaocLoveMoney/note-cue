"""notification_log 表数据访问。"""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.dao.errors import wrap_dao_errors
from note_cue.model.orm import NotificationLog


@wrap_dao_errors
async def exists(session: AsyncSession, dedup_key: str) -> bool:
    """该去重键是否已经成功推送过。"""
    statement = select(NotificationLog.id).where(NotificationLog.dedup_key == dedup_key)
    return await session.scalar(statement) is not None


@wrap_dao_errors
async def insert_log(session: AsyncSession, log: NotificationLog) -> None:
    """记录一次推送（调用方负责提交）。"""
    session.add(log)


@wrap_dao_errors
async def list_for_item(session: AsyncSession, item_id: int) -> list[NotificationLog]:
    """某个事务的推送记录。"""
    statement = select(NotificationLog).where(NotificationLog.item_id == item_id).order_by(NotificationLog.id)
    return list(await session.scalars(statement))


@wrap_dao_errors
async def list_recent_by_channel(session: AsyncSession, channel: str, limit: int) -> list[NotificationLog]:
    """某个渠道最近的推送记录，新的在前。"""
    statement = (
        select(NotificationLog)
        .where(NotificationLog.channel == channel)
        .order_by(NotificationLog.id.desc())
        .limit(limit)
    )
    return list(await session.scalars(statement))
