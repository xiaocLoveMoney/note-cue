"""学习平台账号与作业的数据访问：口径、排序、用户隔离。"""

import pytest

from note_cue.clock import now_millis
from note_cue.consts.item_consts import ItemCategory, ItemOrigin, ItemStatus, Urgency
from note_cue.consts.study_consts import STALE_OVERDUE_DAYS, StudyAccountState, StudyTaskState
from note_cue.consts.time_consts import MILLIS_PER_DAY, MILLIS_PER_HOUR
from note_cue.dao import study_dao
from note_cue.dao.database import SessionFactory, write_session
from note_cue.model.orm import NoticeItem, StudyAccount, StudyTask
from tests.study_support import CHAOXING, UNIPUS


@pytest.fixture
async def users(make_user) -> tuple[int, int]:
    return (await make_user(username="alice")).id, (await make_user(username="bob")).id


async def _add_task(factory: SessionFactory, user_id: int, key: str, **overrides) -> int:
    now = now_millis()
    values = {
        "platform": CHAOXING,
        "course_key": "c",
        "course_name": "课程",
        "title": key,
        "state": StudyTaskState.TODO,
        "gmt_create": now,
        "gmt_modified": now,
    }
    async with factory() as session:
        task = StudyTask(user_id=user_id, external_key=key, **{**values, **overrides})
        session.add(task)
        await session.commit()
        return task.id


async def _add_item(factory: SessionFactory, user_id: int, **overrides) -> int:
    now = now_millis()
    values = {"title": "t", "category": ItemCategory.DEADLINE, "urgency": Urgency.DIGEST, "fingerprint": ""}
    async with factory() as session:
        item = NoticeItem(
            user_id=user_id, origin=ItemOrigin.CHAOXING, gmt_create=now, gmt_modified=now, **{**values, **overrides}
        )
        session.add(item)
        await session.commit()
        return item.id


async def _add_account(factory: SessionFactory, user_id: int, platform, **overrides) -> None:
    now = now_millis()
    async with factory() as session:
        values = {"state": StudyAccountState.OK, "state_changed_at": now, "bound_at": now}
        account = StudyAccount(
            user_id=user_id, platform=platform, gmt_create=now, gmt_modified=now, **{**values, **overrides}
        )
        session.add(account)
        await session.commit()


async def test_count_open_and_isolation(session_factory, users) -> None:
    alice, bob = users
    now = now_millis()
    limit = now - STALE_OVERDUE_DAYS * MILLIS_PER_DAY
    await _add_task(session_factory, alice, "future", deadline_at=now + 1)
    await _add_task(session_factory, alice, "none")
    await _add_task(session_factory, alice, "returned", state=StudyTaskState.RETURNED, deadline_at=limit)
    await _add_task(session_factory, alice, "stale", deadline_at=limit - 1)
    await _add_task(session_factory, alice, "done", state=StudyTaskState.SUBMITTED)
    await _add_task(session_factory, alice, "unknown", state=StudyTaskState.UNKNOWN)
    await _add_task(session_factory, bob, "other", platform=UNIPUS)
    async with session_factory() as session:
        assert await study_dao.count_open(session, alice, now) == {CHAOXING: 3}
        assert await study_dao.count_open(session, bob, now) == {UNIPUS: 1}
        assert [task.external_key for task in await study_dao.list_tasks(session, bob, CHAOXING)] == []


async def test_due_and_upcoming_lists(session_factory, users) -> None:
    alice, bob = users
    now = now_millis()
    item_id = await _add_item(session_factory, alice)
    await _add_task(session_factory, alice, "untimed", item_id=item_id)
    await _add_task(session_factory, alice, "page-only")
    await _add_task(session_factory, alice, "later", deadline_at=now + 2 * MILLIS_PER_DAY, platform=UNIPUS)
    await _add_task(session_factory, alice, "end", deadline_at=now + MILLIS_PER_DAY)
    await _add_task(session_factory, alice, "soon", deadline_at=now)
    await _add_task(session_factory, alice, "past", deadline_at=now - 1)
    await _add_task(session_factory, alice, "done", deadline_at=now + 1, state=StudyTaskState.SUBMITTED)
    async with session_factory() as session:
        due = await study_dao.list_due_open(session, alice, now, now + MILLIS_PER_DAY)
        assert [task.external_key for task in due] == ["soon"]
        due = await study_dao.list_due_open(session, alice, now, now + 3 * MILLIS_PER_DAY)
        assert [task.external_key for task in due] == ["soon", "end", "later"]
        # 没有截止时间的排最后，只列有事务的
        upcoming = await study_dao.list_open_upcoming(session, alice, CHAOXING, now)
        assert [task.external_key for task in upcoming] == ["soon", "end", "untimed"]
        assert await study_dao.list_open_upcoming(session, bob, CHAOXING, now) == []
        assert (await study_dao.get_task_by_item(session, alice, item_id)).external_key == "untimed"
        assert await study_dao.get_task_by_item(session, bob, item_id) is None


async def test_accounts_due_and_delete_are_scoped(session_factory, users) -> None:
    alice, bob = users
    now = now_millis()
    await _add_account(session_factory, alice, CHAOXING, next_sync_at=now)
    await _add_account(session_factory, alice, UNIPUS, next_sync_at=None)
    await _add_account(session_factory, bob, CHAOXING, next_sync_at=now + MILLIS_PER_HOUR)
    for user_id, platform in ((alice, CHAOXING), (alice, UNIPUS), (bob, CHAOXING)):
        await _add_task(session_factory, user_id, "same-key", platform=platform)
    async with session_factory() as session:
        assert await study_dao.list_due_platforms(session, alice, now) == [CHAOXING]
        assert await study_dao.list_due_platforms(session, bob, now) == []
    async with write_session(session_factory) as session:
        assert await study_dao.lock_account(session, bob, UNIPUS) is None
        assert (await study_dao.lock_account(session, alice, CHAOXING)).user_id == alice
        await study_dao.delete_account(session, alice, CHAOXING)
    async with session_factory() as session:
        assert [account.platform for account in await study_dao.list_accounts(session, alice)] == [UNIPUS]
        assert await study_dao.list_tasks(session, alice, CHAOXING) == []
        assert len(await study_dao.list_tasks(session, alice, UNIPUS)) == 1
        assert len(await study_dao.list_tasks(session, bob, CHAOXING)) == 1


async def test_dismiss_only_touches_own_active_items(session_factory, users) -> None:
    alice, bob = users
    now = now_millis()
    active = await _add_item(session_factory, alice, snoozed_until=now + 1)
    done = await _add_item(session_factory, alice, status=ItemStatus.DONE)
    foreign = await _add_item(session_factory, bob)
    async with write_session(session_factory) as session:
        assert await study_dao.dismiss_active_items(session, alice, [active, done, foreign], now) == 1
        assert await study_dao.dismiss_active_items(session, alice, [], now) == 0
    async with session_factory() as session:
        rows = {item_id: await session.get(NoticeItem, item_id) for item_id in (active, done, foreign)}
        assert [row.status for row in rows.values()] == [ItemStatus.IGNORED, ItemStatus.DONE, ItemStatus.PENDING]
        assert rows[active].snoozed_until is None
        ignored = await study_dao.list_item_ids_in_status(session, alice, list(rows), ItemStatus.IGNORED)
        assert ignored == {active}
