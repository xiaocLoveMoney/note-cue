"""管理后台 Web 层的常量：会话 Cookie、路径、导航，以及从事务前台借用的模板与静态文件名单。"""

from enum import StrEnum

from note_cue import PRODUCT_NAME

HUB_SESSION_COOKIE_NAME = "note_cue_hub_session"
"""Cookie 不区分端口：与事务前台同名时，同一主机上的两个应用会互相覆盖登录态。"""
HUB_SESSION_SECRET_INFO = b"note-cue-hub session v1"
"""派生会话签名密钥用的上下文。"""
CONSOLE_TITLE = f"{PRODUCT_NAME} 管理后台"
"""管理角色与未登录页面的 ``<title>`` 后缀；普通用户的页面只写产品名，不提管理后台。"""
HUB_TOTP_ISSUER = CONSOLE_TITLE
"""显示在认证器里的站点名，与事务前台的区分开。"""

NODES_PATH = "/nodes"
ACCOUNT_PATH = "/account"
ADMIN_OVERVIEW_PATH = "/admin"
ADMIN_USERS_PATH = "/admin/users"
ADMIN_INVITES_PATH = "/admin/invites"
ADMIN_NODES_PATH = "/admin/nodes"
ADMIN_RELEASES_PATH = "/admin/releases"
ADMIN_AUDIT_PATH = "/admin/audit"
ADMIN_SYSTEM_PATH = "/admin/system"


class HubNavKey(StrEnum):
    """页面所属的导航项。模板变量 ``nav`` 等于它时高亮；``account`` 与共用的账号页路由写入的值一致。

    ``nodes`` 与 ``account`` 是个人的事，入口在头像菜单，不在侧栏。
    """

    NODES = "nodes"
    ACCOUNT = "account"
    ADMIN_OVERVIEW = "admin_overview"
    ADMIN_USERS = "admin_users"
    ADMIN_INVITES = "admin_invites"
    ADMIN_NODES = "admin_nodes"
    ADMIN_RELEASES = "admin_releases"
    ADMIN_AUDIT = "admin_audit"
    ADMIN_SYSTEM = "admin_system"


SHARED_TEMPLATES = frozenset(
    {
        "login.html",
        "error.html",
        "auth/forgot.html",
        "auth/notice.html",
        "auth/reset.html",
        "auth/totp.html",
        "_brand.html",
        "_icons.html",
        "_macros.html",
    }
)
"""可以直接用事务前台的模板；名单外的一律当作不存在，避免误用带业务内容的页面。"""
SHARED_STATIC_FILES = frozenset(
    {
        "app.js",
        "theme-init.js",
        "fonts/google-sans-flex-latin.woff2",
        "img/logo.svg",
        "css/tokens.css",
        "css/ui.css",
        "css/app-tokens.css",
        "css/shell.css",
        "css/icons-motion.css",
        "css/components.css",
        "css/admin.css",
        "css/auth.css",
        "js/auth.js",
    }
)
"""可以直接用事务前台的静态文件，路径相对 ``/static/``。"""
