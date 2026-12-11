"""时间工具：毫秒时间戳与本地时区之间的换算。"""

import time
from datetime import datetime
from zoneinfo import ZoneInfo

from note_cue.consts.time_consts import DAY_KEY_FORMAT, MILLIS_PER_SECOND


def now_millis() -> int:
    """当前时间，毫秒时间戳。"""
    return int(time.time() * MILLIS_PER_SECOND)


def to_local(millis: int, tz: ZoneInfo) -> datetime:
    """毫秒时间戳转为指定时区的 datetime。"""
    return datetime.fromtimestamp(millis / MILLIS_PER_SECOND, tz)


def from_local(value: datetime, tz: ZoneInfo) -> int:
    """datetime 转为毫秒时间戳；不带时区的 datetime 视为 ``tz`` 本地时间。"""
    aware = value if value.tzinfo else value.replace(tzinfo=tz)
    return int(aware.timestamp() * MILLIS_PER_SECOND)


def day_key(millis: int, tz: ZoneInfo) -> str:
    """毫秒时间戳所在的本地日期，如 ``20261211``。"""
    return to_local(millis, tz).strftime(DAY_KEY_FORMAT)
