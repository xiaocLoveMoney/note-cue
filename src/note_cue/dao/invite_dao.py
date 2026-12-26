"""invite_code 表数据访问。邀请码只存 SHA-256 摘要；消耗用带条件的 UPDATE，并发下不会超发。"""

from dataclasses import dataclass

from sqlalchemy import ColumnElement, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.dao.errors import wrap_dao_errors
from note_cue.model.account_orm import InviteCode


@dataclass(frozen=True, slots=True)
class UsableInvites:
    """现在仍可用的邀请码的汇总。"""

    count: int
    nearest_expiry: int | None
    """其中最早到期的时间，毫秒时间戳；都不过期或一个都没有时为 None。"""


@wrap_dao_errors
async def insert_invite(session: AsyncSession, invite: InviteCode) -> InviteCode:
    """新增邀请码并刷新出 id（调用方负责提交）。"""
    session.add(invite)
    await session.flush()
    return invite


@wrap_dao_errors
async def get_invite(session: AsyncSession, invite_id: int) -> InviteCode | None:
    """按 id 查询。"""
    return await session.scalar(select(InviteCode).where(InviteCode.id == invite_id))


@wrap_dao_errors
async def get_by_hash(session: AsyncSession, code_hash: str) -> InviteCode | None:
    """按邀请码摘要查询。"""
    return await session.scalar(select(InviteCode).where(InviteCode.code_hash == code_hash))


@wrap_dao_errors
async def consume(session: AsyncSession, code_hash: str, now: int) -> InviteCode | None:
    """消耗一次邀请码：未吊销、未过期、还有次数时 ``used_count`` 加一（调用方负责提交）。

    判断与写入在同一条 UPDATE 里，并发注册不会超发。

    Returns:
        消耗成功的邀请码（已是加一后的值）；不可用时返回 None。
    """
    statement = (
        update(InviteCode)
        .where(
            InviteCode.code_hash == code_hash,
            InviteCode.used_count < InviteCode.max_uses,
            InviteCode.is_revoked.is_(False),
            or_(InviteCode.expires_at.is_(None), InviteCode.expires_at > now),
        )
        .values(used_count=InviteCode.used_count + 1, gmt_modified=now)
        .returning(InviteCode.id)
        .execution_options(synchronize_session=False)
    )
    invite_id = (await session.execute(statement)).scalar_one_or_none()
    if invite_id is None:
        return None
    return await session.scalar(
        select(InviteCode).where(InviteCode.id == invite_id).execution_options(populate_existing=True)
    )


def _usable_conditions(now: int) -> tuple[ColumnElement[bool], ...]:
    """现在仍可用：未吊销、未过期、还有次数。"""
    return (
        InviteCode.used_count < InviteCode.max_uses,
        InviteCode.is_revoked.is_(False),
        or_(InviteCode.expires_at.is_(None), InviteCode.expires_at > now),
    )


@wrap_dao_errors
async def count_usable_by_creator(session: AsyncSession, created_by: int, now: int) -> int:
    """某个操作者建的、现在仍可用（未吊销、未过期、还有次数）的邀请码条数。"""
    statement = select(func.count()).where(InviteCode.created_by == created_by, *_usable_conditions(now))
    return int(await session.scalar(statement) or 0)


@wrap_dao_errors
async def summarize_usable(session: AsyncSession, now: int, *, created_by: int | None = None) -> UsableInvites:
    """现在仍可用的邀请码有几个、最早的什么时候到期。

    Args:
        session: 数据库会话。
        now: 当前时间，毫秒时间戳。
        created_by: 非空时只数这个人建的（staff 只看到自己建的）。
    """
    statement = select(func.count(), func.min(InviteCode.expires_at)).where(*_usable_conditions(now))
    if created_by is not None:
        statement = statement.where(InviteCode.created_by == created_by)
    count, nearest_expiry = (await session.execute(statement)).one()
    return UsableInvites(int(count), nearest_expiry)


@wrap_dao_errors
async def revoke(session: AsyncSession, invite_id: int, now: int, *, created_by: int | None = None) -> bool:
    """吊销邀请码（调用方负责提交）。

    Args:
        created_by: 非空时只能吊销这个人建的（staff 只能管自己建的邀请码）。

    Returns:
        是否吊销了；False 表示不存在、已吊销，或不是 ``created_by`` 建的。
    """
    conditions = [InviteCode.id == invite_id, InviteCode.is_revoked.is_(False)]
    if created_by is not None:
        conditions.append(InviteCode.created_by == created_by)
    statement = (
        update(InviteCode)
        .where(*conditions)
        .values(is_revoked=True, gmt_modified=now)
        .execution_options(synchronize_session=False)
    )
    return (await session.execute(statement)).rowcount > 0


@wrap_dao_errors
async def list_page(
    session: AsyncSession, page: int, page_size: int, *, created_by: int | None = None
) -> tuple[list[InviteCode], int]:
    """分页列出邀请码，新的在前。

    Args:
        created_by: 非空时只列这个人建的（staff 只看到自己建的）。

    Returns:
        (当前页邀请码, 符合条件的总数)。
    """
    conditions = [] if created_by is None else [InviteCode.created_by == created_by]
    total = int(await session.scalar(select(func.count()).select_from(InviteCode).where(*conditions)) or 0)
    statement = (
        select(InviteCode)
        .where(*conditions)
        .order_by(InviteCode.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    return list(await session.scalars(statement)), total
