"""audit_log 表数据访问：只增不改不删。"""

from dataclasses import dataclass
from enum import StrEnum

from sqlalchemy import ColumnElement, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.dao.errors import wrap_dao_errors
from note_cue.model.account_orm import AuditLog

MAX_RECENT_LOGS_LIMIT = 100
"""``list_recent`` 一次最多取几条。"""


@dataclass(frozen=True, slots=True)
class AuditQuery:
    """审计日志查询条件（Query 对象）。分页参数由 Web 层校验上限。"""

    action: StrEnum | None
    actor_name: str
    """按操作者用户名快照精确匹配（不区分大小写）；空串表示不限。"""
    target_name: str
    """按目标用户名快照精确匹配（不区分大小写）；空串表示不限。"""
    page: int
    page_size: int


@wrap_dao_errors
async def insert_log(session: AsyncSession, log: AuditLog) -> None:
    """新增一条审计记录（调用方负责提交，通常与业务写操作在同一个事务里）。"""
    session.add(log)


def _filters(query: AuditQuery) -> list[ColumnElement[bool]]:
    conditions: list[ColumnElement[bool]] = []
    if query.action is not None:
        conditions.append(AuditLog.action == query.action.value)
    if query.actor_name:
        conditions.append(func.lower(AuditLog.actor_name) == query.actor_name.lower())
    if query.target_name:
        conditions.append(func.lower(AuditLog.target_name) == query.target_name.lower())
    return conditions


@wrap_dao_errors
async def list_page(session: AsyncSession, query: AuditQuery) -> tuple[list[AuditLog], int]:
    """分页查询审计日志，新的在前。

    Returns:
        (当前页记录, 符合条件的总数)。
    """
    conditions = _filters(query)
    total = int(await session.scalar(select(func.count()).select_from(AuditLog).where(*conditions)) or 0)
    statement = (
        select(AuditLog)
        .where(*conditions)
        .order_by(AuditLog.gmt_create.desc(), AuditLog.id.desc())
        .offset((query.page - 1) * query.page_size)
        .limit(query.page_size)
    )
    return list(await session.scalars(statement)), total


@wrap_dao_errors
async def list_recent(session: AsyncSession, limit: int) -> list[AuditLog]:
    """最近的审计记录，新的在前。不数总条数：审计表只增不减，只看最近几条时不必每次数一遍。

    Args:
        session: 数据库会话。
        limit: 最多几条，1 到 ``MAX_RECENT_LOGS_LIMIT``。

    Raises:
        ValueError: ``limit`` 超出范围。
        DAOError: 读库失败。
    """
    if not 1 <= limit <= MAX_RECENT_LOGS_LIMIT:
        raise ValueError(f"limit must be between 1 and {MAX_RECENT_LOGS_LIMIT}, got {limit}")
    statement = select(AuditLog).order_by(AuditLog.gmt_create.desc(), AuditLog.id.desc()).limit(limit)
    return list(await session.scalars(statement))


@wrap_dao_errors
async def list_for_target(session: AsyncSession, target_user_id: int, limit: int) -> list[AuditLog]:
    """针对某个账号的最近审计记录，新的在前（管理端用户详情页）。"""
    statement = (
        select(AuditLog)
        .where(AuditLog.target_user_id == target_user_id)
        .order_by(AuditLog.gmt_create.desc(), AuditLog.id.desc())
        .limit(limit)
    )
    return list(await session.scalars(statement))
