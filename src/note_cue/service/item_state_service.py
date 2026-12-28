"""事务的已读、星标与延后（按用户隔离），以及延后预设的时间换算。

这几个标记只影响列表怎么显示，不算改动事务内容：不更新 ``gmt_modified``，也不记反馈。
"""

import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.clock import from_local, now_millis, to_local
from note_cue.consts.snooze_consts import (
    MAX_SNOOZE_DAYS,
    QUICK_SNOOZE_PRESETS,
    SNOOZE_EVENING_CUTOFF_HOUR,
    SNOOZE_EVENING_HOUR,
    SNOOZE_LATER_HOURS,
    SNOOZE_MORNING_HOUR,
    UNSNOOZE_PRESETS,
    SnoozePreset,
)
from note_cue.consts.time_consts import MILLIS_PER_DAY, MILLIS_PER_HOUR
from note_cue.consts.web_consts import DATETIME_INPUT_FORMAT, DAYS_PER_WEEK
from note_cue.dao import item_dao
from note_cue.dao.database import SessionFactory
from note_cue.labels import SNOOZE_LABELS
from note_cue.service.agenda import format_moment
from note_cue.service.errors import InvalidInputError, ItemNotFoundError

logger = logging.getLogger(__name__)


class ItemNotSnoozableError(InvalidInputError):
    """事务已完成、已忽略或已过期，不能延后。"""


@dataclass(frozen=True, slots=True)
class SnoozeOption:
    """延后菜单里的一个预设。"""

    preset: SnoozePreset
    label: str
    at_text: str
    """到点时间，如「明天 08:00」。"""


def _at_hour(day: date, hour: int, tz: ZoneInfo) -> int:
    return from_local(datetime(day.year, day.month, day.day, hour, tzinfo=tz), tz)


def preset_time(preset: SnoozePreset, now: int, tz: ZoneInfo) -> int | None:
    """预设对应的时间（毫秒时间戳），按 ``tz`` 的钟点算；现在不适用（或不是固定预设）时为 None。

    今天晚些是 18:00，已过 17:00 则为 3 小时后，跨过午夜就不适用；明天、下周一都是 08:00。
    """
    current = to_local(now, tz)
    today = current.date()
    match preset:
        case SnoozePreset.LATER_TODAY:
            if current.hour < SNOOZE_EVENING_CUTOFF_HOUR:
                return _at_hour(today, SNOOZE_EVENING_HOUR, tz)
            later = now + SNOOZE_LATER_HOURS * MILLIS_PER_HOUR
            return later if to_local(later, tz).date() == today else None
        case SnoozePreset.TOMORROW:
            return _at_hour(today + timedelta(days=1), SNOOZE_MORNING_HOUR, tz)
        case SnoozePreset.NEXT_WEEK:
            return _at_hour(today + timedelta(days=DAYS_PER_WEEK - today.weekday()), SNOOZE_MORNING_HOUR, tz)
        case _:
            return None


def snooze_options(now: int, tz: ZoneInfo) -> list[SnoozeOption]:
    """延后菜单里现在可选的预设，不适用的不列。"""
    times = ((preset, preset_time(preset, now, tz)) for preset in QUICK_SNOOZE_PRESETS)
    return [
        SnoozeOption(preset, SNOOZE_LABELS[preset], format_moment(at, now, tz))
        for preset, at in times
        if at is not None
    ]


def resolve_snooze_time(
    preset: SnoozePreset, until: str, now: int, tz: ZoneInfo, utc_offset: int | None = None
) -> int | None:
    """把提交的预设（和自己选的时间）换成到点时间。

    Args:
        until: ``datetime-local`` 输入框的值（``YYYY-MM-DDTHH:MM``），只有 ``CUSTOM`` 用到。
        now: 当前毫秒时间戳。
        tz: 预设的钟点按它算；没有 ``utc_offset`` 时 ``until`` 也按它解释。
        utc_offset: 填 ``until`` 的那台设备在所选时刻比 UTC 早多少分钟（东八区为 480），范围由 Web 层校验；
            没有脚本时为 None。

    Returns:
        到点的毫秒时间戳；``UNSNOOZE_PRESETS``（取消延后、移出「延后到点」）为 None。

    Raises:
        InvalidInputError: 预设现在不适用，或自己选的时间格式不对、不晚于现在、超过 ``MAX_SNOOZE_DAYS`` 天。
    """
    if preset in UNSNOOZE_PRESETS:
        return None
    if preset != SnoozePreset.CUSTOM:
        at = preset_time(preset, now, tz)
        if at is None:
            raise InvalidInputError(f"snooze preset not available now: {preset}")
        return at
    try:
        local = datetime.strptime(until, DATETIME_INPUT_FORMAT)
        if utc_offset is not None:
            local = local.replace(tzinfo=timezone(timedelta(minutes=utc_offset)))
        at = from_local(local, tz)
    except (ValueError, OverflowError) as exc:
        raise InvalidInputError("invalid snooze time") from exc
    if not now < at <= now + MAX_SNOOZE_DAYS * MILLIS_PER_DAY:
        raise InvalidInputError("snooze time out of range")
    return at


class ItemStateService:
    """已读、星标、延后的服务；无状态，可按需创建。"""

    def __init__(self, session_factory: SessionFactory) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
        """
        self._session_factory = session_factory

    async def mark_opened(self, user_id: int, item_id: int) -> bool:
        """打开了一条事务：未读的标为已读。

        Returns:
            是否改了；False 表示本来就已读，或事务不存在、不是该用户的（由随后的读取报 404）。

        Raises:
            DAOError: 写入失败。
        """
        async with self._session_factory() as session:
            is_changed = await item_dao.mark_read(session, user_id, [item_id], now_millis()) > 0
            if is_changed:
                await session.commit()
        return is_changed

    async def set_read(self, user_id: int, item_id: int, *, is_read: bool) -> None:
        """把该用户的一条事务标为已读或未读；已经是那样时什么也不改。

        Raises:
            ItemNotFoundError: 事务不存在或不属于该用户（两者不区分）。
            DAOError: 读写失败。
        """
        async with self._session_factory() as session:
            await _ensure_owned(session, user_id, item_id)
            if is_read:
                await item_dao.mark_read(session, user_id, [item_id], now_millis())
            else:
                await item_dao.mark_unread(session, user_id, [item_id])
            await session.commit()

    async def set_starred(self, user_id: int, item_id: int, *, is_starred: bool) -> None:
        """给该用户的一条事务加上或去掉星标。

        Raises:
            ItemNotFoundError: 事务不存在或不属于该用户（两者不区分）。
            DAOError: 读写失败。
        """
        async with self._session_factory() as session:
            await _ensure_owned(session, user_id, item_id)
            await item_dao.set_starred(session, user_id, [item_id], is_starred=is_starred)
            await session.commit()

    async def snooze(self, user_id: int, item_id: int, until: int | None) -> None:
        """把该用户的一条事务延后到 ``until``（毫秒时间戳，已由 ``resolve_snooze_time`` 校验）；None 为取消延后。

        Raises:
            ItemNotFoundError: 事务不存在或不属于该用户（两者不区分）。
            ItemNotSnoozableError: 事务已完成、已忽略或已过期。
            DAOError: 读写失败。
        """
        async with self._session_factory() as session:
            await _ensure_owned(session, user_id, item_id)
            if not await item_dao.set_snoozed_until(session, user_id, [item_id], until):
                raise ItemNotSnoozableError(f"item not active: {item_id}")
            await session.commit()
        logger.info("item snoozed, user_id=%d, item_id=%d, until=%s", user_id, item_id, until)


async def _ensure_owned(session: AsyncSession, user_id: int, item_id: int) -> None:
    if not await item_dao.list_owned_ids(session, user_id, [item_id]):
        raise ItemNotFoundError(f"item not found: {item_id}")
