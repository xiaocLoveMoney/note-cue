"""事务（notice_item）与反馈相关常量。"""

from enum import StrEnum


class ItemStatus(StrEnum):
    """事务状态。"""

    PENDING = "pending"
    CONFIRMED = "confirmed"
    IGNORED = "ignored"
    EXPIRED = "expired"
    DONE = "done"
    """已完成：学习平台显示作业已交，由同步自动写入；不再提醒，进「已归档」。"""


class ItemOrigin(StrEnum):
    """事务从哪里来。取值与 ``StudyPlatform`` 的平台标识一致，互相转换不需要对照表。"""

    GROUP = "group"
    """QQ 群消息。"""
    MANUAL = "manual"
    """用户手动新建。"""
    CHAOXING = "chaoxing"
    UNIPUS = "unipus"


class Urgency(StrEnum):
    """紧急度：决定推送方式。"""

    IMMEDIATE = "immediate"
    """立即推送。"""
    DIGEST = "digest"
    """进入每日摘要。"""
    BOARD_ONLY = "board_only"
    """只进看板，不推送。"""


class ItemCategory(StrEnum):
    """事务类别，也是模型输出 category 字段的取值范围。"""

    MEETING = "meeting"
    DEADLINE = "deadline"
    EXAM = "exam"
    ACTIVITY = "activity"
    SCHEDULE_CHANGE = "schedule_change"
    NOTICE = "notice"
    OTHER = "other"


class UpsertChange(StrEnum):
    """一次候选写入事务库的结果。"""

    CREATED = "created"
    MERGED = "merged"
    RESCHEDULED = "rescheduled"
    SKIPPED = "skipped"


class FeedbackVerdict(StrEnum):
    """看板上的人工反馈。"""

    RELEVANT = "relevant"
    IRRELEVANT = "irrelevant"
    CORRECTED = "corrected"


ACTIVE_STATUSES = (ItemStatus.PENDING, ItemStatus.CONFIRMED)
STUDY_ORIGINS = (ItemOrigin.CHAOXING, ItemOrigin.UNIPUS)
"""由学习平台同步写入的事务；同步负责它们的时间与完成状态。"""
MAX_TITLE_LENGTH = 60
MAX_SUMMARY_LENGTH = 300
MAX_LOCATION_LENGTH = 100
MAX_ACTION_LENGTH = 200
MAX_REASON_LENGTH = 300

TITLE_SIMILARITY_THRESHOLD = 0.8
"""标题相似度达到该值（difflib ratio）且时间兼容时视为同一事务。"""
MERGE_LOOKBACK_DAYS = 14
"""只在最近这些天创建的事务里找可合并对象。"""
LOW_CONFIDENCE_THRESHOLD = 0.5
"""模型判为无关但置信度低于该值时仍进看板待确认（宁滥勿缺）。"""
CALENDAR_CONFIDENCE_THRESHOLD = 0.8
"""未人工确认的事务，置信度达到该值才进日历。"""
IMMEDIATE_WINDOW_HOURS = 48
"""开始时间或截止时间在该时长内的相关事务立即推送。"""
FINGERPRINT_LENGTH = 32
FALLBACK_TITLE_LENGTH = 30
"""模型不可用时，用原文前若干字作为待确认事务的标题。"""
RESCHEDULE_SIMILARITY_THRESHOLD = 0.5
"""模型判为「安排变更」时，同群事务标题相似度或包含度达到该值即视为改期对象。"""
ITEM_TIME_MIN_DAYS_BEFORE_SENT = 1
"""模型给出的开始 / 截止时间最早可以比消息发出时间早这么多天，再早的当作没有时间。"""
ITEM_TIME_MAX_DAYS_AFTER_SENT = 730
"""模型给出的开始 / 截止时间最晚可以比消息发出时间晚这么多天（约两年），再晚的当作没有时间。"""
