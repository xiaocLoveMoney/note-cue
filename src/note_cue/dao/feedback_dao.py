"""feedback 表数据访问（按用户隔离）。"""

from collections.abc import Sequence

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.consts.bulk_consts import FeedbackSource
from note_cue.consts.item_consts import ItemOrigin
from note_cue.dao.errors import wrap_dao_errors
from note_cue.model.orm import Feedback, NoticeItem


@wrap_dao_errors
async def insert_feedback(session: AsyncSession, feedback: Feedback) -> None:
    """新增一条反馈（调用方负责提交）。调用方构造对象时必须填 ``user_id``。"""
    session.add(feedback)


@wrap_dao_errors
async def list_recent(session: AsyncSession, user_id: int, limit: int) -> list[Feedback]:
    """该用户最近的单条人工反馈（few-shot 用），按 id 升序返回，保证 prompt 前缀稳定以命中缓存。

    批量操作产生的反馈不取：批量是清理不是示范，几百条同样的忽略会把单条纠正全部挤出窗口。
    手动新建的与学习平台的事务上的反馈也不取：它们没有群消息原文，做不成样例。
    """
    newest = (
        select(Feedback.id)
        .join(NoticeItem, NoticeItem.id == Feedback.item_id)
        .where(
            Feedback.user_id == user_id,
            Feedback.source == FeedbackSource.SINGLE,
            NoticeItem.origin == ItemOrigin.GROUP,
        )
        .order_by(Feedback.id.desc())
        .limit(limit)
        .scalar_subquery()
    )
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


@wrap_dao_errors
async def list_for_export(session: AsyncSession, user_id: int, limit: int) -> list[Feedback]:
    """该用户最近的全部反馈（数据导出用，含批量操作产生的），按 id 升序返回，最多 ``limit`` 条。"""
    newest = select(Feedback.id).where(Feedback.user_id == user_id).order_by(Feedback.id.desc()).limit(limit)
    statement = (
        select(Feedback)
        .where(Feedback.user_id == user_id, Feedback.id.in_(newest.scalar_subquery()))
        .order_by(Feedback.id)
    )
    return list(await session.scalars(statement))


@wrap_dao_errors
async def insert_feedbacks(session: AsyncSession, feedbacks: Sequence[Feedback]) -> None:
    """批量新增反馈并刷新出 id（调用方负责提交）。调用方构造对象时必须填 ``user_id``。"""
    session.add_all(feedbacks)
    await session.flush()


@wrap_dao_errors
async def delete_by_ids(session: AsyncSession, user_id: int, feedback_ids: Sequence[int]) -> int:
    """按 id 删除该用户的反馈（撤销批量操作时用，调用方负责提交）。

    Returns:
        删除的条数。
    """
    if not feedback_ids:
        return 0
    statement = (
        delete(Feedback)
        .where(Feedback.user_id == user_id, Feedback.id.in_(feedback_ids))
        .execution_options(synchronize_session=False)
    )
    result = await session.execute(statement)
    return result.rowcount
