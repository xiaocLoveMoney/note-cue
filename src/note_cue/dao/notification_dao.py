"""notification_log 表数据访问。

按用户隔离：去重键在每个用户下各自唯一（``(user_id, dedup_key)``）。
一个去重键只有一行：发送前先占住（``pending``），发完写结果；失败的行可以在次数上限内被再次占用重发。
"""

from collections.abc import Sequence
from typing import NamedTuple

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.consts.notify_consts import NotifyResult
from note_cue.dao.dialect import upsert_insert
from note_cue.dao.errors import wrap_dao_errors
from note_cue.model.orm import NotificationLog

UNCLAIMED_AT = 0
"""``claimed_at`` 为空（排队待发）时按这个时刻参与「是否已中断」的比较，即总是可以占用。"""


class ClaimedLog(NamedTuple):
    """占到的推送记录。"""

    log_id: int
    attempts: int
    """含本次在内的尝试次数；为 1 表示这是第一次发送。"""


@wrap_dao_errors
async def exists_sent(session: AsyncSession, user_id: int, dedup_key: str) -> bool:
    """该用户的这个去重键是否已经成功推送过。"""
    statement = select(NotificationLog.id).where(
        NotificationLog.user_id == user_id,
        NotificationLog.dedup_key == dedup_key,
        NotificationLog.result == NotifyResult.SENT,
    )
    return await session.scalar(statement) is not None


@wrap_dao_errors
async def enqueue(session: AsyncSession, log: NotificationLog) -> None:
    """排队一条待发推送（``pending``、未占用）；该用户的去重键已存在时什么也不做。调用方负责提交。

    调用方构造 ``log`` 时必须填 ``user_id``。
    """
    statement = (
        upsert_insert(session, NotificationLog)
        .values(
            user_id=log.user_id,
            dedup_key=log.dedup_key,
            item_id=log.item_id,
            channel=log.channel,
            kind=log.kind,
            result=NotifyResult.PENDING,
            error="",
            attempts=0,
            claimed_at=None,
            gmt_create=log.gmt_create,
            gmt_modified=log.gmt_create,
        )
        .on_conflict_do_nothing(index_elements=[NotificationLog.user_id, NotificationLog.dedup_key])
    )
    await session.execute(statement)


@wrap_dao_errors
async def claim(
    session: AsyncSession, user_id: int, log: NotificationLog, *, now: int, stale_before: int, max_attempts: int
) -> ClaimedLog | None:
    """占住一个去重键准备发送；调用方须立即提交，别的调用方才看得到。

    能占用的情况：键不存在（新插入一行）；排队待发；上次占用后超过 ``stale_before`` 仍没有结果（中断）；
    上次失败且尝试次数未达 ``max_attempts``。已发送、正在发送、失败次数用完的键都占不到。

    Args:
        user_id: 推送所属用户（以它为准，``log.user_id`` 不参与）。
        log: 要占用的推送（取其 dedup_key / item_id / channel / kind / gmt_create）。
        now: 当前时刻。
        stale_before: 占用时刻早于它的 ``pending`` 记录视为中断。
        max_attempts: 尝试次数上限。

    Returns:
        占到的记录；占不到返回 None。
    """
    inserted = await session.execute(
        upsert_insert(session, NotificationLog)
        .values(
            user_id=user_id,
            dedup_key=log.dedup_key,
            item_id=log.item_id,
            channel=log.channel,
            kind=log.kind,
            result=NotifyResult.PENDING,
            error="",
            attempts=1,
            claimed_at=now,
            gmt_create=now,
            gmt_modified=now,
        )
        .on_conflict_do_nothing(index_elements=[NotificationLog.user_id, NotificationLog.dedup_key])
        .returning(NotificationLog.id, NotificationLog.attempts)
    )
    row = inserted.one_or_none()
    if row is not None:
        return ClaimedLog(*row)
    is_interrupted = and_(
        NotificationLog.result == NotifyResult.PENDING,
        func.coalesce(NotificationLog.claimed_at, UNCLAIMED_AT) < stale_before,
    )
    statement = (
        update(NotificationLog)
        .where(
            NotificationLog.user_id == user_id,
            NotificationLog.dedup_key == log.dedup_key,
            NotificationLog.attempts < max_attempts,
            or_(NotificationLog.result == NotifyResult.FAILED, is_interrupted),
        )
        .values(
            result=NotifyResult.PENDING,
            attempts=NotificationLog.attempts + 1,
            claimed_at=now,
            gmt_modified=now,
        )
        .returning(NotificationLog.id, NotificationLog.attempts)
    )
    row = (await session.execute(statement)).one_or_none()
    return ClaimedLog(*row) if row is not None else None


@wrap_dao_errors
async def finish(session: AsyncSession, user_id: int, log_id: int, result: NotifyResult, error: str, now: int) -> None:
    """写入发送结果并释放占用（调用方负责提交）。"""
    statement = (
        update(NotificationLog)
        .where(NotificationLog.user_id == user_id, NotificationLog.id == log_id)
        .values(result=result, error=error, claimed_at=None, gmt_modified=now)
    )
    await session.execute(statement)


@wrap_dao_errors
async def remove(session: AsyncSession, user_id: int, log_id: int) -> None:
    """删除一条记录：渠道这次没有发送（被关闭 / 没有收件人），或排队的推送已经不需要了（调用方负责提交）。"""
    await session.execute(
        delete(NotificationLog).where(NotificationLog.user_id == user_id, NotificationLog.id == log_id)
    )


@wrap_dao_errors
async def list_queued_for_item(session: AsyncSession, user_id: int, item_id: int) -> list[NotificationLog]:
    """该用户某个事务排队待发、尚未被占用的推送。"""
    statement = (
        select(NotificationLog)
        .where(
            NotificationLog.user_id == user_id,
            NotificationLog.item_id == item_id,
            NotificationLog.result == NotifyResult.PENDING,
            NotificationLog.claimed_at.is_(None),
        )
        .order_by(NotificationLog.id)
    )
    return list(await session.scalars(statement))


@wrap_dao_errors
async def list_queued_by_kind(session: AsyncSession, user_id: int, kinds: Sequence[str]) -> list[NotificationLog]:
    """该用户这几类推送里排队待发、尚未被占用的。"""
    statement = (
        select(NotificationLog)
        .where(
            NotificationLog.user_id == user_id,
            NotificationLog.kind.in_(kinds),
            NotificationLog.result == NotifyResult.PENDING,
            NotificationLog.claimed_at.is_(None),
        )
        .order_by(NotificationLog.id)
    )
    return list(await session.scalars(statement))


@wrap_dao_errors
async def list_retryable(
    session: AsyncSession,
    user_id: int,
    kinds: Sequence[str],
    *,
    failed_since: int,
    stale_before: int,
    max_attempts: int,
) -> list[NotificationLog]:
    """该用户需要补发的推送：近期失败且还有次数的，以及排队或发送中超过时限仍没有结果的（视为中断）。

    Args:
        kinds: 只看这些推送类型。
        failed_since: 失败时间不早于它的才补发。
        stale_before: 最近一次排队 / 占用早于它的 ``pending`` 记录视为中断。
        max_attempts: 尝试次数上限；中断的记录不看次数，由调用方处理用完次数的情况。
    """
    is_retryable_failure = and_(
        NotificationLog.result == NotifyResult.FAILED,
        NotificationLog.attempts < max_attempts,
        NotificationLog.gmt_modified >= failed_since,
    )
    is_interrupted = and_(
        NotificationLog.result == NotifyResult.PENDING,
        func.coalesce(NotificationLog.claimed_at, NotificationLog.gmt_modified) < stale_before,
    )
    statement = (
        select(NotificationLog)
        .where(
            NotificationLog.user_id == user_id,
            NotificationLog.kind.in_(kinds),
            or_(is_retryable_failure, is_interrupted),
        )
        .order_by(NotificationLog.id)
    )
    return list(await session.scalars(statement))


@wrap_dao_errors
async def has_sent_since(
    session: AsyncSession, user_id: int, item_id: int, kind: str, channel: str, since: int
) -> bool:
    """该用户某事务在某渠道、某时刻之后是否成功发过某类推送。"""
    statement = select(NotificationLog.id).where(
        NotificationLog.user_id == user_id,
        NotificationLog.item_id == item_id,
        NotificationLog.kind == kind,
        NotificationLog.channel == channel,
        NotificationLog.result == NotifyResult.SENT,
        NotificationLog.gmt_modified >= since,
    )
    return await session.scalar(statement.limit(1)) is not None


@wrap_dao_errors
async def get_latest_sent_at(
    session: AsyncSession, user_id: int, key_prefix: str, channel: str, since: int
) -> int | None:
    """该用户在某渠道、某时刻之后，去重键以 ``key_prefix`` 开头的推送最近一次发出的时刻；没有则返回 None。"""
    statement = select(func.max(NotificationLog.gmt_modified)).where(
        NotificationLog.user_id == user_id,
        NotificationLog.dedup_key.startswith(key_prefix, autoescape=True),
        NotificationLog.channel == channel,
        NotificationLog.result == NotifyResult.SENT,
        NotificationLog.gmt_modified >= since,
    )
    return await session.scalar(statement)


@wrap_dao_errors
async def list_for_item(session: AsyncSession, user_id: int, item_id: int) -> list[NotificationLog]:
    """该用户某个事务的推送记录。"""
    statement = (
        select(NotificationLog)
        .where(NotificationLog.user_id == user_id, NotificationLog.item_id == item_id)
        .order_by(NotificationLog.id)
    )
    return list(await session.scalars(statement))


@wrap_dao_errors
async def list_recent_by_channel(
    session: AsyncSession, user_id: int, channel: str, limit: int
) -> list[NotificationLog]:
    """该用户某个渠道最近的推送记录，新的在前。"""
    statement = (
        select(NotificationLog)
        .where(NotificationLog.user_id == user_id, NotificationLog.channel == channel)
        .order_by(NotificationLog.id.desc())
        .limit(limit)
    )
    return list(await session.scalars(statement))
