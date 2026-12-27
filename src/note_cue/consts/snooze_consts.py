"""延后（到点再提醒）相关常量。"""

from enum import StrEnum


class SnoozePreset(StrEnum):
    """延后到什么时候（表单字段 ``preset``）。"""

    LATER_TODAY = "later_today"
    """今天晚些。"""
    TOMORROW = "tomorrow"
    NEXT_WEEK = "next_week"
    """下周一。"""
    CUSTOM = "custom"
    """自己选时间，另带 ``until``。"""
    NONE = "none"
    """取消延后。"""
    DISMISS = "dismiss"
    """移出「延后到点」：做的事和 ``NONE`` 一样，分开是为了提示能说对。"""


UNSNOOZE_PRESETS = frozenset({SnoozePreset.NONE, SnoozePreset.DISMISS})
"""去掉延后时间的预设。"""
QUICK_SNOOZE_PRESETS = (SnoozePreset.LATER_TODAY, SnoozePreset.TOMORROW, SnoozePreset.NEXT_WEEK)
"""由服务端算出时间、直接点选的预设，按菜单里的顺序。"""
SNOOZE_EVENING_HOUR = 18
"""「今天晚些」是几点。"""
SNOOZE_EVENING_CUTOFF_HOUR = 17
"""过了这个钟点，「今天晚些」改为若干小时之后。"""
SNOOZE_LATER_HOURS = 3
SNOOZE_MORNING_HOUR = 8
"""「明天」「下周一」是几点。"""
MAX_SNOOZE_DAYS = 365
"""自己选时间时最远可以延后多少天。"""
MAX_SNOOZE_UNTIL_LENGTH = len("2026-12-31T23:59")
MIN_UTC_OFFSET_MINUTES = -12 * 60
"""浏览器报来的时区偏移下限（本地时间比 UTC 晚 12 小时）。"""
MAX_UTC_OFFSET_MINUTES = 14 * 60
"""浏览器报来的时区偏移上限（基里巴斯 UTC+14）。"""
