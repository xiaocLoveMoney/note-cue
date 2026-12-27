"""raw_message 表数据访问（按用户隔离；唯一约束 ``(user_id, group_id, message_id)``）。"""

from collections.abc import Collection, Sequence
from typing import Any

from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.consts.message_consts import PENDING_RESULTS
from note_cue.consts.time_consts import MILLIS_PER_DAY
from note_cue.dao.dialect import upsert_insert
from note_cue.dao.errors import wrap_dao_errors
from note_cue.model.orm import RawMessage, RawMessageQq, UserQq


@wrap_dao_errors
async def insert_ignore_duplicate(session: AsyncSession, user_id: int, values: dict[str, Any]) -> int | None:
    """插入一条消息；该用户的 (group_id, message_id) 已存在时忽略。``user_id`` 由本函数写入，``values`` 里不必带。

    Returns:
        新行 id；重复消息返回 None。
    """
    statement = (
        upsert_insert(session, RawMessage)
        .values(**{**values, "user_id": user_id})
        .on_conflict_do_nothing(index_elements=[RawMessage.user_id, RawMessage.group_id, RawMessage.message_id])
        .returning(RawMessage.id)
    )
    return (await session.execute(statement)).scalar_one_or_none()


@wrap_dao_errors
async def add_sources(session: AsyncSession, user_id: int, raw_message_id: int, user_qq_ids: Collection[int]) -> int:
    """记下这条消息来自该用户的哪些 QQ，已记过的跳过（调用方负责提交）。

    消息不属于该用户时什么也不做，别人的 QQ 一律忽略。

    Returns:
        新记下的来源数。
    """
    if not user_qq_ids:
        return 0
    owned = (
        select(RawMessage.id, UserQq.id)
        .join(UserQq, UserQq.user_id == RawMessage.user_id)
        .where(RawMessage.user_id == user_id, RawMessage.id == raw_message_id, UserQq.id.in_(sorted(set(user_qq_ids))))
    )
    values = [
        {"raw_message_id": message_id, "user_qq_id": user_qq_id}
        for message_id, user_qq_id in await session.execute(owned)
    ]
    if not values:
        return 0
    result = await session.execute(upsert_insert(session, RawMessageQq).values(values).on_conflict_do_nothing())
    return result.rowcount


@wrap_dao_errors
async def mark_at_me(session: AsyncSession, user_id: int, raw_message_id: int, prefilter_result: str, now: int) -> bool:
    """把还没处理的一条消息改记为「@我」，预筛结果一并更新（调用方负责提交）。

    消息先落库、被 @ 的那个 QQ 后登录时用：落库时还不知道它是本人的号。

    Returns:
        是否改了；已经是「@我」、已处理完，或不属于该用户时为 False。
    """
    statement = (
        update(RawMessage)
        .where(
            RawMessage.user_id == user_id,
            RawMessage.id == raw_message_id,
            RawMessage.is_at_me.is_(False),
            RawMessage.is_processed.is_(False),
        )
        .values(is_at_me=True, prefilter_result=prefilter_result, gmt_modified=now)
        .execution_options(synchronize_session=False)
    )
    return (await session.execute(statement)).rowcount > 0


@wrap_dao_errors
async def map_sources(
    session: AsyncSession, user_id: int, raw_message_ids: Collection[int]
) -> dict[int, tuple[int, ...]]:
    """该用户这些消息各自来自哪些 QQ（账号内编号，升序）；没有来源记录的不在结果里。"""
    if not raw_message_ids:
        return {}
    statement = (
        select(RawMessageQq.raw_message_id, UserQq.seq)
        .join(UserQq, UserQq.id == RawMessageQq.user_qq_id)
        .where(UserQq.user_id == user_id, RawMessageQq.raw_message_id.in_(sorted(set(raw_message_ids))))
        .order_by(RawMessageQq.raw_message_id, UserQq.seq)
    )
    sources: dict[int, list[int]] = {}
    for raw_message_id, seq in await session.execute(statement):
        sources.setdefault(raw_message_id, []).append(seq)
    return {raw_message_id: tuple(seqs) for raw_message_id, seqs in sources.items()}


@wrap_dao_errors
async def get_by_message_id(session: AsyncSession, user_id: int, group_id: int, message_id: str) -> RawMessage | None:
    """按群号与消息 id 查询该用户的消息。"""
    statement = select(RawMessage).where(
        RawMessage.user_id == user_id, RawMessage.group_id == group_id, RawMessage.message_id == message_id
    )
    return await session.scalar(statement)


@wrap_dao_errors
async def map_plain_texts(
    session: AsyncSession, user_id: int, group_ids: Collection[int], message_ids: Collection[str]
) -> dict[tuple[int, str], str]:
    """该用户在这些群里、这些消息 id 对应的正文，键为 (群号, 消息 id)；查不到的不在结果里。

    群号必须给：唯一索引是 (用户, 群, 消息 id)，只按消息 id 查会扫过该用户的全部消息。
    """
    if not message_ids:
        return {}
    statement = select(RawMessage.group_id, RawMessage.message_id, RawMessage.plain_text).where(
        RawMessage.user_id == user_id,
        RawMessage.group_id.in_(sorted(set(group_ids))),
        RawMessage.message_id.in_(sorted(set(message_ids))),
    )
    rows = await session.execute(statement)
    return {(group_id, message_id): plain_text for group_id, message_id, plain_text in rows}


@wrap_dao_errors
async def get_latest_from_sender(
    session: AsyncSession, user_id: int, group_id: int, sender_id: int, sent_at_or_before: int
) -> RawMessage | None:
    """同群同发送者在给定时刻（含）之前的最近一条非公告消息。"""
    statement = (
        select(RawMessage)
        .where(
            RawMessage.user_id == user_id,
            RawMessage.group_id == group_id,
            RawMessage.sender_id == sender_id,
            RawMessage.is_announcement.is_(False),
            RawMessage.sent_at <= sent_at_or_before,
        )
        .order_by(RawMessage.sent_at.desc(), RawMessage.id.desc())
        .limit(1)
    )
    return await session.scalar(statement)


@wrap_dao_errors
async def list_recent_from_sender(
    session: AsyncSession,
    user_id: int,
    group_id: int,
    sender_id: int,
    before_message_id: str,
    sent_at_or_before: int,
    limit: int,
) -> list[RawMessage]:
    """同群同发送者在某条消息之前（发送时间不晚于它，不含它自身）的最近几条非公告消息，按发送时间降序。"""
    statement = (
        select(RawMessage)
        .where(
            RawMessage.user_id == user_id,
            RawMessage.group_id == group_id,
            RawMessage.sender_id == sender_id,
            RawMessage.is_announcement.is_(False),
            RawMessage.message_id != before_message_id,
            RawMessage.sent_at <= sent_at_or_before,
        )
        .order_by(RawMessage.sent_at.desc(), RawMessage.id.desc())
        .limit(limit)
    )
    return list(await session.scalars(statement))


@wrap_dao_errors
async def list_group_messages_between(
    session: AsyncSession, user_id: int, group_id: int, sent_from: int, sent_to: int, limit: int
) -> list[RawMessage]:
    """某群在时间段内（含两端）的非公告消息，不论预筛结果，按发送时间升序。"""
    statement = (
        select(RawMessage)
        .where(
            RawMessage.user_id == user_id,
            RawMessage.group_id == group_id,
            RawMessage.is_announcement.is_(False),
            RawMessage.sent_at >= sent_from,
            RawMessage.sent_at <= sent_to,
        )
        .order_by(RawMessage.sent_at, RawMessage.id)
        .limit(limit)
    )
    return list(await session.scalars(statement))


@wrap_dao_errors
async def list_pending(session: AsyncSession, user_id: int, sent_before: int, limit: int) -> list[RawMessage]:
    """列出该用户未处理且需要判断的消息，按发送时间升序；模型请求失败后还在退避期的消息不列出。

    Args:
        sent_before: 只取不晚于该时间的消息；同时作为「现在」判断退避期是否已过。
        limit: 最多返回条数。
    """
    statement = (
        select(RawMessage)
        .where(
            RawMessage.user_id == user_id,
            RawMessage.is_processed.is_(False),
            RawMessage.prefilter_result.in_(PENDING_RESULTS),
            RawMessage.sent_at <= sent_before,
            or_(RawMessage.retry_after.is_(None), RawMessage.retry_after <= sent_before),
        )
        .order_by(RawMessage.sent_at, RawMessage.id)
        .limit(limit)
    )
    return list(await session.scalars(statement))


@wrap_dao_errors
async def mark_processed(session: AsyncSession, user_id: int, ids: Sequence[int], now: int) -> None:
    """把该用户的这些消息标记为已处理；别人的 id 不受影响。"""
    if not ids:
        return
    statement = (
        update(RawMessage)
        .where(RawMessage.user_id == user_id, RawMessage.id.in_(ids))
        .values(is_processed=True, gmt_modified=now)
    )
    await session.execute(statement)


@wrap_dao_errors
async def defer_after_llm_failure(
    session: AsyncSession, user_id: int, ids: Sequence[int], failures: int, retry_after: int, now: int
) -> None:
    """模型请求失败：记下失败轮数，到 ``retry_after`` 之前不再处理这些消息（调用方负责提交）。"""
    if not ids:
        return
    statement = (
        update(RawMessage)
        .where(RawMessage.user_id == user_id, RawMessage.id.in_(ids))
        .values(llm_request_failures=failures, retry_after=retry_after, gmt_modified=now)
    )
    await session.execute(statement)


@wrap_dao_errors
async def count_messages(session: AsyncSession, user_id: int) -> int:
    """该用户的消息总数。"""
    statement = select(func.count()).select_from(RawMessage).where(RawMessage.user_id == user_id)
    return int(await session.scalar(statement) or 0)


@wrap_dao_errors
async def count_daily_by_group(session: AsyncSession, user_id: int, since: int) -> dict[int, dict[int, int]]:
    """该用户 ``since`` 之后每个群每天收到的消息数。

    Args:
        since: 起点，通常是某天的本地零点；第 0 天即从它开始的 24 小时。

    Returns:
        群号 → {第几天: 消息数}，没有消息的日子不在内。
    """
    # 整数地板除：两种库都渲染成整数除法。不能写成 cast(a / b, Integer)——SQLAlchemy 2 的 / 是真除法，
    # PostgreSQL 上先转 NUMERIC 再四舍五入取整，下午的消息会被算进第二天；SQLite 则截断，两库结果不同
    day_index = (RawMessage.sent_at - since) // MILLIS_PER_DAY
    statement = (
        select(RawMessage.group_id, day_index, func.count())
        .where(RawMessage.user_id == user_id, RawMessage.sent_at >= since)
        .group_by(RawMessage.group_id, day_index)
    )
    counts: dict[int, dict[int, int]] = {}
    for group_id, day, count in await session.execute(statement):
        counts.setdefault(group_id, {})[int(day)] = int(count)
    return counts


@wrap_dao_errors
async def list_existing_message_ids(
    session: AsyncSession, user_id: int, group_id: int, message_ids: Sequence[str]
) -> set[str]:
    """给定的消息 id 里，该用户库中已有的那些。"""
    if not message_ids:
        return set()
    statement = select(RawMessage.message_id).where(
        RawMessage.user_id == user_id, RawMessage.group_id == group_id, RawMessage.message_id.in_(list(message_ids))
    )
    return set(await session.scalars(statement))
