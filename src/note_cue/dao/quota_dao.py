"""配额用到的数据访问：关注群数、超限的新群改为忽略、过期原始消息的分批清理（全部按用户隔离）。"""

from collections.abc import Collection

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.consts.group_consts import GroupTier
from note_cue.consts.quota_consts import UNKNOWN_SENT_AT
from note_cue.dao.errors import wrap_dao_errors
from note_cue.model.orm import AppUser, GroupInfo, ItemSource, NoticeItem, RawMessage


@wrap_dao_errors
async def lock_user(session: AsyncSession, user_id: int) -> None:
    """占住该用户的账号行直到事务结束，让「先数群数再改分级」在并发下串行。

    用不改变任何值的 UPDATE，而不是 ``SELECT ... FOR UPDATE``：后者在 SQLite 上不起作用。
    """
    statement = (
        update(AppUser)
        .where(AppUser.id == user_id)
        .values(gmt_modified=AppUser.gmt_modified)
        .execution_options(synchronize_session=False)
    )
    await session.execute(statement)


@wrap_dao_errors
async def count_followed_groups(session: AsyncSession, user_id: int) -> int:
    """该用户关注的群数：分级不是「忽略」的群。"""
    statement = (
        select(func.count())
        .select_from(GroupInfo)
        .where(GroupInfo.user_id == user_id, GroupInfo.tier != GroupTier.IGNORE)
    )
    return int(await session.scalar(statement) or 0)


@wrap_dao_errors
async def ignore_groups(session: AsyncSession, user_id: int, group_ids: Collection[int], now: int) -> None:
    """把该用户的这些群改为「忽略」（调用方负责提交）；会话里已加载的群对象同步更新。"""
    if not group_ids:
        return
    statement = (
        update(GroupInfo)
        .where(GroupInfo.user_id == user_id, GroupInfo.group_id.in_(sorted(group_ids)))
        .values(tier=GroupTier.IGNORE, gmt_modified=now)
        .execution_options(synchronize_session="fetch")
    )
    await session.execute(statement)


@wrap_dao_errors
async def delete_expired_messages(session: AsyncSession, user_id: int, sent_before: int, limit: int) -> int:
    """删除该用户一批过期的原始消息（调用方负责提交）。

    仍是某个事务来源的消息不删：``item_source`` 会随它级联删除，事务详情、改期匹配与提醒里的来源就没了。
    查找与删除在同一条语句里，SQLite 下不会从读事务升级成写事务。

    Args:
        sent_before: 发送时间早于它的算过期；没有发送时间的不删。
        limit: 本批最多删除的条数。

    Returns:
        删除的条数；小于 ``limit`` 说明已经清完。
    """
    referenced = (
        select(ItemSource.raw_message_id)
        .join(NoticeItem, NoticeItem.id == ItemSource.item_id)
        .where(NoticeItem.user_id == user_id)
    )
    expired = (
        select(RawMessage.id)
        .where(
            RawMessage.user_id == user_id,
            RawMessage.sent_at > UNKNOWN_SENT_AT,
            RawMessage.sent_at < sent_before,
            RawMessage.id.not_in(referenced),
        )
        .limit(limit)
    )
    statement = (
        delete(RawMessage)
        .where(RawMessage.user_id == user_id, RawMessage.id.in_(expired))
        .execution_options(synchronize_session=False)
    )
    return (await session.execute(statement)).rowcount
