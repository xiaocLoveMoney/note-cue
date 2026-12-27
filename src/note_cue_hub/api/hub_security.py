"""管理后台权限点（``HubPermission``）的两层校验：Web 层的依赖与 Service 层的重新读库。

第一期的权限点仍用 ``note_cue.api.security.require_permission`` 与 ``user_admin_service.load_actor``。
"""

from collections.abc import Awaitable, Callable

from note_cue.api.security import CurrentUser, CurrentUserDep, PermissionDeniedError
from note_cue.consts.auth_consts import Permission, Role, UserStatus
from note_cue.dao import user_dao
from note_cue.dao.database import SessionFactory
from note_cue.model.account_orm import AppUser
from note_cue.service.user_admin_service import AdminForbiddenError
from note_cue_hub.consts.auth_consts import HubPermission, has_hub_permission

CONSOLE_PERMISSION = Permission.USER_VIEW_META
"""有它的角色用管理端外壳、登录后落在概览；也是概览页的权限点。"""


def is_console_user(user: CurrentUser) -> bool:
    """是否使用管理端外壳。只决定看到哪种外壳与默认去处，不代替任何路由的权限校验。"""
    return has_hub_permission(user.role, CONSOLE_PERMISSION)


def granted_permissions(user: CurrentUser) -> frozenset[str]:
    """该用户拥有的全部权限点（两套枚举的值）。模板用它决定显示哪些区块，不代替路由的权限校验。"""
    return frozenset(
        permission.value for permission in (*Permission, *HubPermission) if has_hub_permission(user.role, permission)
    )


def require_hub_permission(permission: HubPermission) -> Callable[[CurrentUser], Awaitable[CurrentUser]]:
    """生成「登录且拥有某个管理后台权限」的依赖，用法同 ``require_permission``。

    Args:
        permission: 所需权限点。

    Raises:
        PermissionDeniedError: 由返回的依赖在没有权限时抛出，页面为 403。
    """

    async def dependency(user: CurrentUserDep) -> CurrentUser:
        if not has_hub_permission(user.role, permission):
            raise PermissionDeniedError(permission.value)
        return user

    return dependency


async def load_hub_actor(session_factory: SessionFactory, actor_id: int, permission: HubPermission) -> AppUser:
    """Service 层的权限校验：在独立的短会话里重新读出操作者，必须是 active 且现在的角色拥有该权限点。

    用独立会话的理由与 ``user_admin_service.load_actor`` 相同：二次验证会在别的连接里写库。

    Args:
        session_factory: 数据库会话工厂。
        actor_id: 操作者的用户 id。
        permission: 所需权限点。

    Returns:
        操作者的账号行。

    Raises:
        AdminForbiddenError: 操作者不存在、不是 active 或没有该权限点。
        DAOError: 读库失败。
    """
    async with session_factory() as session:
        actor = await user_dao.get_user(session, actor_id)
    if actor is None or actor.status != UserStatus.ACTIVE or not has_hub_permission(Role(actor.role), permission):
        raise AdminForbiddenError(permission.value)
    return actor
