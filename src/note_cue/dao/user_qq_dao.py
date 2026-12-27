"""user_qq / user_qq_group 表数据访问：QQ 档案、各 QQ 所在的群与同步进度。取代原来按用户记的 ``sync_cursor``。

带 ``user_id`` 参数的函数都按它过滤。只收 ``user_qq_id`` 的函数供已经取到自己档案的调用方使用：
内部 id 不出现在页面与接口里，要从地址参数取档案一律先经 ``get_by_seq`` 或 ``map_seqs``。所有函数都不提交。
"""

from collections.abc import Collection
from dataclasses import dataclass

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.consts.qq_consts import MIN_QQ_SEQ
from note_cue.dao.dialect import greatest, upsert_insert
from note_cue.dao.errors import DAOError, wrap_dao_errors
from note_cue.model.orm import QqSlot, UserQq, UserQqGroup

MAX_CREATE_ATTEMPTS = 3
"""新建档案时编号被并发占用的重试次数；同一账号最多同时有三个 QQ 在登录。"""


@dataclass(frozen=True, slots=True)
class GroupMember:
    """在某个群里、仍占着槽位的一个 QQ。"""

    user_qq_id: int
    slot_id: int


# ---------------------------------------------------------------- 档案


@wrap_dao_errors
async def list_accounts(session: AsyncSession, user_id: int) -> list[UserQq]:
    """该用户的全部 QQ 档案（含已停用的），按编号升序。"""
    return list(await session.scalars(select(UserQq).where(UserQq.user_id == user_id).order_by(UserQq.seq)))


@wrap_dao_errors
async def get_by_seq(session: AsyncSession, user_id: int, seq: int) -> UserQq | None:
    """按账号内编号取档案；不存在或不是该用户的都返回 None。"""
    return await session.scalar(select(UserQq).where(UserQq.user_id == user_id, UserQq.seq == seq))


@wrap_dao_errors
async def get_by_self_id(session: AsyncSession, user_id: int, self_id: int) -> UserQq | None:
    """按 QQ 号取该用户的档案。"""
    return await session.scalar(select(UserQq).where(UserQq.user_id == user_id, UserQq.self_id == self_id))


@wrap_dao_errors
async def map_seqs(session: AsyncSession, user_id: int, seqs: Collection[int]) -> dict[int, int]:
    """账号内编号 → 档案 id；不存在或不是该用户的编号不在结果里。"""
    if not seqs:
        return {}
    rows = await session.execute(
        select(UserQq.seq, UserQq.id).where(UserQq.user_id == user_id, UserQq.seq.in_(sorted(seqs)))
    )
    return {seq: user_qq_id for seq, user_qq_id in rows}


@wrap_dao_errors
async def list_self_ids(session: AsyncSession, user_id: int) -> frozenset[int]:
    """该用户登录过的全部 QQ 号，用来判断「@我」；含已停用的，不含用户标为「不再是我的号」的。"""
    statement = select(UserQq.self_id).where(
        UserQq.user_id == user_id, UserQq.self_id.is_not(None), UserQq.is_disowned.is_(False)
    )
    return frozenset(self_id for self_id in await session.scalars(statement) if self_id is not None)


@wrap_dao_errors
async def ensure_account(session: AsyncSession, user_id: int, self_id: int | None, now: int) -> UserQq:
    """取这个号码的档案，没有就建。升级时留下的无号码档案先被填上，历史由此接到它名下。

    ``self_id`` 为 None（登录之前就要落库）时返回编号最小的档案，一条都没有就建一条无号码的。

    Raises:
        DAOError: 编号反复被并发占用，没有建成。
    """
    for _ in range(MAX_CREATE_ATTEMPTS):
        found = await _find_account(session, user_id, self_id)
        if found is not None:
            return found
        if self_id is not None and await _fill_unnamed(session, user_id, self_id, now):
            continue
        last_seq = await session.scalar(select(func.max(UserQq.seq)).where(UserQq.user_id == user_id))
        seq = MIN_QQ_SEQ if last_seq is None else last_seq + 1
        # 编号或号码被并发插入占走时忽略，回到循环开头重新取
        await session.execute(
            upsert_insert(session, UserQq)
            .values(user_id=user_id, seq=seq, self_id=self_id, gmt_create=now, gmt_modified=now)
            .on_conflict_do_nothing()
        )
    found = await _find_account(session, user_id, self_id)
    if found is None:
        raise DAOError("ensure_account failed: sequence numbers kept being taken")
    return found


async def _find_account(session: AsyncSession, user_id: int, self_id: int | None) -> UserQq | None:
    statement = select(UserQq).where(UserQq.user_id == user_id).order_by(UserQq.seq).limit(1)
    if self_id is not None:
        statement = statement.where(UserQq.self_id == self_id)
    return await session.scalar(statement.execution_options(populate_existing=True))


async def _fill_unnamed(session: AsyncSession, user_id: int, self_id: int, now: int) -> bool:
    """把号码填进无号码的第一条档案；没有这样的档案返回 False。"""
    result = await session.execute(
        update(UserQq)
        .where(UserQq.user_id == user_id, UserQq.seq == MIN_QQ_SEQ, UserQq.self_id.is_(None))
        .values(self_id=self_id, gmt_modified=now)
        .execution_options(synchronize_session=False)
    )
    return result.rowcount > 0


@wrap_dao_errors
async def set_label(session: AsyncSession, user_id: int, seq: int, label: str | None, now: int) -> bool:
    """改备注名，None 表示清除；不存在或不是该用户的返回 False。"""
    result = await session.execute(
        update(UserQq)
        .where(UserQq.user_id == user_id, UserQq.seq == seq)
        .values(label=label, gmt_modified=now)
        .execution_options(synchronize_session=False)
    )
    return result.rowcount > 0


@wrap_dao_errors
async def set_disowned(session: AsyncSession, user_id: int, seq: int, is_disowned: bool, now: int) -> bool:
    """标记一个停用的 QQ 是否已不归本人；不存在、不是该用户的，或正占着槽位的不改，返回 False。"""
    is_bound = select(QqSlot.id).where(QqSlot.user_qq_id == UserQq.id).exists()
    result = await session.execute(
        update(UserQq)
        .where(UserQq.user_id == user_id, UserQq.seq == seq, ~is_bound)
        .values(is_disowned=is_disowned, gmt_modified=now)
        .execution_options(synchronize_session=False)
    )
    return result.rowcount > 0


@wrap_dao_errors
async def clear_disowned(session: AsyncSession, user_qq_id: int, now: int) -> None:
    """这个号又登录了：重新算本人的。没有标记时不写库。"""
    await session.execute(
        update(UserQq)
        .where(UserQq.id == user_qq_id, UserQq.is_disowned.is_(True))
        .values(is_disowned=False, gmt_modified=now)
        .execution_options(synchronize_session=False)
    )


# ---------------------------------------------------------------- 所在的群


@wrap_dao_errors
async def replace_joined_groups(session: AsyncSession, user_qq_id: int, group_ids: Collection[int], now: int) -> None:
    """按最新的群列表整体刷新：列表里的标为在群里（没有的补一行），其余标为已退出。同步进度不动。"""
    rows = await session.execute(
        select(UserQqGroup.group_id, UserQqGroup.is_joined).where(UserQqGroup.user_qq_id == user_qq_id)
    )
    stored = {group_id: is_joined for group_id, is_joined in rows}
    joined = set(group_ids)
    changes = {group_id: True for group_id in joined if not stored.get(group_id, False)}
    changes |= {group_id: False for group_id, is_joined in stored.items() if is_joined and group_id not in joined}
    for group_id, is_joined in sorted(changes.items()):
        statement = upsert_insert(session, UserQqGroup).values(
            user_qq_id=user_qq_id,
            group_id=group_id,
            is_joined=is_joined,
            last_message_seq=0,
            last_notice_at=0,
            gmt_modified=now,
        )
        await session.execute(
            statement.on_conflict_do_update(
                index_elements=[UserQqGroup.user_qq_id, UserQqGroup.group_id],
                set_={"is_joined": is_joined, "gmt_modified": now},
            )
        )


@wrap_dao_errors
async def mark_all_left(session: AsyncSession, user_qq_id: int, now: int) -> None:
    """换号、退出登录之后：这个 QQ 不再算在任何群里，新消息不再归它。同步进度保留，重新登录后接着补漏。"""
    await session.execute(
        update(UserQqGroup)
        .where(UserQqGroup.user_qq_id == user_qq_id, UserQqGroup.is_joined.is_(True))
        .values(is_joined=False, gmt_modified=now)
        .execution_options(synchronize_session=False)
    )


@wrap_dao_errors
async def list_group_member_ids(session: AsyncSession, user_id: int, group_id: int) -> list[int]:
    """该用户现在在这个群里的 QQ（档案 id），按编号升序；公告由其中第一个在线的轮询。

    只算仍占着槽位的：掉线、暂停的照样算在群里，已回收、换下来的不算。
    """
    statement = (
        select(UserQq.id)
        .join(UserQqGroup, UserQqGroup.user_qq_id == UserQq.id)
        .join(QqSlot, QqSlot.user_qq_id == UserQq.id)
        .where(
            UserQq.user_id == user_id,
            QqSlot.user_id == user_id,
            UserQqGroup.group_id == group_id,
            UserQqGroup.is_joined.is_(True),
        )
        .order_by(UserQq.seq)
    )
    return list(await session.scalars(statement))


@wrap_dao_errors
async def map_group_members(session: AsyncSession, user_id: int) -> dict[int, tuple[GroupMember, ...]]:
    """群号 → 现在在群里的 QQ 与所在槽位，按编号升序；口径同 ``list_group_member_ids``，用来分配公告轮询。"""
    statement = (
        select(UserQqGroup.group_id, UserQq.id, QqSlot.id)
        .join(UserQq, UserQq.id == UserQqGroup.user_qq_id)
        .join(QqSlot, QqSlot.user_qq_id == UserQq.id)
        .where(UserQq.user_id == user_id, QqSlot.user_id == user_id, UserQqGroup.is_joined.is_(True))
        .order_by(UserQqGroup.group_id, UserQq.seq)
    )
    members: dict[int, list[GroupMember]] = {}
    for group_id, user_qq_id, slot_id in await session.execute(statement):
        members.setdefault(group_id, []).append(GroupMember(user_qq_id, slot_id))
    return {group_id: tuple(in_group) for group_id, in_group in members.items()}


@wrap_dao_errors
async def map_group_seqs(session: AsyncSession, user_id: int) -> dict[int, tuple[int, ...]]:
    """群号 → 现在在群里的 QQ 编号（升序），群分级页与导出用；不在任何 QQ 名下的群不在结果里。"""
    statement = (
        select(UserQqGroup.group_id, UserQq.seq)
        .join(UserQq, UserQq.id == UserQqGroup.user_qq_id)
        .where(UserQq.user_id == user_id, UserQqGroup.is_joined.is_(True))
        .order_by(UserQqGroup.group_id, UserQq.seq)
    )
    result: dict[int, list[int]] = {}
    for group_id, seq in await session.execute(statement):
        result.setdefault(group_id, []).append(seq)
    return {group_id: tuple(seqs) for group_id, seqs in result.items()}


# ---------------------------------------------------------------- 同步进度


@wrap_dao_errors
async def get_group_state(session: AsyncSession, user_qq_id: int, group_id: int) -> UserQqGroup | None:
    """一个 QQ 在一个群里的状态与同步进度。"""
    return await session.scalar(
        select(UserQqGroup).where(UserQqGroup.user_qq_id == user_qq_id, UserQqGroup.group_id == group_id)
    )


@wrap_dao_errors
async def get_last_message_seq(session: AsyncSession, user_qq_id: int, group_id: int) -> int:
    """这个 QQ 在这个群已同步到的最大消息序号；没有记录时为 0。"""
    statement = select(UserQqGroup.last_message_seq).where(
        UserQqGroup.user_qq_id == user_qq_id, UserQqGroup.group_id == group_id
    )
    return int(await session.scalar(statement) or 0)


@wrap_dao_errors
async def advance_cursor(
    session: AsyncSession, user_qq_id: int, group_id: int, *, message_seq: int, notice_at: int, now: int
) -> None:
    """把这个 QQ 的进度推进到不小于给定值（只增不减），一条 upsert 完成，并发写也不会回退。

    还没有这一行时按「在群里」插入：能收到消息就说明在群里。已有的行不改 ``is_joined``。
    """
    insert = upsert_insert(session, UserQqGroup)
    statement = insert.values(
        user_qq_id=user_qq_id,
        group_id=group_id,
        is_joined=True,
        last_message_seq=message_seq,
        last_notice_at=notice_at,
        gmt_modified=now,
    ).on_conflict_do_update(
        index_elements=[UserQqGroup.user_qq_id, UserQqGroup.group_id],
        set_={
            "last_message_seq": greatest(session, UserQqGroup.last_message_seq, insert.excluded.last_message_seq),
            "last_notice_at": greatest(session, UserQqGroup.last_notice_at, insert.excluded.last_notice_at),
            "gmt_modified": now,
        },
    )
    await session.execute(statement)
