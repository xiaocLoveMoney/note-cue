"""管理端统计：跨用户的计数（群数、原始消息数、事务数、当日模型调用与费用）。

只输出数字，不取任何业务内容；这是租户隔离规则里允许的跨用户查询，只供 ``AdminStatsService`` 使用。
"""

from collections.abc import Collection
from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.dao.errors import wrap_dao_errors
from note_cue.model.orm import GroupInfo, LlmUsage, NoticeItem, RawMessage


@dataclass(frozen=True, slots=True)
class DailyUsage:
    """某用户某天的模型调用次数与费用。"""

    calls: int
    cost_micro_usd: int


async def _count_by_user(session: AsyncSession, column, user_ids: Collection[int]) -> dict[int, int]:
    if not user_ids:
        return {}
    statement = select(column, func.count()).where(column.in_(sorted(user_ids))).group_by(column)
    return {user_id: int(count) for user_id, count in await session.execute(statement)}


@wrap_dao_errors
async def count_groups_by_user(session: AsyncSession, user_ids: Collection[int]) -> dict[int, int]:
    """每个用户的群数；没有群的用户不在结果里。"""
    return await _count_by_user(session, GroupInfo.user_id, user_ids)


@wrap_dao_errors
async def count_messages_by_user(session: AsyncSession, user_ids: Collection[int]) -> dict[int, int]:
    """每个用户的原始消息数；没有消息的用户不在结果里。"""
    return await _count_by_user(session, RawMessage.user_id, user_ids)


@wrap_dao_errors
async def count_items_by_user(session: AsyncSession, user_ids: Collection[int]) -> dict[int, int]:
    """每个用户的事务数；没有事务的用户不在结果里。"""
    return await _count_by_user(session, NoticeItem.user_id, user_ids)


@wrap_dao_errors
async def usage_by_user(session: AsyncSession, user_ids: Collection[int], day: str) -> dict[int, DailyUsage]:
    """每个用户某天的模型调用次数与费用；当天没有调用的用户不在结果里。"""
    if not user_ids:
        return {}
    statement = (
        select(LlmUsage.user_id, func.count(LlmUsage.id), func.coalesce(func.sum(LlmUsage.cost_micro_usd), 0))
        .where(LlmUsage.user_id.in_(sorted(user_ids)), LlmUsage.day == day)
        .group_by(LlmUsage.user_id)
    )
    return {
        user_id: DailyUsage(calls=int(calls), cost_micro_usd=int(cost))
        for user_id, calls, cost in await session.execute(statement)
    }
