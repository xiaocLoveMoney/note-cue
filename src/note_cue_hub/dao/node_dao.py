"""node 与 node_install_token 表数据访问。

给用户自己用的查询一律带 ``user_id``：别人的节点与不存在的节点结果相同，调用方都按 404 处理。
不带 ``user_id`` 的查询只给管理端用，调用方先校验 ``node.view_all``。
"""

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.dao.errors import wrap_dao_errors
from note_cue_hub.dao.page import Page
from note_cue_hub.model.orm import Node, NodeInstallToken


@wrap_dao_errors
async def get_for_user(session: AsyncSession, user_id: int, public_id: str) -> Node | None:
    """该用户名下的某个节点；不存在或属于别人都返回 None。"""
    return await session.scalar(select(Node).where(Node.user_id == user_id, Node.public_id == public_id))


@wrap_dao_errors
async def get_by_public_id(session: AsyncSession, public_id: str) -> Node | None:
    """按公开标识取任何人的节点；不存在返回 None。

    只供已通过 ``node.view_all`` 校验的管理端调用；用户端一律用带 ``user_id`` 的 ``get_for_user``。
    """
    return await session.scalar(select(Node).where(Node.public_id == public_id))


@wrap_dao_errors
async def list_for_user(session: AsyncSession, user_id: int) -> list[Node]:
    """该用户的全部节点，先建的在前。数量由 ``MAX_NODES_PER_USER`` 限制，不分页。"""
    return list(await session.scalars(select(Node).where(Node.user_id == user_id).order_by(Node.id)))


@wrap_dao_errors
async def list_page(session: AsyncSession, *, page: int, size: int) -> Page[Node]:
    """分页列出全部用户的节点（管理端），新建的在前。

    Args:
        session: 数据库会话。
        page: 页码，从 1 开始。
        size: 每页条数；上限由 Web 层校验。
    """
    total = await count_all(session)
    statement = select(Node).order_by(Node.id.desc()).offset((page - 1) * size).limit(size)
    return Page(list(await session.scalars(statement)), total, page, size)


@wrap_dao_errors
async def count_all(session: AsyncSession) -> int:
    """节点总数。"""
    return int(await session.scalar(select(func.count()).select_from(Node)) or 0)


@wrap_dao_errors
async def revoke_for_user(session: AsyncSession, user_id: int, now: int) -> int:
    """撤下该用户全部节点的令牌，并删掉没用过的安装令牌（调用方负责提交）。

    只改还有令牌的节点，重复调用不会改写第一次的吊销时间。

    Args:
        session: 调用方的会话。
        user_id: 节点主人。
        now: 当前毫秒时间戳。

    Returns:
        撤下令牌的节点数。
    """
    pending = select(Node.id).where(Node.user_id == user_id)
    await session.execute(
        delete(NodeInstallToken)
        .where(NodeInstallToken.used_at.is_(None), NodeInstallToken.node_id.in_(pending))
        .execution_options(synchronize_session=False)
    )
    result = await session.execute(
        update(Node)
        .where(Node.user_id == user_id, Node.token_hash.is_not(None))
        .values(token_hash=None, revoked_at=now, gmt_modified=now)
        .execution_options(synchronize_session=False)
    )
    return result.rowcount
