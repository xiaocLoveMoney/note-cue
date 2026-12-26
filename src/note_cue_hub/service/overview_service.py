"""概览页的数据：数字、待处理、版本推荐、系统状态、最近操作。只读。

每个区块按自己的权限点取数，角色以库里现在的为准；没有权限的区块不查询，值为 None。
"""

from dataclasses import dataclass
from enum import StrEnum

from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.clock import now_millis
from note_cue.consts.auth_consts import Permission, Role, UserStatus, outranks
from note_cue.dao import audit_dao, invite_dao, user_dao
from note_cue.dao.database import SessionFactory
from note_cue.dao.invite_dao import UsableInvites
from note_cue.dao.user_dao import UserQuery
from note_cue.model.account_orm import AppUser, AuditLog
from note_cue.service.user_admin_service import AdminActor, UserAdminService, UserListRow, load_actor
from note_cue_hub.consts.auth_consts import HubPermission, has_hub_permission
from note_cue_hub.consts.node_consts import NodeStatus
from note_cue_hub.consts.release_consts import ReleaseState, SyncOutcome
from note_cue_hub.dao import node_dao, release_dao
from note_cue_hub.model.orm import Release
from note_cue_hub.service.release_service import (
    ACTIVE_STATES,
    UNFINISHED_STATES,
    ReleaseDetail,
    ReleaseService,
    SyncStatus,
)

MAX_RECENT_LOGS = 8
MAX_PENDING_ACCOUNTS = 5
FIRST_PAGE = 1


class TodoKind(StrEnum):
    """一条待处理的事；文案、图标与链接在 ``admin/overview.html``。"""

    USERS_PENDING = "users_pending"
    SERVERS_UNHEALTHY = "servers_unhealthy"
    SERVERS_STALE = "servers_stale"
    RELEASES_WAITING = "releases_waiting"
    RELEASES_PAUSED = "releases_paused"
    RELEASE_PAGE_UNREACHABLE = "release_page_unreachable"
    RELEASE_PAGE_REJECTED = "release_page_rejected"
    MAIL_NOT_CONFIGURED = "mail_not_configured"


SYNC_TODOS = {
    SyncOutcome.UNREACHABLE: TodoKind.RELEASE_PAGE_UNREACHABLE,
    SyncOutcome.REJECTED: TodoKind.RELEASE_PAGE_REJECTED,
}
"""要人去看的同步结果；其余的只在系统状态里显示。"""


@dataclass(frozen=True, slots=True)
class Todo:
    """待处理的一条。

    Attributes:
        kind: 是什么事。
        count: 涉及几个；不按个数说的为 1。
        release: 涉及的版本，有几个时是最新的；与版本无关时为 None。
        can_handle: 操作者自己能不能处理；不能时页面写明等谁。
    """

    kind: TodoKind
    count: int = 1
    release: Release | None = None
    can_handle: bool = True


@dataclass(frozen=True, slots=True)
class UserCounts:
    """账号数。"""

    total: int
    pending: int


@dataclass(frozen=True, slots=True)
class ServerCounts:
    """服务器数，``total`` 含没装好的与已断开的，与服务器列表的「全部」一致。"""

    total: int
    healthy: int
    unhealthy: int
    stale: int


@dataclass(frozen=True, slots=True)
class ReleaseOverview:
    """版本推荐的情况。

    Attributes:
        current: 正在推荐给所有人的版本：分批推荐中的，没有时是最近推荐完成的；都没有时为 None。
        shown: 「版本推荐」里显示的版本：灰度或分批推荐中的，没有时同 ``current``。
        last_sync: 最近一次检查发布页的结果；启动后还没有检查过时为 None。
    """

    current: ReleaseDetail | None
    shown: ReleaseDetail | None
    last_sync: SyncStatus | None


@dataclass(frozen=True, slots=True)
class SystemStatus:
    """系统状态。``is_smtp_ready`` 只给有 ``system.smtp`` 的人，其余为 None。"""

    is_registration_open: bool
    is_smtp_ready: bool | None


@dataclass(frozen=True, slots=True)
class Overview:
    """概览的全部数据；没有权限的区块为 None。

    ``pending_accounts`` 只给看不到服务器的角色：他们的概览只有账号的事，直接列出最近注册的几个。
    """

    users: UserCounts
    todos: list[Todo]
    invites: UsableInvites | None
    servers: ServerCounts | None
    releases: ReleaseOverview | None
    system: SystemStatus | None
    recent: list[AuditLog] | None
    pending_accounts: list[UserListRow] | None


class OverviewService:
    """概览服务，没有自己的状态。"""

    def __init__(self, session_factory: SessionFactory, user_admin: UserAdminService, releases: ReleaseService) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            user_admin: 用户管理服务（待审核账号、系统设置）。
            releases: 版本服务（进度与最近一次同步的结果）。
        """
        self._session_factory = session_factory
        self._user_admin = user_admin
        self._releases = releases

    async def load(self, actor: AdminActor) -> Overview:
        """取操作者能看到的全部区块。

        Raises:
            AdminForbiddenError: 没有 ``user.view_meta``。
            DAOError: 读库失败。
        """
        actor_row = await load_actor(self._session_factory, actor.id, Permission.USER_VIEW_META)
        role = Role(actor_row.role)
        can_view_servers = has_hub_permission(role, HubPermission.NODE_VIEW_ALL)
        now = now_millis()
        async with self._session_factory() as session:
            users = await _count_users(session)
            invites = await _summarize_invites(session, actor_row, role, now)
            servers = await _count_servers(session, now) if can_view_servers else None
            can_view_audit = has_hub_permission(role, Permission.AUDIT_VIEW)
            recent = await audit_dao.list_recent(session, MAX_RECENT_LOGS) if can_view_audit else None
        todos = _account_todos(users, role) + _server_todos(servers)
        releases = None
        if has_hub_permission(role, HubPermission.RELEASE_VIEW):
            releases, release_todos = await self._load_releases(actor, role)
            todos += release_todos
        system = await self._load_system(actor, role)
        if system is not None and system.is_smtp_ready is False:
            todos.append(Todo(TodoKind.MAIL_NOT_CONFIGURED))
        return Overview(
            users=users,
            todos=todos,
            invites=invites,
            servers=servers,
            releases=releases,
            system=system,
            recent=recent,
            pending_accounts=None if can_view_servers else await self._list_pending(actor),
        )

    async def _list_pending(self, actor: AdminActor) -> list[UserListRow]:
        query = UserQuery(
            status=UserStatus.PENDING, role=None, keyword="", page=FIRST_PAGE, page_size=MAX_PENDING_ACCOUNTS
        )
        return (await self._user_admin.list_users(actor, query)).listing.rows

    async def _load_system(self, actor: AdminActor, role: Role) -> SystemStatus | None:
        if not has_hub_permission(role, Permission.SYSTEM_SETTINGS):
            return None
        settings = await self._user_admin.system_overview(actor)
        can_view_smtp = has_hub_permission(role, Permission.SYSTEM_SMTP)
        return SystemStatus(settings.is_registration_open, settings.is_smtp_ready if can_view_smtp else None)

    async def _load_releases(self, actor: AdminActor, role: Role) -> tuple[ReleaseOverview, list[Todo]]:
        async with self._session_factory() as session:
            unfinished = await release_dao.list_by_states(session, UNFINISHED_STATES)
            completed = await release_dao.get_newest(session, ReleaseState.COMPLETED)
        rolling = next((item for item in unfinished if item.state == ReleaseState.ROLLING), None)
        active = next((item for item in unfinished if item.state in ACTIVE_STATES), None)
        current = await self._get_detail(actor, rolling or completed)
        is_same = active is None or (current is not None and current.release.sequence == active.sequence)
        shown = current if is_same else await self._get_detail(actor, active)
        # 只要最近一次同步的结果，它随版本列表一起给出
        last_sync = (await self._releases.list_releases(actor, page=FIRST_PAGE, size=1)).last_sync
        can_manage = has_hub_permission(role, HubPermission.RELEASE_MANAGE)
        todos = _release_todos(unfinished, can_manage=can_manage)
        if last_sync is not None and last_sync.outcome in SYNC_TODOS:
            todos.append(Todo(SYNC_TODOS[last_sync.outcome]))
        return ReleaseOverview(current, shown, last_sync), todos

    async def _get_detail(self, actor: AdminActor, release: Release | None) -> ReleaseDetail | None:
        return await self._releases.get_detail(actor, release.sequence) if release is not None else None


async def _count_users(session: AsyncSession) -> UserCounts:
    counts = await user_dao.count_by_status(session)
    return UserCounts(sum(counts.values()), counts.get(UserStatus.PENDING, 0))


async def _summarize_invites(session: AsyncSession, actor: AppUser, role: Role, now: int) -> UsableInvites | None:
    """可用邀请码的汇总；协管只数自己生成的，与邀请码页的范围一致。"""
    if not has_hub_permission(role, Permission.INVITE_MANAGE):
        return None
    created_by = None if outranks(role, Role.STAFF) else actor.id
    return await invite_dao.summarize_usable(session, now, created_by=created_by)


async def _count_servers(session: AsyncSession, now: int) -> ServerCounts:
    counts = await node_dao.count_by_status(session, now)
    return ServerCounts(
        total=sum(counts.values()),
        healthy=counts[NodeStatus.HEALTHY],
        unhealthy=counts[NodeStatus.UNHEALTHY],
        stale=counts[NodeStatus.STALE],
    )


def _account_todos(users: UserCounts, role: Role) -> list[Todo]:
    if not users.pending or not has_hub_permission(role, Permission.USER_APPROVE):
        return []
    return [Todo(TodoKind.USERS_PENDING, users.pending)]


def _server_todos(servers: ServerCounts | None) -> list[Todo]:
    if servers is None:
        return []
    counts = ((TodoKind.SERVERS_UNHEALTHY, servers.unhealthy), (TodoKind.SERVERS_STALE, servers.stale))
    return [Todo(kind, count) for kind, count in counts if count]


def _release_todos(unfinished: list[Release], *, can_manage: bool) -> list[Todo]:
    """待放行、已暂停的版本，各合成一条。``unfinished`` 新的在前。"""
    kinds = ((TodoKind.RELEASES_WAITING, ReleaseState.AVAILABLE), (TodoKind.RELEASES_PAUSED, ReleaseState.PAUSED))
    todos = []
    for kind, state in kinds:
        matched = [item for item in unfinished if item.state == state]
        if matched:
            todos.append(Todo(kind, len(matched), matched[0], can_handle=can_manage))
    return todos
