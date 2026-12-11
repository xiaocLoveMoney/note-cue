"""推送与定时任务相关常量。"""

from enum import StrEnum


class NotifyChannel(StrEnum):
    """推送渠道。"""

    BARK = "bark"
    EMAIL = "email"
    QQ = "qq"


class NotifyKind(StrEnum):
    """推送类型。"""

    IMMEDIATE = "immediate"
    RESCHEDULED = "rescheduled"
    REMINDER = "reminder"
    DIGEST = "digest"
    TEST = "test"


class NotifyResult(StrEnum):
    """推送结果。"""

    SENT = "sent"
    FAILED = "failed"


class SmtpSecurity(StrEnum):
    """SMTP 连接加密方式。"""

    SSL = "ssl"
    STARTTLS = "starttls"
    PLAIN = "plain"
    """不加密，仅用于本机联调。"""


EVERY_ITEM_CHANNELS = frozenset({NotifyChannel.EMAIL})
"""不看紧急度、每条新事务都即时发送的渠道：邮件交给下游助手二次整理，需要完整的事务流。"""

MAIL_KIND_LABEL = {
    NotifyKind.IMMEDIATE: "新通知",
    NotifyKind.RESCHEDULED: "改期",
    NotifyKind.REMINDER: "即将开始",
    NotifyKind.DIGEST: "每日摘要",
    NotifyKind.TEST: "测试",
}
"""邮件主题与正文里的推送类型名称。"""
MAIL_EMPTY_VALUE = "—"
"""邮件里空字段的占位。"""
MAIL_SUBJECT_TAG = "[note-cue]"
MAIL_HEADER_KIND = "X-Note-Cue-Kind"
MAIL_HEADER_ITEM_ID = "X-Note-Cue-Item-Id"
MAX_MAIL_SUBJECT_LENGTH = 150
MAIL_LOG_LIMIT = 10
"""设置页展示的最近邮件发送记录条数。"""

DEFAULT_BARK_SERVER = "https://api.day.app"
BARK_PUSH_PATH = "/push"
BARK_GROUP = "note-cue"
BARK_LEVEL_TIME_SENSITIVE = "timeSensitive"
BARK_LEVEL_ACTIVE = "active"
HTTP_TIMEOUT_SECONDS = 10.0
SMTP_TIMEOUT_SECONDS = 15.0
DEFAULT_SMTP_PORT = 465
MAX_ERROR_TEXT_LENGTH = 300

REMINDER_LEAD_HOURS = 24
"""开始或截止前这么久发一次提醒。"""
DEFAULT_DIGEST_HOUR = 20
"""每日摘要的发送时刻（本地时区，小时）。"""
PIPELINE_INTERVAL_SECONDS = 20
REMINDER_SCAN_MINUTES = 10
NOTIFY_RETRY_MINUTES = 5
NOTIFY_RETRY_WINDOW_HOURS = 6
"""只重试这段时间内失败的推送，更早的不再打扰。"""
MAX_NOTIFY_ATTEMPTS = 4
"""同一条推送在同一渠道最多尝试的次数（含第一次）。"""
NOTICE_POLL_MINUTES = 15
EXPIRE_SCAN_MINUTES = 60
DIGEST_MAX_ITEMS = 20
