"""study_account / study_task 表数据访问（按用户隔离，每个函数都带 ``user_id``）。

同步、绑定、解绑都先用 ``lock_account`` 锁住账号再读作业：作业行只在持有这把锁时才写。
涉及多条事务时按事务 id 升序加锁，与批量操作的顺序一致，不会互相死锁。
"""

from collections.abc import Collection

from sqlalchemy import ColumnElement, and_, delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.consts.item_consts import ACTIVE_STATUSES, ItemStatus
from note_cue.consts.study_consts import OPEN_TASK_STATES, STALE_OVERDUE_DAYS, StudyPlatform
from note_cue.consts.time_consts import MILLIS_PER_DAY
from note_cue.dao.dialect import begin_write
from note_cue.dao.errors import wrap_dao_errors
from note_cue.model.orm import AppUser, NoticeItem, StudyAccount, StudyTask


def _owned_account(user_id: int, platform: StudyPlatform) -> ColumnElement[bool]:
    return and_(StudyAccount.user_id == user_id, StudyAccount.platform == platform)


def _owned_tasks(user_id: int, platform: StudyPlatform) -> ColumnElement[bool]:
    return and_(StudyTask.user_id == user_id, StudyTask.platform == platform)


def _is_open() -> ColumnElement[bool]:
    return StudyTask.state.in_(OPEN_TASK_STATES)


# ---------------------------------------------------------------- 账号


@wrap_dao_errors
async def get_account(session: AsyncSession, user_id: int, platform: StudyPlatform) -> StudyAccount | None:
    """该用户在这个平台上绑定的账号；没有绑定返回 None。"""
    return await session.scalar(select(StudyAccount).where(_owned_account(user_id, platform)))


@wrap_dao_errors
async def list_accounts(session: AsyncSession, user_id: int) -> list[StudyAccount]:
    """该用户绑定的全部平台账号，按绑定先后。"""
    return list(
        await session.scalars(select(StudyAccount).where(StudyAccount.user_id == user_id).order_by(StudyAccount.id))
    )


@wrap_dao_errors
async def list_due_platforms(session: AsyncSession, user_id: int, now: int) -> list[StudyPlatform]:
    """该用户到了同步时间的平台；``next_sync_at`` 为空的在等用户处理，不算到点。"""
    statement = (
        select(StudyAccount.platform)
        .where(StudyAccount.user_id == user_id, StudyAccount.next_sync_at <= now)
        .order_by(StudyAccount.id)
    )
    return [StudyPlatform(platform) for platform in await session.scalars(statement)]


@wrap_dao_errors
async def lock_account(session: AsyncSession, user_id: int, platform: StudyPlatform) -> StudyAccount | None:
    """锁住该用户的这个平台账号，并读出库里最新的内容，直到提交或回滚；没有绑定返回 None。

    先锁用户行：两次首次绑定时账号行还不存在，靠它排队；也与注销账号的加锁顺序（先用户后业务表）一致，
    不会互相死锁。用 ``FOR NO KEY UPDATE``，不挡别的事务写带外键的业务数据。
    SQLite 没有行锁，改为先取整个库的写锁（见 ``begin_write``）。
    """
    await begin_write(session)
    await session.execute(select(AppUser.id).where(AppUser.id == user_id).with_for_update(key_share=True))
    statement = (
        select(StudyAccount)
        .where(_owned_account(user_id, platform))
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return await session.scalar(statement)


@wrap_dao_errors
async def insert_account(session: AsyncSession, account: StudyAccount) -> StudyAccount:
    """新增平台账号并刷新出 id（调用方已经 ``lock_account``，并负责提交）。"""
    session.add(account)
    await session.flush()
    return account


@wrap_dao_errors
async def delete_account(session: AsyncSession, user_id: int, platform: StudyPlatform) -> None:
    """删除平台账号与它的全部作业（调用方已经 ``lock_account``，并负责提交）；已生成的事务不动。"""
    await session.execute(delete(StudyTask).where(_owned_tasks(user_id, platform)))
    await session.execute(delete(StudyAccount).where(_owned_account(user_id, platform)))


# ---------------------------------------------------------------- 作业


@wrap_dao_errors
async def list_tasks(session: AsyncSession, user_id: int, platform: StudyPlatform) -> list[StudyTask]:
    """该用户在这个平台上的全部作业，按首次出现的先后。"""
    return list(await session.scalars(select(StudyTask).where(_owned_tasks(user_id, platform)).order_by(StudyTask.id)))


@wrap_dao_errors
async def get_task_by_item(session: AsyncSession, user_id: int, item_id: int) -> StudyTask | None:
    """生成了这条事务的作业；事务不是从作业来的、作业已删除，或不是该用户的，都返回 None。"""
    return await session.scalar(select(StudyTask).where(StudyTask.user_id == user_id, StudyTask.item_id == item_id))


@wrap_dao_errors
async def count_open(session: AsyncSession, user_id: int, now: int) -> dict[str, int]:
    """各平台的待交数：平台 → 份数，没有待交的平台不在结果里。逾期超过 ``STALE_OVERDUE_DAYS`` 天的不算。"""
    stale_before = now - STALE_OVERDUE_DAYS * MILLIS_PER_DAY
    statement = (
        select(StudyTask.platform, func.count())
        .where(
            StudyTask.user_id == user_id,
            _is_open(),
            or_(StudyTask.deadline_at.is_(None), StudyTask.deadline_at >= stale_before),
        )
        .group_by(StudyTask.platform)
    )
    return {platform: count for platform, count in await session.execute(statement)}


@wrap_dao_errors
async def list_due_open(session: AsyncSession, user_id: int, now: int, until: int) -> list[StudyTask]:
    """该用户截止时间落在 [now, until) 内、还没交的作业（全部平台），按截止时间先后。"""
    statement = (
        select(StudyTask)
        .where(StudyTask.user_id == user_id, _is_open(), StudyTask.deadline_at.between(now, until - 1))
        .order_by(StudyTask.deadline_at, StudyTask.id)
    )
    return list(await session.scalars(statement))


@wrap_dao_errors
async def list_open_upcoming(session: AsyncSession, user_id: int, platform: StudyPlatform, now: int) -> list[StudyTask]:
    """作业汇总里要列的：还没交、没逾期的作业，按截止时间先后，没有截止时间的排最后。

    没有截止时间的只列已经生成事务的：U校园新版没设截止的单元只在监督页显示，截止时间还没确认到的先不报。
    """
    is_listed_without_deadline = and_(StudyTask.deadline_at.is_(None), StudyTask.item_id.is_not(None))
    statement = (
        select(StudyTask)
        .where(
            _owned_tasks(user_id, platform),
            _is_open(),
            or_(StudyTask.deadline_at >= now, is_listed_without_deadline),
        )
        # 两种库对 NULL 的默认次序不同，先按「是否没有截止时间」排
        .order_by(StudyTask.deadline_at.is_(None), StudyTask.deadline_at, StudyTask.id)
    )
    return list(await session.scalars(statement))


# ---------------------------------------------------------------- 作业对应的事务


@wrap_dao_errors
async def lock_items(session: AsyncSession, user_id: int, item_ids: Collection[int]) -> dict[int, NoticeItem]:
    """按 id 升序锁住该用户的这些事务，并读出库里最新的内容，直到提交或回滚。

    Returns:
        事务 id → 事务；不存在或不是该用户的不在结果里。
    """
    if not item_ids:
        return {}
    statement = (
        select(NoticeItem)
        .where(NoticeItem.user_id == user_id, NoticeItem.id.in_(sorted(item_ids)))
        .order_by(NoticeItem.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return {item.id: item for item in await session.scalars(statement)}


@wrap_dao_errors
async def list_item_ids_in_status(
    session: AsyncSession, user_id: int, item_ids: Collection[int], status: ItemStatus
) -> set[int]:
    """这些事务里属于该用户、且正处于 ``status`` 的（不加锁）。"""
    if not item_ids:
        return set()
    statement = select(NoticeItem.id).where(
        NoticeItem.user_id == user_id, NoticeItem.id.in_(item_ids), NoticeItem.status == status
    )
    return set(await session.scalars(statement))


@wrap_dao_errors
async def dismiss_active_items(session: AsyncSession, user_id: int, item_ids: Collection[int], now: int) -> int:
    """把该用户这些事务里还活跃的改为已忽略，不写反馈（作业被撤销、平台解绑时用；调用方负责提交）。

    Returns:
        改了几条。
    """
    changed = 0
    for item in (await lock_items(session, user_id, item_ids)).values():
        if item.status in ACTIVE_STATUSES:
            item.status = ItemStatus.IGNORED
            item.is_relevant = False
            item.snoozed_until = None
            item.gmt_modified = now
            changed += 1
    return changed
