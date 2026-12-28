"""两个平台共用的取值与时间换算。平台字段的类型不稳定（数字、数字文本、null 混用），这里统一从宽读取。"""

import re
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin, urlsplit

from note_cue.consts.time_consts import MILLIS_PER_MINUTE, MILLIS_PER_SECOND

PLATFORM_TZ = timezone(timedelta(hours=8))
"""两个平台页面上的时刻都是北京时间，与用户所在时区无关。"""
MAX_INT_TEXT_LENGTH = 18
SECONDS_EPOCH_CEILING = 100_000_000_000
"""小于它的时间戳按秒计（对应公元 5138 年），否则按毫秒。"""
FAR_FUTURE_MILLIS = 4_102_444_800_000
"""2100-01-01；平台用公元 3000 年一类的值表示「不限」。"""
MIN_YEAR = 2000
"""更早的年份不会是作业时间，按日期不存在处理。"""
MIDNIGHT_HOUR = 24
"""国内网站常把当天结束写成 24:00。"""

STABLE_ID_PATTERN = re.compile(r"[0-9A-Za-z][0-9A-Za-z_.:+\-]{0,63}")
"""能拼进标识与地址的平台 id：不含斜杠、引号与空白，且不以点开头；用 ``fullmatch``。"""
DATETIME_PATTERN = re.compile(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})[ T](\d{1,2}):(\d{2})")
"""``yyyy-MM-dd HH:mm[:ss]``；秒不需要，用 ``match`` 只认开头。"""


def clean_text(value: object, limit: int) -> str:
    """去掉不可见字符、压成单行并截断；不是文本或数字时返回空串。

    Args:
        value: 平台给的值。
        limit: 最多保留的字符数。
    """
    if isinstance(value, bool) or not isinstance(value, str | int | float):
        return ""
    joined = " ".join(str(value).split())
    # 去掉 NUL 与孤立代理字符：PostgreSQL 的文本列存不了
    return "".join(char for char in joined if char.isprintable())[:limit].rstrip()


def stable_id(value: object) -> str:
    """把平台的 id 转成文本；形状不对时返回空串，由调用方按「认不出来」处理。"""
    if isinstance(value, bool) or not isinstance(value, str | int):
        return ""
    text = str(value).strip()
    return text if STABLE_ID_PATTERN.fullmatch(text) else ""


def resolve_link(base: str, link: str) -> str:
    """把页面里的链接补成完整地址；写坏了（如 ``https://[bad``）时返回空串，由调用方按「认不出来」处理。"""
    try:
        url = urljoin(base, link.strip())
        urlsplit(url)
    except ValueError:
        return ""
    return url


def to_int(value: object) -> int | None:
    """读整数；接受数字文本与没有小数部分的浮点数，其余返回 None。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else None
    if not isinstance(value, str):
        return None
    text = value.strip()
    digits = text.removeprefix("-")
    if not digits.isascii() or not digits.isdigit() or len(digits) > MAX_INT_TEXT_LENGTH:
        return None
    return int(text)


def as_dict(value: object) -> dict[str, Any]:
    """是对象就原样返回，否则返回空字典。"""
    return value if isinstance(value, dict) else {}


def first_id(source: Mapping[str, Any], *names: str) -> str:
    """按先后顺序取第一个形状合法的 id。"""
    for name in names:
        found = stable_id(source.get(name))
        if found:
            return found
    return ""


def platform_millis(year: int, month: int, day: int, hour: int, minute: int) -> int | None:
    """北京时间换成毫秒时间戳；日期不存在（含早于 ``MIN_YEAR``、超出可表示范围）时返回 None。"""
    if year < MIN_YEAR:
        return None
    is_midnight = hour == MIDNIGHT_HOUR and minute == 0
    try:
        moment = datetime(year, month, day, 0 if is_midnight else hour, minute, tzinfo=PLATFORM_TZ)
        if is_midnight:
            moment += timedelta(days=1)
    except (ValueError, OverflowError):
        return None
    return int(moment.timestamp() * MILLIS_PER_SECOND)


def parse_moment(value: object) -> int | None:
    """读时间：秒或毫秒时间戳，或 ``yyyy-MM-dd HH:mm[:ss]``。

    Returns:
        毫秒时间戳，截到整分钟；没有、认不出来或表示「不限」时为 None。
    """
    number = to_int(value)
    if number is None and isinstance(value, str):
        matched = DATETIME_PATTERN.match(value.strip())
        number = platform_millis(*(int(part) for part in matched.groups())) if matched else None
    if number is None or number <= 0:
        return None
    millis = number * MILLIS_PER_SECOND if number < SECONDS_EPOCH_CEILING else number
    if millis >= FAR_FUTURE_MILLIS:
        return None
    return floor_minute(millis)


def floor_minute(millis: int) -> int:
    """截到整分钟：平台不同页面有的带秒、有的不带，截掉后同一份作业的截止时间才稳定。"""
    return millis - millis % MILLIS_PER_MINUTE


class TextExtractor(HTMLParser):
    """取页面上的可见文字与 ``aria-label``，按出现先后用空格连接。"""

    SKIPPED_TAGS = frozenset({"script", "style"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._skipping = False

    @classmethod
    def extract(cls, html: str) -> str:
        """返回压成单行的文字。"""
        parser = cls()
        parser.feed(html)
        parser.close()
        return " ".join(" ".join(parser._parts).split())

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """收下 ``aria-label``；脚本与样式里的内容不要。"""
        if tag in self.SKIPPED_TAGS:
            self._skipping = True
            return
        self._parts.extend(value for name, value in attrs if name == "aria-label" and value)

    def handle_endtag(self, tag: str) -> None:
        """离开脚本或样式。"""
        if tag in self.SKIPPED_TAGS:
            self._skipping = False

    def handle_data(self, data: str) -> None:
        """收下文字。"""
        if not self._skipping:
            self._parts.append(data)
