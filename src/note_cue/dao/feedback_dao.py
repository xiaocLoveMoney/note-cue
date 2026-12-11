"""feedback 表数据访问。"""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.dao.errors import wrap_dao_errors
from note_cue.model.orm import Feedback


@wrap_dao_errors
async def insert_feedback(session: AsyncSession, feedback: Feedback) -> None:
    """新增一条反馈（调用方负责提交）。"""
    session.add(feedback)


@wrap_dao_errors
async def list_recent(session: AsyncSession, limit: int) -> list[Feedback]:
    """最近的反馈，按 id 升序返回，保证 prompt 前缀稳定以命中缓存。"""
    newest = select(Feedback.id).order_by(Feedback.id.desc()).limit(limit).scalar_subquery()
    statement = select(Feedback).where(Feedback.id.in_(newest)).order_by(Feedback.id)
    return list(await session.scalars(statement))


@wrap_dao_errors
async def list_for_item(session: AsyncSession, item_id: int) -> list[Feedback]:
    """某个事务的全部反馈。"""
    statement = select(Feedback).where(Feedback.item_id == item_id).order_by(Feedback.id)
    return list(await session.scalars(statement))
