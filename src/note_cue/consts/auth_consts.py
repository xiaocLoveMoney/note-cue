"""账号、角色与权限、登录态、审计相关常量（多用户化第一期）。

角色是层级的（RBAC1）：``owner > admin > staff > user``，上级包含下级的全部权限点；普通用户没有任何权限点，
自己的数据靠 ``user_id`` 条件保护，不走权限点。
"""

import re
from enum import StrEnum

from note_cue import PRODUCT_NAME
from note_cue.consts.time_consts import MILLIS_PER_SECOND

SECONDS_PER_HOUR = 3600
MILLIS_PER_HOUR = SECONDS_PER_HOUR * MILLIS_PER_SECOND


class Role(StrEnum):
    """账号角色，固定在代码里，不支持动态建角色。"""

    USER = "user"
    STAFF = "staff"
    ADMIN = "admin"
    OWNER = "owner"


ROLE_RANK: dict[Role, int] = {Role.USER: 0, Role.STAFF: 1, Role.ADMIN: 2, Role.OWNER: 3}
"""角色等级，数字越大权限越高。"""


class UserStatus(StrEnum):
    """账号状态。流转：pending → active / rejected，active ↔ disabled；rejected 是终态。"""

    PENDING = "pending"
    ACTIVE = "active"
    DISABLED = "disabled"
    REJECTED = "rejected"


class Permission(StrEnum):
    """权限点。"""

    USER_VIEW_META = "user.view_meta"
    USER_APPROVE = "user.approve"
    USER_DISABLE = "user.disable"
    USER_RESET_PASSWORD_LINK = "user.reset_password"
    """发起口令重置：配了系统发信时链接只发到目标的注册邮箱，操作者看不到。"""
    USER_RESET_LINK_VIEW = "user.reset_link_view"
    """没配系统发信时，生成并亲眼看到重置链接（只有 owner）。"""
    USER_FORCE_LOGOUT = "user.force_logout"
    INVITE_MANAGE = "invite.manage"
    USER_CHANGE_ROLE = "user.change_role"
    USER_DELETE = "user.delete"
    AUDIT_VIEW = "audit.view"
    SYSTEM_SETTINGS = "system.settings"
    """系统设置页里 SMTP 以外的部分（注册开关等）。"""
    SYSTEM_SMTP = "system.smtp"
    """系统 SMTP 的查看、修改与发信测试（只有 owner）：掌握系统发件服务器就能截获所有人的找回口令邮件。"""
    ANNOUNCEMENT_MANAGE = "announcement.manage"
    SLOT_MANAGE = "slot.manage"
    """QQ 槽位的分配、回收、停用与查看实例日志。"""
    SYSTEM_UPDATE = "system.update"
    """「系统更新」页（只有 owner，且只在节点模式）：节点上的 owner 就是服务器的主人。"""
    USER_GRANT_ADMIN = "user.grant_admin"
    OWNER_TRANSFER = "owner.transfer"


_STAFF_PERMISSIONS = frozenset(
    {
        Permission.USER_VIEW_META,
        Permission.USER_APPROVE,
        Permission.USER_DISABLE,
        Permission.USER_RESET_PASSWORD_LINK,
        Permission.USER_FORCE_LOGOUT,
        Permission.INVITE_MANAGE,
    }
)
_ADMIN_PERMISSIONS = _STAFF_PERMISSIONS | {
    Permission.USER_CHANGE_ROLE,
    Permission.USER_DELETE,
    Permission.AUDIT_VIEW,
    Permission.SYSTEM_SETTINGS,
    Permission.ANNOUNCEMENT_MANAGE,
    Permission.SLOT_MANAGE,
}
_OWNER_PERMISSIONS = _ADMIN_PERMISSIONS | {
    Permission.USER_GRANT_ADMIN,
    Permission.OWNER_TRANSFER,
    Permission.SYSTEM_SMTP,
    Permission.USER_RESET_LINK_VIEW,
    Permission.SYSTEM_UPDATE,
}

ROLE_PERMISSIONS: dict[Role, frozenset[Permission]] = {
    Role.USER: frozenset(),
    Role.STAFF: _STAFF_PERMISSIONS,
    Role.ADMIN: frozenset(_ADMIN_PERMISSIONS),
    Role.OWNER: frozenset(_OWNER_PERMISSIONS),
}
"""每个角色拥有的权限点；上级包含下级的全部权限。"""

ADMIN_ASSIGNABLE_ROLES: frozenset[Role] = frozenset({Role.USER, Role.STAFF})
"""``user.change_role`` 只能在这几个角色之间改；任免 admin 需要 ``user.grant_admin``。"""
MANAGEMENT_ROLES: frozenset[Role] = frozenset({Role.STAFF, Role.ADMIN, Role.OWNER})
"""staff 及以上：必须开启 TOTP 才能使用看板。"""


def has_permission(role: Role, permission: Permission) -> bool:
    """角色是否拥有某个权限点。

    Args:
        role: 角色。
        permission: 权限点。

    Returns:
        拥有返回 True。
    """
    return permission in ROLE_PERMISSIONS[role]


def outranks(actor: Role, target: Role) -> bool:
    """``actor`` 的等级是否严格高于 ``target``（只能操作等级严格低于自己的账号）。"""
    return ROLE_RANK[actor] > ROLE_RANK[target]


class AuthTokenPurpose(StrEnum):
    """``auth_token`` 表里令牌的用途。"""

    EMAIL_VERIFY = "email_verify"
    PASSWORD_RESET = "password_reset"
    ADMIN_RESET = "admin_reset"


class AccountReleaseReason(StrEnum):
    """账号名下的资源（前台是 QQ 槽位）被释放的原因（进审计）。"""

    ACCOUNT_DELETED = "account_deleted"
    USER_DELETED = "user_deleted"
    ADMIN = "admin"
    INACTIVE = "inactive"
    USER_REQUEST = "user_request"
    """用户主动释放。"""


class AuditAction(StrEnum):
    """审计动作。"""

    LOGIN_SUCCESS = "login.success"
    LOGIN_FAILURE = "login.failure"
    LOGIN_TOTP_FAILURE = "login.totp_failure"
    LOGOUT = "logout"
    REGISTER = "register"
    EMAIL_VERIFY = "email.verify"
    PASSWORD_CHANGE = "password.change"
    PASSWORD_RESET_REQUEST = "password.reset_request"
    PASSWORD_RESET = "password.reset"
    TOTP_ENABLE = "totp.enable"
    TOTP_DISABLE = "totp.disable"
    ACCOUNT_EXPORT = "account.export"
    ACCOUNT_DELETE = "account.delete"
    USER_APPROVE = "user.approve"
    USER_REJECT = "user.reject"
    USER_DISABLE = "user.disable"
    USER_ENABLE = "user.enable"
    USER_RESET_LINK = "user.reset_link"
    USER_FORCE_LOGOUT = "user.force_logout"
    USER_ROLE_CHANGE = "user.role_change"
    USER_DELETE = "user.delete"
    USER_QUOTA_UPDATE = "user.quota_update"
    OWNER_TRANSFER = "owner.transfer"
    INVITE_CREATE = "invite.create"
    INVITE_REVOKE = "invite.revoke"
    SYSTEM_SETTINGS_UPDATE = "system.settings_update"
    ANNOUNCEMENT_CREATE = "announcement.create"
    ANNOUNCEMENT_UPDATE = "announcement.update"
    ANNOUNCEMENT_DELETE = "announcement.delete"
    SLOT_ASSIGN = "slot.assign"
    SLOT_RECLAIM = "slot.reclaim"
    SLOT_SUSPEND = "slot.suspend"
    SLOT_RESUME = "slot.resume"
    SLOT_DISABLE = "slot.disable"
    SLOT_ENABLE = "slot.enable"
    SLOT_FAULT = "slot.fault"
    SLOT_FAULT_CLEAR = "slot.fault_clear"
    SLOT_LOGS_VIEW = "slot.logs_view"
    OWNER_SETUP = "owner.setup"
    """节点首次建管理员。"""
    SYSTEM_UPDATE_APPROVE = "system.update_approve"
    SYSTEM_UPDATE_POLICY = "system.update_policy"


class AccountTab(StrEnum):
    """``/account`` 页的标签。"""

    PROFILE = "profile"
    PASSWORD_TAB = "password"
    TOTP = "totp"
    DATA = "data"


# ---------- 账号字段 ----------
MIN_USERNAME_LENGTH = 3
MAX_USERNAME_LENGTH = 32
USERNAME_PATTERN = re.compile(r"[a-z0-9_]{3,32}")
"""用户名（小写后）必须整串匹配，用 ``fullmatch``；没有嵌套量词。"""
MAX_EMAIL_LENGTH = 254
"""RFC 5321 规定的邮箱地址长度上限。"""
EMAIL_PATTERN = re.compile(r"[a-z0-9._%+-]{1,64}@[a-z0-9-]{1,63}(?:\.[a-z0-9-]{1,63}){1,8}")
"""邮箱（小写后）必须整串匹配，用 ``fullmatch``：字符类互不重叠、重复次数有上限，不会回溯爆炸，也不含换行。"""
MAX_NICKNAME_LENGTH = 64
PASSWORD_HASH_LENGTH = 255
MIN_PASSWORD_LENGTH = 10
MAX_PASSWORD_LENGTH = 256
IDENTIFIER_EMAIL_MARKER = "@"
"""登录标识含这个字符时按邮箱查，否则按用户名查。"""
MAX_IDENTIFIER_LENGTH = MAX_EMAIL_LENGTH
TOKEN_HASH_LENGTH = 64
"""SHA-256 十六进制摘要的长度：邀请码、各类令牌、日历 token 只存摘要。"""
ROLE_LENGTH = 32
STATUS_LENGTH = 32
INITIAL_USER_SESSION_VERSION = 1
"""新账号的会话版本号；加一即吊销该用户的全部会话。"""
ACCOUNT_KEY_BYTES = 32
"""账号标识的随机字节数：建号时生成、与 id 无关、之后不变。会话里一并保存并校验，
防止删号后 id 被复用时旧 Cookie 接管新账号。"""
ACCOUNT_KEY_LENGTH = 64
"""账号标识列的长度（``token_urlsafe(32)`` 是 43 个字符）。"""
OWNER_PLACEHOLDER_USERNAME = "owner"
OWNER_PLACEHOLDER_EMAIL = "owner@localhost.invalid"
"""迁移插入的 owner 占位行；启动时 ``BootstrapService`` 用 ``OWNER_USERNAME`` / ``OWNER_EMAIL`` 覆盖。"""

# ---------- 邀请码与令牌 ----------
INVITE_CODE_BYTES = 16
"""邀请码明文 ``secrets.token_urlsafe`` 的字节数。"""
DEFAULT_INVITE_USES = 1
MAX_INVITE_USES = 100
DEFAULT_INVITE_DAYS = 7
MAX_INVITE_DAYS = 30
MAX_INVITE_NOTE_LENGTH = 128
MAX_USABLE_INVITES_PER_CREATOR = 20
"""每个操作者同时持有的可用邀请码上限（未吊销、未过期、还有次数）；要再建先吊销或等旧的用完。"""
AUTH_TOKEN_BYTES = 32
"""邮箱验证、找回口令、管理员重置令牌明文的字节数。"""
EMAIL_VERIFY_TOKEN_HOURS = 48
SELF_RESET_TOKEN_HOURS = 1
ADMIN_RESET_TOKEN_HOURS = 24
AUTH_TOKEN_TTL_MILLIS: dict[AuthTokenPurpose, int] = {
    AuthTokenPurpose.EMAIL_VERIFY: EMAIL_VERIFY_TOKEN_HOURS * MILLIS_PER_HOUR,
    AuthTokenPurpose.PASSWORD_RESET: SELF_RESET_TOKEN_HOURS * MILLIS_PER_HOUR,
    AuthTokenPurpose.ADMIN_RESET: ADMIN_RESET_TOKEN_HOURS * MILLIS_PER_HOUR,
}
"""各用途令牌的有效期（毫秒）。"""
CALENDAR_TOKEN_BYTES = 32
"""日历订阅 token 明文的字节数。"""

# ---------- TOTP ----------
TOTP_INTERVAL_SECONDS = 30
TOTP_DIGITS = 6
TOTP_VALID_WINDOW = 1
"""前后各容忍 1 个时间窗。"""
TOTP_ISSUER = PRODUCT_NAME
RECOVERY_CODE_COUNT = 8
RECOVERY_CODE_BYTES = 10
MAX_TOTP_CODE_LENGTH = 32
"""验证码 / 恢复码表单字段的粗上限。"""
PENDING_TOTP_TTL_SECONDS = 300
"""口令已过、等待验证码的会话标记有效期。"""

# ---------- 频控（每小时上限，按来源 IP 与按账号各一份） ----------
REGISTER_IP_MAX_PER_HOUR = 10
REGISTER_ACCOUNT_MAX_PER_HOUR = 3
FORGOT_IP_MAX_PER_HOUR = 10
FORGOT_ACCOUNT_MAX_PER_HOUR = 3
VERIFY_RESEND_IP_MAX_PER_HOUR = 10
VERIFY_RESEND_ACCOUNT_MAX_PER_HOUR = 3
TOTP_IP_MAX_PER_HOUR = 30
TOTP_ACCOUNT_MAX_PER_HOUR = 10
SMTP_TEST_ACCOUNT_MAX_PER_HOUR = 5
RATE_LIMIT_WINDOW_SECONDS = SECONDS_PER_HOUR
RATE_LIMIT_TRACKED_KEYS_LIMIT = 4096
"""每个频控器最多跟踪的键数，防止伪造大量来源撑爆内存。"""

# ---------- 公告、审计、管理端 ----------
MAX_ACTIVE_ANNOUNCEMENTS = 3
MAX_ANNOUNCEMENT_LENGTH = 1000
MAX_CLIENT_IP_LENGTH = 45
"""IPv6 文本形式的最大长度。"""
MAX_AUDIT_NAME_LENGTH = MAX_USERNAME_LENGTH
ADMIN_PAGE_SIZE = 20
MAX_ADMIN_SEARCH_LENGTH = 64
EMAIL_MASK = "***"
"""列表里邮箱脱敏的填充：``a***@example.com``。"""

# ---------- 单用户版（PR #8）的 scrypt 口令哈希：只用于校验迁移过来的 owner 口令 ----------
LEGACY_SCRYPT_ALGORITHM = "scrypt"
LEGACY_SCRYPT_FIELD_SEPARATOR = "$"
LEGACY_SCRYPT_FIELD_COUNT = 6
"""算法、n、r、p、salt、key 六段。"""
LEGACY_SCRYPT_MAX_MEMORY_BYTES = 128 * 1024 * 1024
"""校验时允许的内存上限：OpenSSL 默认上限 32 MiB 不够用；同时防止库里被写入离谱参数拖垮进程。"""
MAX_LEGACY_SCRYPT_COST = 2**20
MAX_LEGACY_SCRYPT_BLOCK_SIZE = 32
MAX_LEGACY_SCRYPT_PARALLELISM = 16
"""解析库里哈希时参数的上限，超出视为格式非法、校验不通过。"""
