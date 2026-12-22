"""按来源 QQ 的消息统计（按用户隔离），看板右栏用。"""

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.dao.errors import wrap_dao_errors
from note_cue.dao.item_dao import QqFilter
from note_cue.model.orm import RawMessage, RawMessageQq


@wrap_dao_errors
async def count_messages_from(session: AsyncSession, user_id: int, qq: QqFilter) -> int:
    """该用户来自所选 QQ 的消息数；几个 QQ 都收到的同一条消息只算一次。

    Args:
        qq: 已经 ``UserQqService.resolve_filter`` 确认属于该用户；不限时等于该用户的消息总数。
    """
    statement = select(func.count()).select_from(RawMessage).where(RawMessage.user_id == user_id)
    if qq.is_active:
        has_source = (
            select(RawMessageQq.raw_message_id)
            .where(RawMessageQq.raw_message_id == RawMessage.id, RawMessageQq.user_qq_id.in_(qq.user_qq_ids))
            .correlate(RawMessage)
            .exists()
        )
        statement = statement.where(has_source)
    return int(await session.scalar(statement) or 0)
