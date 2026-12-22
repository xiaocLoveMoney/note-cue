"""sync_cursor 表数据访问（按用户隔离，主键 ``(user_id, group_id)``）。"""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.dao.dialect import greatest, upsert_insert
from note_cue.dao.errors import wrap_dao_errors
from note_cue.model.orm import SyncCursor


@wrap_dao_errors
async def get_cursor(session: AsyncSession, user_id: int, group_id: int) -> SyncCursor | None:
    """查询该用户某个群的同步进度。"""
    statement = select(SyncCursor).where(SyncCursor.user_id == user_id, SyncCursor.group_id == group_id)
    return await session.scalar(statement)


@wrap_dao_errors
async def save_cursor(session: AsyncSession, user_id: int, cursor: SyncCursor) -> None:
    """新增或更新同步进度（调用方负责提交）。``cursor.user_id`` 一律改写为 ``user_id``。"""
    cursor.user_id = user_id
    await session.merge(cursor)


@wrap_dao_errors
async def advance_cursor(
    session: AsyncSession, user_id: int, group_id: int, *, message_seq: int, notice_at: int, now: int
) -> None:
    """把进度推进到不小于给定值（只增不减），一条 upsert 完成，并发写也不会回退（调用方负责提交）。"""
    insert = upsert_insert(session, SyncCursor)
    statement = insert.values(
        user_id=user_id, group_id=group_id, last_message_seq=message_seq, last_notice_at=notice_at, gmt_modified=now
    ).on_conflict_do_update(
        index_elements=[SyncCursor.user_id, SyncCursor.group_id],
        set_={
            "last_message_seq": greatest(session, SyncCursor.last_message_seq, insert.excluded.last_message_seq),
            "last_notice_at": greatest(session, SyncCursor.last_notice_at, insert.excluded.last_notice_at),
            "gmt_modified": now,
        },
    )
    await session.execute(statement)


@wrap_dao_errors
async def get_last_message_seq(session: AsyncSession, user_id: int, group_id: int) -> int:
    """该用户某个群已同步到的最大消息序号；没有记录时为 0。"""
    statement = select(SyncCursor.last_message_seq).where(
        SyncCursor.user_id == user_id, SyncCursor.group_id == group_id
    )
    return int(await session.scalar(statement) or 0)
