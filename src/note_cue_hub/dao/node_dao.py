"""node 与 node_install_token 表数据访问。

给用户自己用的查询一律带 ``user_id``：别人的节点与不存在的节点结果相同，调用方都按 404 处理。
不带 ``user_id`` 的查询只给管理端用，调用方先校验 ``node.view_all``。
"""

from dataclasses import dataclass
from enum import StrEnum

from sqlalchemy import ColumnElement, case, delete, func, insert, literal, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.dao.errors import wrap_dao_errors
from note_cue.model.account_orm import AppUser
from note_cue_hub.consts.node_consts import NODE_STALE_MILLIS, NodeStatus, UpdatePolicy
from note_cue_hub.dao import node_token_dao
from note_cue_hub.dao.page import Page
from note_cue_hub.model.orm import Node, NodeInstallToken


class NodeSort(StrEnum):
    """管理端服务器列表的排序，取值就是查询参数 ``sort``；倒序在前面加 ``-``。"""

    NAME = "name"
    NAME_DESC = "-name"
    LAST_SEEN = "last_seen"
    LAST_SEEN_DESC = "-last_seen"
    CREATED = "created"
    CREATED_DESC = "-created"


# 末位都按 id 排，值相同时翻页才稳定。空值的位置要写明：SQLite 与 PostgreSQL 的缺省顺序不同
_ORDERINGS: dict[NodeSort, tuple[ColumnElement, ...]] = {
    NodeSort.NAME: (func.lower(Node.name).asc(), Node.id.asc()),
    NodeSort.NAME_DESC: (func.lower(Node.name).desc(), Node.id.desc()),
    NodeSort.LAST_SEEN: (Node.last_seen_at.asc().nulls_last(), Node.id.asc()),
    NodeSort.LAST_SEEN_DESC: (Node.last_seen_at.desc().nulls_last(), Node.id.desc()),
    NodeSort.CREATED: (Node.gmt_create.asc(), Node.id.asc()),
    NodeSort.CREATED_DESC: (Node.gmt_create.desc(), Node.id.desc()),
}


@dataclass(frozen=True, slots=True)
class NodeQuery:
    """管理端服务器列表的查询条件。页码、每页条数与关键词长度由 Web 层校验上限。"""

    page: int
    size: int
    status: NodeStatus | None = None
    version: str = ""
    """准确的版本号；空串表示不限。"""
    policy: UpdatePolicy | None = None
    keyword: str = ""
    """按服务器名字或主人用户名包含匹配（不区分大小写）；空串表示不限。"""
    sort: NodeSort = NodeSort.CREATED_DESC


def _status_expression(now: int) -> ColumnElement[str]:
    """``service.node_state.node_status`` 的 SQL 写法，判断的先后顺序相同；改一边要一起改另一边。"""
    return case(
        (Node.revoked_at.is_not(None), NodeStatus.REVOKED.value),
        (or_(Node.version == "", Node.last_seen_at.is_(None)), NodeStatus.NOT_READY.value),
        (Node.last_seen_at < now - NODE_STALE_MILLIS, NodeStatus.STALE.value),
        (Node.is_healthy, NodeStatus.HEALTHY.value),
        else_=NodeStatus.UNHEALTHY.value,
    )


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


def _filters(query: NodeQuery, now: int) -> list[ColumnElement[bool]]:
    conditions: list[ColumnElement[bool]] = []
    if query.status is not None:
        conditions.append(_status_expression(now) == query.status.value)
    if query.version:
        conditions.append(Node.version == query.version)
    if query.policy is not None:
        conditions.append(Node.update_policy == query.policy.value)
    if query.keyword:
        lowered = query.keyword.lower()
        owners = select(AppUser.id).where(func.lower(AppUser.username).contains(lowered, autoescape=True))
        conditions.append(
            or_(func.lower(Node.name).contains(lowered, autoescape=True), Node.user_id.in_(owners)),
        )
    return conditions


@wrap_dao_errors
async def list_page(session: AsyncSession, query: NodeQuery, now: int) -> Page[Node]:
    """分页列出全部用户的节点（管理端）。

    Args:
        session: 数据库会话。
        query: 筛选、排序与分页。
        now: 当前毫秒时间戳，按状态筛选时用。
    """
    conditions = _filters(query, now)
    total = int(await session.scalar(select(func.count()).select_from(Node).where(*conditions)) or 0)
    statement = (
        select(Node)
        .where(*conditions)
        .order_by(*_ORDERINGS[query.sort])
        .offset((query.page - 1) * query.size)
        .limit(query.size)
    )
    return Page(list(await session.scalars(statement)), total, query.page, query.size)


@wrap_dao_errors
async def list_versions(session: AsyncSession, limit: int) -> list[str]:
    """服务器上正在用的版本号，新的在前，最多 ``limit`` 个（管理端筛选用）。"""
    statement = (
        select(Node.version)
        .where(Node.version != "")
        .group_by(Node.version)
        .order_by(func.max(Node.sequence).desc(), Node.version.desc())
        .limit(limit)
    )
    return list(await session.scalars(statement))


@wrap_dao_errors
async def count_by_status(session: AsyncSession, now: int) -> dict[NodeStatus, int]:
    """各状态的服务器数量（管理端），五个状态的键都在，没有的为 0。

    Args:
        session: 数据库会话。
        now: 当前毫秒时间戳，用来判断是不是很久没有消息。
    """
    # 状态放进子查询再分组：CASE 带绑定参数，PostgreSQL 会把 SELECT 与 GROUP BY 里的两份当成不同的表达式
    statuses = select(_status_expression(now).label("status")).subquery()
    rows = await session.execute(select(statuses.c.status, func.count()).group_by(statuses.c.status))
    return {**dict.fromkeys(NodeStatus, 0), **{NodeStatus(status): count for status, count in rows}}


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


@wrap_dao_errors
async def revoke_node(session: AsyncSession, node_id: int, now: int) -> bool:
    """撤下一台服务器的令牌，并删掉没用过的安装令牌（调用方负责提交）。

    从没登记过的也记下吊销时间；已经吊销过的不改写第一次的时间。

    Returns:
        是否改到了什么；已经吊销、也没有待用的安装令牌时返回 False。
    """
    removed = await node_token_dao.delete_unused(session, node_id)
    revoked = await session.execute(
        update(Node)
        .where(Node.id == node_id, Node.revoked_at.is_(None))
        .values(token_hash=None, revoked_at=now, gmt_modified=now)
        .execution_options(synchronize_session=False)
    )
    return removed + revoked.rowcount > 0


@wrap_dao_errors
async def insert_if_below(session: AsyncSession, node: Node, limit: int) -> bool:
    """该用户的节点数小于上限时才插入（调用方负责提交）。

    数量条件写在插入语句里：SQLite 的写事务是串行的，这样并发也不会超；PostgreSQL 要由调用方先锁住用户。

    Args:
        session: 数据库会话。
        node: 要插入的节点；只取 ``public_id``、``user_id``、``name`` 与两个时间，其余用默认值。
        limit: 每人的上限。

    Returns:
        是否插入了。
    """
    owned = select(func.count()).select_from(Node).where(Node.user_id == node.user_id).scalar_subquery()
    columns = {
        "public_id": node.public_id,
        "user_id": node.user_id,
        "name": node.name,
        "gmt_create": node.gmt_create,
        "gmt_modified": node.gmt_modified,
    }
    values = [literal(value, Node.__table__.c[name].type) for name, value in columns.items()]
    statement = insert(Node).from_select(list(columns), select(*values).where(owned < limit))
    return (await session.execute(statement)).rowcount > 0


@wrap_dao_errors
async def rename_for_user(session: AsyncSession, user_id: int, public_id: str, name: str, now: int) -> bool:
    """改自己的节点的名字（调用方负责提交）；不存在或属于别人返回 False。"""
    result = await session.execute(
        update(Node)
        .where(Node.user_id == user_id, Node.public_id == public_id)
        .values(name=name, gmt_modified=now)
        .execution_options(synchronize_session=False)
    )
    return result.rowcount > 0


@wrap_dao_errors
async def delete_for_user(session: AsyncSession, user_id: int, public_id: str) -> Node | None:
    """删除自己的节点，安装令牌靠外键级联删除（调用方负责提交）。

    Returns:
        删除前的节点，已不属于会话，令牌摘要已清空；不存在或属于别人返回 None。
    """
    node = await session.scalar(
        delete(Node)
        .where(Node.user_id == user_id, Node.public_id == public_id)
        .returning(Node)
        .execution_options(synchronize_session=False, populate_existing=True)
    )
    if node is None:
        return None
    session.expunge(node)
    node.token_hash = None
    return node


@wrap_dao_errors
async def get_latest_install_token(session: AsyncSession, node_id: int) -> NodeInstallToken | None:
    """最近一次生成的安装令牌（可能已经用过或过期）；从没生成过返回 None。"""
    return await session.scalar(
        select(NodeInstallToken)
        .where(NodeInstallToken.node_id == node_id)
        .order_by(NodeInstallToken.id.desc())
        .limit(1)
    )
