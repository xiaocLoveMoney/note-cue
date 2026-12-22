"""audit_log 表数据访问：只增不改不删。"""

from dataclasses import dataclass

from sqlalchemy import ColumnElement, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.consts.auth_consts import AuditAction
from note_cue.dao.errors import wrap_dao_errors
from note_cue.model.orm import AuditLog


@dataclass(frozen=True, slots=True)
class AuditQuery:
    """审计日志查询条件（Query 对象）。分页参数由 Web 层校验上限。"""

    action: AuditAction | None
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
        conditions.append(AuditLog.action == query.action)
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
async def list_for_target(session: AsyncSession, target_user_id: int, limit: int) -> list[AuditLog]:
    """针对某个账号的最近审计记录，新的在前（管理端用户详情页）。"""
    statement = (
        select(AuditLog)
        .where(AuditLog.target_user_id == target_user_id)
        .order_by(AuditLog.gmt_create.desc(), AuditLog.id.desc())
        .limit(limit)
    )
    return list(await session.scalars(statement))
