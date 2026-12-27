"""auth_token 表数据访问：邮箱验证、找回口令、管理员重置令牌。只存摘要；用掉是条件 UPDATE，一个令牌只能用一次。"""

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.consts.auth_consts import AuthTokenPurpose
from note_cue.dao.errors import wrap_dao_errors
from note_cue.model.account_orm import AuthToken


@wrap_dao_errors
async def insert_token(session: AsyncSession, token: AuthToken) -> None:
    """新增令牌（调用方负责提交）。调用方构造对象时必须填 ``user_id``。"""
    session.add(token)


@wrap_dao_errors
async def get_valid(session: AsyncSession, token_hash: str, purpose: AuthTokenPurpose, now: int) -> AuthToken | None:
    """按摘要取未使用、未过期、用途匹配的令牌（只读，用于先显示表单）；不可用时返回 None。"""
    statement = select(AuthToken).where(
        AuthToken.token_hash == token_hash,
        AuthToken.purpose == purpose,
        AuthToken.used_at.is_(None),
        AuthToken.expires_at > now,
    )
    return await session.scalar(statement)


@wrap_dao_errors
async def consume(session: AsyncSession, token_hash: str, purpose: AuthTokenPurpose, now: int) -> int | None:
    """用掉令牌：未使用、未过期、用途匹配时写入 ``used_at``（调用方负责提交）。

    Returns:
        令牌所属的用户 id；不可用（不存在 / 已用 / 过期 / 用途不符）时返回 None。
    """
    statement = (
        update(AuthToken)
        .where(
            AuthToken.token_hash == token_hash,
            AuthToken.purpose == purpose,
            AuthToken.used_at.is_(None),
            AuthToken.expires_at > now,
        )
        .values(used_at=now)
        .returning(AuthToken.user_id)
        .execution_options(synchronize_session=False)
    )
    return (await session.execute(statement)).scalar_one_or_none()


@wrap_dao_errors
async def invalidate_for_user(session: AsyncSession, user_id: int, purpose: AuthTokenPurpose, now: int) -> int:
    """作废该用户某用途的全部未使用令牌（重新发放前调用，调用方负责提交）。

    Returns:
        作废的条数。
    """
    statement = (
        update(AuthToken)
        .where(AuthToken.user_id == user_id, AuthToken.purpose == purpose, AuthToken.used_at.is_(None))
        .values(used_at=now)
        .execution_options(synchronize_session=False)
    )
    return (await session.execute(statement)).rowcount


@wrap_dao_errors
async def delete_expired(session: AsyncSession, before: int) -> int:
    """删除过期时间早于 ``before`` 的令牌（跨用户的清理任务，调用方负责提交）。

    Returns:
        删除的条数。
    """
    return (await session.execute(delete(AuthToken).where(AuthToken.expires_at < before))).rowcount
