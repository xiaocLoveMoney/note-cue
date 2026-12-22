"""配额：每人关注的群数上限、原始消息保留天数与可占槽位数的读取和执行。

生效值 = 管理员给该用户的覆盖值，没有就取系统默认值；0 表示不限制（槽位数不允许 0）。写入只在 ``QuotaAdminService``。

接收 ``session`` 的函数做成模块函数：``IngestService`` 按用户构造、由多处组装，让它直接调用，
不必多一个构造参数（漏传就等于没有配额）。
"""

import asyncio
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.clock import now_millis
from note_cue.consts import slot_consts
from note_cue.consts.quota_consts import (
    DEFAULT_QUOTAS,
    HOSTED_DEFAULT_SLOT_LIMIT,
    NODE_DEFAULT_SLOT_LIMIT,
    QUOTA_NOT_SET,
    QUOTA_RANGES,
    QUOTA_UNLIMITED,
    QUOTAS_WITHOUT_UNLIMITED,
    RETENTION_BATCH_PAUSE_SECONDS,
    RETENTION_BATCH_SIZE,
    RETENTION_MAX_BATCHES,
    UNKNOWN_SENT_AT,
    QuotaKey,
)
from note_cue.consts.time_consts import MILLIS_PER_DAY
from note_cue.dao import app_setting_dao, quota_dao, user_setting_dao
from note_cue.dao.database import SessionFactory
from note_cue.service.errors import ServiceError

logger = logging.getLogger(__name__)

NO_CUTOFF = 0
"""不限制保留天数时的截止时刻：没有消息会早于它。"""


class GroupLimitReachedError(ServiceError):
    """关注的群数已到上限，不能再把「忽略」的群改为关注。"""


@dataclass(frozen=True, slots=True)
class QuotaValues:
    """配额的取值；群数与保留天数为 0 表示不限制。

    ``slot_limit`` 为 None 表示管理员没设过，按部署模式取默认值；用户实际能占几个槽位以
    ``QuotaService.load_slot_limit`` 为准。
    """

    group_limit: int
    retention_days: int
    slot_limit: int | None = None


@dataclass(frozen=True, slots=True)
class QuotaOverride:
    """管理员给某个用户的覆盖值；None 表示跟随系统默认值。"""

    group_limit: int | None = None
    retention_days: int | None = None
    slot_limit: int | None = None


@dataclass(frozen=True, slots=True)
class QuotaUsage:
    """群分级页展示的配额与当前用量。"""

    group_limit: int
    retention_days: int
    followed_count: int

    @property
    def is_group_limit_reached(self) -> bool:
        """关注的群数是否已到上限。"""
        return self.group_limit != QUOTA_UNLIMITED and self.followed_count >= self.group_limit


def is_valid_quota(key: QuotaKey, value: int) -> bool:
    """取值是否合法：在该项的范围内，或为 0（不限制，``SLOT_LIMIT`` 不允许）。"""
    minimum, maximum = QUOTA_RANGES[key]
    is_unlimited = value == QUOTA_UNLIMITED and key not in QUOTAS_WITHOUT_UNLIMITED
    return is_unlimited or minimum <= value <= maximum


def _parse(stored: Mapping[str, str], key: QuotaKey) -> int | None:
    """解析库里的值；没有或不合法时返回 None（不合法的记告警）。"""
    raw = stored.get(key)
    if raw is None or raw == QUOTA_NOT_SET:
        return None
    if not raw.isdecimal() or not is_valid_quota(key, int(raw)):
        logger.warning("stored quota is invalid and ignored, key=%s", key.value)
        return None
    return int(raw)


async def load_default_quota(session: AsyncSession) -> QuotaValues:
    """系统默认值。管理员没保存过时，群数与保留天数不限制，槽位数为 None（按部署模式）。"""
    stored = await app_setting_dao.list_values(session, list(QuotaKey))
    values = {key: _parse(stored, key) for key in DEFAULT_QUOTAS}
    resolved = {key: DEFAULT_QUOTAS[key] if value is None else value for key, value in values.items()}
    return QuotaValues(
        resolved[QuotaKey.GROUP_LIMIT], resolved[QuotaKey.RETENTION_DAYS], _parse(stored, QuotaKey.SLOT_LIMIT)
    )


async def load_quota_override(session: AsyncSession, user_id: int) -> QuotaOverride:
    """管理员给该用户的覆盖值。"""
    stored = await user_setting_dao.list_values(session, user_id, list(QuotaKey))
    return QuotaOverride(
        _parse(stored, QuotaKey.GROUP_LIMIT),
        _parse(stored, QuotaKey.RETENTION_DAYS),
        _parse(stored, QuotaKey.SLOT_LIMIT),
    )


async def load_quota(session: AsyncSession, user_id: int) -> QuotaValues:
    """该用户的生效配额：覆盖值优先于默认值。"""
    override = await load_quota_override(session, user_id)
    default = await load_default_quota(session)
    return QuotaValues(
        default.group_limit if override.group_limit is None else override.group_limit,
        default.retention_days if override.retention_days is None else override.retention_days,
        default.slot_limit if override.slot_limit is None else override.slot_limit,
    )


async def load_retention_cutoff(session: AsyncSession, user_id: int) -> int:
    """保留期的起点（毫秒）：早于它的原始消息算过期；不限制时为 ``NO_CUTOFF``。"""
    days = (await load_quota(session, user_id)).retention_days
    return NO_CUTOFF if days == QUOTA_UNLIMITED else now_millis() - days * MILLIS_PER_DAY


def is_past_retention(sent_at: int, cutoff: int) -> bool:
    """消息是否已过保留期，与清理的条件一致。

    补漏和公告轮询会反复取回旧内容，落库前用它挡住，否则刚清掉的消息又被存回来、再判断一遍。
    """
    return UNKNOWN_SENT_AT < sent_at < cutoff


async def apply_group_limit(session: AsyncSession, user_id: int, new_group_ids: Sequence[int], now: int) -> set[int]:
    """刚建档的群若让关注数超过上限，把超出的那些改为「忽略」；已有的群不动（调用方负责提交）。

    必须在插入这些群之后、同一个事务里调用。先插入再占用户行：同一用户并发发现不同的新群时，
    后占到的一方数得到先提交的群，不会一起越过上限。

    Args:
        new_group_ids: 本事务刚插入的群，按出现顺序；超出时留下靠前的。

    Returns:
        被改为「忽略」的群号。
    """
    if not new_group_ids:
        return set()
    limit = (await load_quota(session, user_id)).group_limit
    if limit == QUOTA_UNLIMITED:
        return set()
    await quota_dao.lock_user(session, user_id)
    overflow = await quota_dao.count_followed_groups(session, user_id) - limit
    if overflow <= 0:
        return set()
    ignored = set(new_group_ids[-overflow:])
    await quota_dao.ignore_groups(session, user_id, ignored, now)
    logger.info("group limit reached, user_id=%s, limit=%d, ignored_new_groups=%d", user_id, limit, len(ignored))
    return ignored


async def ensure_group_limit(session: AsyncSession, user_id: int) -> None:
    """用户把「忽略」的群改为关注之后的检查：关注的群数不能超过上限。

    须在更新之后、提交之前调用；抛出时由调用方回滚。先改群再占用户行，与 ``apply_group_limit`` 的加锁顺序
    一致，两者并发时不会互相等待。

    Raises:
        GroupLimitReachedError: 关注的群数超过上限。
    """
    limit = (await load_quota(session, user_id)).group_limit
    if limit == QUOTA_UNLIMITED:
        return
    await quota_dao.lock_user(session, user_id)
    if await quota_dao.count_followed_groups(session, user_id) > limit:
        raise GroupLimitReachedError(f"group limit reached: {limit}")


class QuotaService:
    """配额服务（单例）：页面展示用量，定时清理过期的原始消息，给出每人可占的槽位数。"""

    def __init__(self, session_factory: SessionFactory, *, is_node_mode: bool = False) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            is_node_mode: 是否节点模式，决定槽位数的默认值。
        """
        self._session_factory = session_factory
        self._fallback_slot_limit = NODE_DEFAULT_SLOT_LIMIT if is_node_mode else HOSTED_DEFAULT_SLOT_LIMIT

    @property
    def fallback_slot_limit(self) -> int:
        """管理员没设过系统默认值时每个账号能占的槽位数，随部署模式变。"""
        return self._fallback_slot_limit

    async def load_slot_limit(self, session: AsyncSession, user_id: int) -> int:
        """该用户最多能占几个槽位：覆盖值 → 系统默认值 → 按部署模式的默认值，再受总闸限制。

        占槽位时在同一个事务里调用，返回值传给 ``qq_slot_dao.claim_free`` 的 ``limit``。

        Raises:
            DAOError: 读库失败。
        """
        chosen = (await load_quota(session, user_id)).slot_limit
        return min(self._fallback_slot_limit if chosen is None else chosen, slot_consts.ACCOUNT_SLOT_LIMIT_CAP)

    async def get_usage(self, user_id: int) -> QuotaUsage:
        """该用户的生效配额与当前关注的群数。

        Raises:
            DAOError: 读库失败。
        """
        async with self._session_factory() as session:
            quota = await load_quota(session, user_id)
            followed_count = await quota_dao.count_followed_groups(session, user_id)
        return QuotaUsage(quota.group_limit, quota.retention_days, followed_count)

    async def purge_expired_messages(self, user_id: int) -> int:
        """清理该用户超过保留天数的原始消息，分批提交；单次有上限，剩下的下次继续。

        不论是否已判断过都清理；仍是事务来源的消息保留。

        Returns:
            本次删除的条数。

        Raises:
            DAOError: 数据库出错（已提交的批次不回滚）。
        """
        deleted = 0
        async with self._session_factory() as session:
            cutoff = await load_retention_cutoff(session, user_id)
        if cutoff == NO_CUTOFF:
            return deleted
        for _ in range(RETENTION_MAX_BATCHES):
            async with self._session_factory() as session:
                count = await quota_dao.delete_expired_messages(session, user_id, cutoff, RETENTION_BATCH_SIZE)
                await session.commit()
            deleted += count
            if count < RETENTION_BATCH_SIZE:
                break
            await asyncio.sleep(RETENTION_BATCH_PAUSE_SECONDS)
        if deleted:
            logger.info("expired raw messages purged, user_id=%s, count=%d", user_id, deleted)
        return deleted
