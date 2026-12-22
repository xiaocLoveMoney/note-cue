"""时间换算常量。全项目时间戳统一为毫秒整数。"""

MILLIS_PER_SECOND = 1000
MILLIS_PER_MINUTE = 60 * MILLIS_PER_SECOND
MILLIS_PER_HOUR = 60 * MILLIS_PER_MINUTE
MILLIS_PER_DAY = 24 * MILLIS_PER_HOUR
DEFAULT_TIMEZONE = "Asia/Shanghai"
DAY_KEY_FORMAT = "%Y%m%d"
LLM_DATETIME_FORMAT = "%Y-%m-%d %H:%M"
LLM_DATETIME_WEEKDAY_FORMAT = LLM_DATETIME_FORMAT + " %A"
"""给模型看的时间点带上星期几：「周五」「下周三」这类说法要靠星期才能换算。"""
DISCUSSION_TIME_FORMAT = "%H:%M"
"""群内讨论里与原消息同一天的发言只标时刻。"""
DISCUSSION_OTHER_DAY_FORMAT = "%m-%d %H:%M"
"""群内讨论里与原消息不在同一天（同一年）的发言带上月日，否则跨天讨论里的「明天」无从换算。"""
DISCUSSION_OTHER_YEAR_FORMAT = LLM_DATETIME_FORMAT
"""跨年的发言连年份一起标，避免 12-31 / 01-01 这类月日被套到错误的年份上。"""
MIN_LOCAL_YEAR = 2
"""能安全换算的最早年份（``datetime`` 下限是 1 年，留一年余量给时区偏移）。"""
MAX_LOCAL_YEAR = 9998
"""能安全换算的最晚年份（``datetime`` 上限是 9999 年，留一年余量给时区偏移）。"""
