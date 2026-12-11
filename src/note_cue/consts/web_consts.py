"""Web 看板相关常量。"""

from enum import StrEnum


class ItemSortField(StrEnum):
    """事务列表允许的排序字段（白名单）。"""

    CREATED = "created"
    START = "start"
    DEADLINE = "deadline"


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

MIN_SECRET_LENGTH = 16
"""看板口令、会话密钥、日历 token 的最小长度。"""
DATETIME_INPUT_FORMAT = "%Y-%m-%dT%H:%M"
DATETIME_DISPLAY_FORMAT = "%Y-%m-%d %H:%M"
SECURITY_HEADERS = {
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "Content-Security-Policy": "default-src 'self'; style-src 'self'; script-src 'none'; form-action 'self'",
}
