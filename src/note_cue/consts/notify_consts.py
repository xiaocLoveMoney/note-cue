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


class NotifyResult(StrEnum):
    """推送结果。"""

    SENT = "sent"
    FAILED = "failed"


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
NOTICE_POLL_MINUTES = 15
EXPIRE_SCAN_MINUTES = 60
DIGEST_MAX_ITEMS = 20
