"""llm_usage 表数据访问。"""

from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.dao.errors import wrap_dao_errors
from note_cue.model.orm import LlmUsage


@dataclass(frozen=True, slots=True)
class UsageSummary:
    """某一天的模型用量汇总。"""

    calls: int
    cache_hit_tokens: int
    cache_miss_tokens: int
    completion_tokens: int
    cost_micro_usd: int


@wrap_dao_errors
async def insert_usage(session: AsyncSession, usage: LlmUsage) -> None:
    """记录一次调用（调用方负责提交）。"""
    session.add(usage)


@wrap_dao_errors
async def summarize_day(session: AsyncSession, day: str) -> UsageSummary:
    """汇总某天的用量与费用。"""
    statement = select(
        func.count(LlmUsage.id),
        func.coalesce(func.sum(LlmUsage.cache_hit_tokens), 0),
        func.coalesce(func.sum(LlmUsage.cache_miss_tokens), 0),
        func.coalesce(func.sum(LlmUsage.completion_tokens), 0),
        func.coalesce(func.sum(LlmUsage.cost_micro_usd), 0),
    ).where(LlmUsage.day == day)
    row = (await session.execute(statement)).one()
    return UsageSummary(*(int(value) for value in row))
