"""推送与定时任务相关常量。"""

from enum import StrEnum

from note_cue import PRODUCT_NAME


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
    RETURNED = "returned"
    """作业被退回，要重做。"""
    STUDY_SUMMARY = "study_summary"
    """绑定学习平台后，已有的未交作业合成一条。"""
    STUDY_ACCOUNT = "study_account"
    """平台账号要用户处理（密码错误、需要验证码、登录失效）。"""


class NotifyResult(StrEnum):
    """推送结果。"""

    PENDING = "sending"
    """已占住去重键、还没有结果：排队待发（随事务一起写入），或正在发送。

    取值不用 ``pending``：会与事务状态 ``ItemStatus.PENDING`` 在看板的中文名表里撞键。
    """
    SENT = "sent"
    FAILED = "failed"


class ReminderTarget(StrEnum):
    """提醒针对的时间点：开始与截止分别提醒一次。"""

    START = "start"
    DEADLINE = "deadline"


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
    NotifyKind.RETURNED: "退回重做",
    NotifyKind.STUDY_SUMMARY: "作业汇总",
    NotifyKind.STUDY_ACCOUNT: "平台账号",
}
"""邮件主题与正文里的推送类型名称。"""
MAIL_EMPTY_VALUE = "—"
"""邮件里空字段的占位。"""
MAIL_SUBJECT_TAG = f"[{PRODUCT_NAME}]"
MAIL_HEADER_KIND = "X-Note-Cue-Kind"
MAIL_HEADER_ITEM_ID = "X-Note-Cue-Item-Id"
MAX_MAIL_SUBJECT_LENGTH = 150
MAIL_LOG_LIMIT = 10
"""设置页展示的最近邮件发送记录条数。"""

DEFAULT_BARK_SERVER = "https://api.day.app"
BARK_PUSH_PATH = "/push"
BARK_GROUP = PRODUCT_NAME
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
"""同一条推送（同一去重键）最多尝试的次数（含第一次）；即时、改期、提醒、摘要共用。"""
NOTIFY_PENDING_STALE_MINUTES = 10
"""占住去重键后超过这么久仍是「待发送」，视为发送中途被打断（进程退出等），由补发任务重新投递。"""
REMINDER_QUIET_AFTER_IMMEDIATE_HOURS = 2
"""某渠道刚发过新事务的即时推送后这么久之内，不再紧跟着发「即将开始」提醒。"""
DIGEST_MISFIRE_GRACE_SECONDS = 3600
"""每日摘要到点时若错过（进程正在重启、事件循环被占住），这段时间内补跑。"""
NOTICE_POLL_MINUTES = 15
EXPIRE_SCAN_MINUTES = 60
DIGEST_MAX_ITEMS = 20
"""每日摘要最多列出的事务数；超出时保留最新的，标题里写真实总数。"""
