"""feedback 表数据访问（按用户隔离）。"""

from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.dao.errors import wrap_dao_errors
from note_cue.model.orm import Feedback


@wrap_dao_errors
async def insert_feedback(session: AsyncSession, feedback: Feedback) -> None:
    """新增一条反馈（调用方负责提交）。调用方构造对象时必须填 ``user_id``。"""
    session.add(feedback)


@wrap_dao_errors
async def list_recent(session: AsyncSession, user_id: int, limit: int) -> list[Feedback]:
    """该用户最近的反馈，按 id 升序返回，保证 prompt 前缀稳定以命中缓存。"""
    newest = (
        select(Feedback.id).where(Feedback.user_id == user_id).order_by(Feedback.id.desc()).limit(limit)
    ).scalar_subquery()
    statement = select(Feedback).where(Feedback.user_id == user_id, Feedback.id.in_(newest)).order_by(Feedback.id)
    return list(await session.scalars(statement))


@wrap_dao_errors
async def list_for_item(session: AsyncSession, user_id: int, item_id: int) -> list[Feedback]:
    """该用户某个事务的全部反馈。"""
    statement = select(Feedback).where(Feedback.user_id == user_id, Feedback.item_id == item_id).order_by(Feedback.id)
    return list(await session.scalars(statement))


@wrap_dao_errors
async def list_item_ids_with_feedback(session: AsyncSession, user_id: int, item_ids: Sequence[int]) -> set[int]:
    """给定事务里有过该用户反馈的那些 id。"""
    if not item_ids:
        return set()
    statement = select(Feedback.item_id).where(Feedback.user_id == user_id, Feedback.item_id.in_(item_ids)).distinct()
    return set(await session.scalars(statement))
