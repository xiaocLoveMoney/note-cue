"""ICS 日历相关常量。"""

from enum import StrEnum

from note_cue import PRODUCT_NAME

CALENDAR_PRODUCT_ID = "-//note-cue//QQ group notices//ZH"
CALENDAR_VERSION = "2.0"
CALENDAR_NAME = f"{PRODUCT_NAME} 群通知"
CALENDAR_UID_TEMPLATE = "note-cue-item-{item_id}@note-cue"
EVENT_DURATION_MINUTES = 60
DEADLINE_DURATION_MINUTES = 30
DEADLINE_SUMMARY_PREFIX = "[截止] "
ICS_MEDIA_TYPE = "text/calendar; charset=utf-8"
CALENDAR_FEED_PATH = "/calendar/{token}.ics"
"""ICS 订阅的路由模板；设置页拼订阅链接也用它。"""


class CalendarSyncState(StrEnum):
    """一条事务在 ICS 订阅里的情况（详情页「日历」卡片）。是否导出由 ``item_dao.calendar_export_condition`` 判定。"""

    SYNCED = "synced"
    """会出现在 ICS 订阅里。"""
    NO_FEED = "no_feed"
    """没有配置日历订阅 token，订阅地址不可用。"""
    NO_TIME = "no_time"
    """没有开始时间也没有截止时间。"""
    DONE = "done"
    """已完成的作业不再进日历。"""
    IGNORED = "ignored"
    EXPIRED = "expired"
    UNCONFIRMED = "unconfirmed"
    """待确认，但判为无关或置信度没到门槛；确认后会进订阅。"""
