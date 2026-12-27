"""管理后台自己的权限点与审计动作。用户管理、邀请码、审计、系统设置沿用 ``note_cue.consts.auth_consts`` 里的。

不写进第一期的枚举：事务前台因此看不到它们，也不会误用。
"""

from enum import StrEnum

from note_cue.consts.auth_consts import Permission, Role, has_permission


class HubPermission(StrEnum):
    """管理后台的权限点。普通用户管理自己的服务器不设权限点，靠 ``user_id`` 条件保护。"""

    NODE_VIEW_ALL = "node.view_all"
    NODE_REVOKE = "node.revoke"
    """吊销别人的服务器；还要求操作者等级严格高于服务器主人。"""
    RELEASE_VIEW = "release.view"
    RELEASE_PAUSE = "release.pause"
    """暂停推荐：只会让更新停下，出事时要有更多人能按。"""
    RELEASE_MANAGE = "release.manage"
    """放行、恢复、撤回、灰度参数与发布地址（只有 owner）：决定所有自动更新的服务器跑哪个版本。"""


_ADMIN_PERMISSIONS = frozenset(
    {
        HubPermission.NODE_VIEW_ALL,
        HubPermission.NODE_REVOKE,
        HubPermission.RELEASE_VIEW,
        HubPermission.RELEASE_PAUSE,
    }
)

HUB_ROLE_PERMISSIONS: dict[Role, frozenset[HubPermission]] = {
    Role.USER: frozenset(),
    Role.STAFF: frozenset(),
    Role.ADMIN: _ADMIN_PERMISSIONS,
    Role.OWNER: _ADMIN_PERMISSIONS | {HubPermission.RELEASE_MANAGE},
}
"""每个角色拥有的管理后台权限点；staff 只管用户，一个都没有。"""


def has_hub_permission(role: Role, permission: HubPermission | Permission) -> bool:
    """角色是否拥有某个权限点，管理后台的与第一期的都可以问。

    Args:
        role: 角色。
        permission: 权限点。
    """
    if isinstance(permission, HubPermission):
        return permission in HUB_ROLE_PERMISSIONS[role]
    return has_permission(role, permission)


class HubAuditAction(StrEnum):
    """管理后台的审计动作。节点自己发起的（``node.register``）写审计时不传 ``request``，不记来源地址。"""

    NODE_CREATE = "node.create"
    NODE_DELETE = "node.delete"
    NODE_RENAME = "node.rename"
    NODE_COMMAND_ISSUE = "node.command_issue"
    NODE_REGISTER = "node.register"
    NODE_REVOKE = "node.revoke"
    RELEASE_DISCOVER = "release.discover"
    RELEASE_REJECT = "release.reject"
    RELEASE_CANARY = "release.canary"
    RELEASE_ROLLOUT = "release.rollout"
    RELEASE_PAUSE = "release.pause"
    RELEASE_RESUME = "release.resume"
    RELEASE_APPROVE = "release.approve"
    RELEASE_WITHDRAW = "release.withdraw"
    ROLLOUT_POLICY_CHANGE = "rollout.policy_change"
    RELEASE_ADDRESS_CHANGE = "release.address_change"
