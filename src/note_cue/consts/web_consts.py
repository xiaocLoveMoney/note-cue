"""Web 看板相关常量。"""

from enum import StrEnum


class ItemSortField(StrEnum):
    """事务列表允许的排序字段（白名单）。"""

    CREATED = "created"
    START = "start"
    DEADLINE = "deadline"


class NavKey(StrEnum):
    """侧边栏导航项，用于高亮当前页面。"""

    ITEMS = "items"
    GROUPS = "groups"
    SETTINGS = "settings"
    QQ = "qq"


class SettingsNotice(StrEnum):
    """设置页操作后的提示（经查询参数传递，取值走白名单）。"""

    SAVED = "saved"
    INVALID = "invalid"
    COOLDOWN = "cooldown"
    MAIL_TEST_SENT = "mail_test_sent"
    MAIL_TEST_SKIPPED = "mail_test_skipped"
    MAIL_TEST_FAILED = "mail_test_failed"
    BARK_TEST_SENT = "bark_test_sent"
    BARK_TEST_SKIPPED = "bark_test_skipped"
    BARK_TEST_FAILED = "bark_test_failed"
    LLM_TEST_OK = "llm_test_ok"
    LLM_TEST_SKIPPED = "llm_test_skipped"
    LLM_TEST_FAILED = "llm_test_failed"
    TEMPLATE_INVALID = "template_invalid"
    TEMPLATE_RESET = "template_reset"


class QqNotice(StrEnum):
    """QQ 接入页操作后的提示（经查询参数传递，取值走白名单）。"""

    TOKEN_SUBMITTED = "token_submitted"
    PASSWORD_SAVED = "password_saved"
    QRCODE_REFRESHED = "qrcode_refreshed"
    QUICK_LOGIN_STARTED = "quick_login_started"
    LOGGED_OUT = "logged_out"
    INVALID = "invalid"
    LLBOT_FAILED = "llbot_failed"


DEFAULT_PAGE_SIZE = 20
MAX_PAGE_SIZE = 100
MAX_PAGE_NUMBER = 10_000
MAX_PASSWORD_LENGTH = 256

SESSION_COOKIE_NAME = "note_cue_session"
SESSION_MAX_AGE_SECONDS = 7 * 24 * 3600
SESSION_USER_KEY = "logged_in"
SESSION_CSRF_KEY = "csrf_token"
CSRF_FORM_FIELD = "csrf_token"
CSRF_TOKEN_BYTES = 32

LOGIN_MAX_FAILURES = 5
LOGIN_LOCK_SECONDS = 300
LOGIN_TRACKED_CLIENTS_LIMIT = 1024
"""登录失败计数表的容量上限，防止伪造大量来源撑爆内存。"""

TEST_ACTION_COOLDOWN_SECONDS = 60
"""测试邮件、测试推送、测试模型连接各自两次之间的最小间隔，防止被当作发信 / 计费接口滥用。"""
CHECKBOX_ON = "on"
"""浏览器提交已勾选复选框时的默认值。"""

MIN_SECRET_LENGTH = 16
"""看板口令、会话密钥、日历 token 的最小长度。"""
DATETIME_INPUT_FORMAT = "%Y-%m-%dT%H:%M"
DATETIME_DISPLAY_FORMAT = "%Y-%m-%d %H:%M"
MAIL_PREVIEW_CSP = (
    "default-src 'none'; style-src 'unsafe-inline'; img-src data:; "
    "form-action 'none'; base-uri 'none'; frame-ancestors 'none'; sandbox"
)
"""邮件模板预览页的 CSP：页面是用户写的 HTML，邮件依赖内联样式，所以只放行内联样式，其余一律禁止。"""
CSP_HEADER = "Content-Security-Policy"
SECURITY_HEADERS = {
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    # 只允许同源的脚本与样式文件：没有内联脚本、内联样式，也不加载任何第三方资源；
    # data: 图片仅用于组件样式里内嵌的下拉箭头图标
    CSP_HEADER: (
        "default-src 'self'; style-src 'self'; script-src 'self'; img-src 'self' data:; "
        "form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
    ),
}
