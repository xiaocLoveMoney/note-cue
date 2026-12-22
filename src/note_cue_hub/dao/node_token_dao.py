"""安装令牌与节点令牌的数据访问。库里只有摘要，明文不进这一层。

加锁顺序固定为 ``app_user`` → ``node_install_token`` → ``node``，与禁用用户的事务一致，避免互相死锁。
"""

from typing import Any

from sqlalchemy import ColumnElement, and_, case, delete, literal, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.consts.auth_consts import UserStatus
from note_cue.dao.errors import wrap_dao_errors
from note_cue.model.account_orm import AppUser
from note_cue_hub.model.orm import Node, NodeInstallToken

_ACTIVE_USER_IDS = select(AppUser.id).where(AppUser.status == UserStatus.ACTIVE)


@wrap_dao_errors
async def lock_user(session: AsyncSession, user_id: int) -> AppUser | None:
    """锁住启用状态的账号行直到事务结束，与「禁用用户」和同一用户的其他令牌操作互斥。

    PostgreSQL 用 ``FOR NO KEY UPDATE``，不挡别的表插入指向该用户的外键。SQLite 没有行锁，会忽略它：
    写事务本来就是串行的，调用方要把状态条件写进第一条写语句里。

    Returns:
        账号行；不存在或不是启用状态时返回 None。
    """
    statement = (
        select(AppUser)
        .where(AppUser.id == user_id, AppUser.status == UserStatus.ACTIVE)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )
    return await session.scalar(statement)


@wrap_dao_errors
async def replace_install_token(session: AsyncSession, token: NodeInstallToken) -> None:
    """删掉该节点没用过的安装令牌，再写入新的（调用方先 ``lock_user``，并负责提交）。"""
    await delete_unused(session, token.node_id)
    session.add(token)
    await session.flush()


@wrap_dao_errors
async def delete_unused(session: AsyncSession, node_id: int) -> int:
    """删掉该节点没用过的安装令牌（调用方负责提交），返回删掉的条数。"""
    result = await session.execute(
        delete(NodeInstallToken)
        .where(NodeInstallToken.node_id == node_id, NodeInstallToken.used_at.is_(None))
        .execution_options(synchronize_session=False)
    )
    return result.rowcount


@wrap_dao_errors
async def find_install_node(session: AsyncSession, token_hash: str) -> Node | None:
    """安装令牌对应的节点，不看令牌还能不能用；只用来知道要锁哪个用户。"""
    return await session.scalar(
        select(Node)
        .join(NodeInstallToken, NodeInstallToken.node_id == Node.id)
        .where(NodeInstallToken.token_hash == token_hash)
    )


@wrap_dao_errors
async def consume_install_token(session: AsyncSession, token_hash: str, now: int) -> int | None:
    """用掉安装令牌：未使用、未过期且主人是启用状态时写入 ``used_at``（调用方负责提交）。

    Returns:
        节点的内部 id；令牌不能用时返回 None。
    """
    active_nodes = select(Node.id).where(Node.user_id.in_(_ACTIVE_USER_IDS))
    statement = (
        update(NodeInstallToken)
        .where(
            NodeInstallToken.token_hash == token_hash,
            NodeInstallToken.used_at.is_(None),
            NodeInstallToken.expires_at > now,
            NodeInstallToken.node_id.in_(active_nodes),
        )
        .values(used_at=now)
        .returning(NodeInstallToken.node_id)
        .execution_options(synchronize_session=False)
    )
    return (await session.execute(statement)).scalar_one_or_none()


@wrap_dao_errors
async def set_node_token(session: AsyncSession, node_id: int, *, token_hash: str, arch: str, now: int) -> None:
    """登记成功：写入新的节点令牌摘要（旧的随之失效），并清掉吊销时间（调用方负责提交）。"""
    await session.execute(
        update(Node)
        .where(Node.id == node_id)
        .values(token_hash=token_hash, arch=arch, registered_at=now, revoked_at=None, gmt_modified=now)
        .execution_options(synchronize_session=False)
    )


@wrap_dao_errors
async def has_node_token(session: AsyncSession, token_hash: str) -> bool:
    """这个摘要是不是某个节点现在的令牌，且主人是启用状态。"""
    statement = select(Node.id).where(Node.token_hash == token_hash, Node.user_id.in_(_ACTIVE_USER_IDS))
    return await session.scalar(statement) is not None


def recorded_update_time(sequence: int, result: str, finished_at: int, now: int) -> ColumnElement[int]:
    """最近一次更新的时间该写成什么；完成时间由节点自报，不可信。

    不晚于收到的时刻。同一条结果（序号与结果都没变）重复上报时保留第一次记下的，否则填在将来的时间会被一次次往后推，
    「恢复推荐」之前的失败就一直算作之后的。报来的时间比记下的晚、又不在将来，说明同一个版本真的又失败了一次，按新的记。

    Args:
        sequence: 上报的序号。
        result: 上报的结果。
        finished_at: 上报的完成时间。
        now: 收到的时刻。

    Returns:
        放进 ``update_by_token`` 的 ``values`` 里的表达式。
    """
    is_same = and_(Node.last_update_sequence == sequence, Node.last_update_result == result, Node.last_update_at <= now)
    clamped = min(finished_at, now)
    is_repeated = or_(literal(finished_at > now), Node.last_update_at >= clamped)
    return case((and_(is_same, is_repeated), Node.last_update_at), else_=clamped)


@wrap_dao_errors
async def update_by_token(session: AsyncSession, token_hash: str, values: dict[str, Any]) -> Node | None:
    """按令牌摘要写入上报内容（调用方负责提交）。条件写在语句里：同时发生的吊销或轮换不会被盖掉。

    Returns:
        写入后的节点；令牌已失效时返回 None，什么都没改。
    """
    statement = (
        update(Node)
        .where(Node.token_hash == token_hash, Node.user_id.in_(_ACTIVE_USER_IDS))
        .values(**values)
        .returning(Node)
        .execution_options(synchronize_session=False, populate_existing=True)
    )
    return await session.scalar(statement)
