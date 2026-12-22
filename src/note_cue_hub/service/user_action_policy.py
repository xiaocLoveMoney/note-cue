"""用户详情页的显示策略：按操作者与对方的等级，决定显示哪些操作。

只影响显示。真正的校验在共享的 ``UserAdminService``：它重新读库里的角色与状态，不看这里的结果。
"""

from dataclasses import dataclass
from typing import Protocol

from note_cue.consts.auth_consts import (
    ADMIN_ASSIGNABLE_ROLES,
    Permission,
    Role,
    UserStatus,
    has_permission,
    outranks,
)


class PolicyViewer(Protocol):
    """操作者：``api.security.CurrentUser`` 满足这个协议。"""

    @property
    def id(self) -> int:
        """用户 id。"""
        ...

    @property
    def role(self) -> Role:
        """当前角色。"""
        ...


class PolicyTarget(Protocol):
    """被查看的账号：``user_admin_service.UserDetail`` 满足这个协议。"""

    @property
    def id(self) -> int:
        """用户 id。"""
        ...

    @property
    def role(self) -> Role:
        """当前角色。"""
        ...

    @property
    def status(self) -> UserStatus:
        """账号状态。"""
        ...


@dataclass(frozen=True, slots=True)
class UserActionView:
    """详情页上要显示的操作。

    Attributes:
        can_operate: 等级严格高于对方，可以显示操作区；每个按钮还要再看各自的权限点。
        can_transfer: 可以把所有者转让给对方。
        assignable_roles: 可以把对方改成的角色，不含对方现在的角色。
    """

    can_operate: bool
    can_transfer: bool
    assignable_roles: tuple[Role, ...]


def build_user_action_view(viewer: PolicyViewer, target: PolicyTarget) -> UserActionView:
    """算出操作者在对方的详情页上能看到的操作。

    Args:
        viewer: 操作者。
        target: 被查看的账号。
    """
    is_other = viewer.id != target.id
    can_operate = is_other and outranks(viewer.role, target.role)
    is_transferable = is_other and target.status == UserStatus.ACTIVE
    can_transfer = is_transferable and has_permission(viewer.role, Permission.OWNER_TRANSFER)
    roles = _assignable_roles(viewer.role, target.role) if can_operate else ()
    return UserActionView(can_operate, can_transfer, roles)


def _assignable_roles(viewer_role: Role, current_role: Role) -> tuple[Role, ...]:
    """低于操作者、且与现在不同的角色；涉及 admin 的任免需要 ``user.grant_admin``。"""
    if not has_permission(viewer_role, Permission.USER_CHANGE_ROLE):
        return ()
    allowed = frozenset(Role) if has_permission(viewer_role, Permission.USER_GRANT_ADMIN) else ADMIN_ASSIGNABLE_ROLES
    if current_role not in allowed:
        return ()
    return tuple(role for role in Role if role in allowed and role != current_role and outranks(viewer_role, role))
