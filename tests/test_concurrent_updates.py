"""先读后写的操作在并发下不丢更新：SQLite 靠事务一开始就取写锁，PostgreSQL 靠行锁。"""

import asyncio
from collections.abc import Awaitable, Callable

import pytest
from sqlalchemy import select, update

from note_cue.clock import now_millis
from note_cue.consts.auth_consts import MAX_USABLE_INVITES_PER_CREATOR
from note_cue.consts.item_consts import FeedbackVerdict, ItemStatus, Urgency
from note_cue.consts.web_consts import ListScope
from note_cue.dao import invite_dao, item_dao
from note_cue.dao.database import write_session
from note_cue.dao.dialect import SQLITE_DIALECT, LateWriteLockError, dialect_name
from note_cue.model.orm import NoticeItem
from note_cue.service import bulk_service
from note_cue.service.bulk_service import BulkCriteria
from note_cue.service.feedback_service import ItemCorrection
from note_cue.service.invite_service import InviteLimitError
from note_cue.service.item_service import ItemService
from tests.conftest import WebEnv
from tests.test_item_service import _candidate, _outcome, _seed_raw
from tests.test_item_state_web import _add, _get

WRITERS = 20
RACE_SECONDS = 0.3
"""给并发请求抢在中间提交的时间；它被锁挡住时，等这么久就继续。"""
USER_LOCATION = "用户改的地点"


def _racing(
    monkeypatch: pytest.MonkeyPatch, name: str, rival: Callable[[], Awaitable[object]]
) -> list[asyncio.Task[object]]:
    """``item_dao`` 的读取函数 ``name`` 第一次返回之后、调用方写入之前，让 ``rival`` 这个并发请求先跑。"""
    original = getattr(item_dao, name)
    started: list[asyncio.Task[object]] = []

    async def patched(*args, **kwargs):
        result = await original(*args, **kwargs)
        if not started:
            started.append(asyncio.ensure_future(rival()))
            await asyncio.wait(started, timeout=RACE_SECONDS)
        return result

    monkeypatch.setattr(item_dao, name, patched)
    return started


async def test_locked_read_modify_write_counts_every_writer(web: WebEnv) -> None:
    item_id = await _add(web, "计数")

    async def increase() -> None:
        async with web.context.session_factory() as session:
            assert await item_dao.lock_item(session, web.owner.id, item_id)
            count = await session.scalar(select(NoticeItem.reschedule_count).where(NoticeItem.id == item_id))
            await asyncio.sleep(0)
            await session.execute(update(NoticeItem).where(NoticeItem.id == item_id).values(reschedule_count=count + 1))
            await session.commit()

    await asyncio.gather(*(increase() for _ in range(WRITERS)))
    assert (await _get(web, item_id)).reschedule_count == WRITERS


async def test_write_session_commits_or_rolls_back(web: WebEnv) -> None:
    item_id = await _add(web, "写事务")
    renamed = update(NoticeItem).where(NoticeItem.id == item_id)
    async with write_session(web.context.session_factory) as session:
        await session.execute(renamed.values(title="已提交"))
    with pytest.raises(RuntimeError):
        async with write_session(web.context.session_factory) as session:
            await session.execute(renamed.values(title="不该留下"))
            raise RuntimeError("abort")
    assert (await _get(web, item_id)).title == "已提交"


async def test_taking_the_write_lock_after_a_query_is_rejected(web: WebEnv) -> None:
    """先查后锁时，SQLite 上那次查询不在写事务里：直接报错，而不是悄悄丢更新。"""
    item_id = await _add(web, "取锁太晚")
    async with web.context.session_factory() as session:
        if dialect_name(session) != SQLITE_DIALECT:
            pytest.skip("only SQLite takes a database-wide write lock")
        await item_dao.get_item(session, web.owner.id, item_id)
        with pytest.raises(LateWriteLockError):
            await item_dao.lock_item(session, web.owner.id, item_id)


async def test_bulk_undo_keeps_confirmation_made_during_bulk(web: WebEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    """批量操作读完快照、还没写入时来了一次单条确认：撤销之后应当是已确认，而不是更早的待确认。"""
    item_id = await _add(web, "竞争")
    rivals = _racing(
        monkeypatch,
        "lock_states",
        lambda: web.context.feedback.submit(web.owner.id, item_id, FeedbackVerdict.RELEVANT),
    )
    summary = await web.context.bulk.apply_to_ids(web.owner.id, FeedbackVerdict.IRRELEVANT, [item_id])
    await asyncio.gather(*rivals)
    await web.context.bulk.undo(web.owner.id, summary.batch_id)
    assert (await _get(web, item_id)).status == ItemStatus.CONFIRMED


async def test_merge_keeps_correction_made_while_merging(web: WebEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    """定时任务把新消息并进事务时，用户刚好提交了纠正：用户填的地点不能被合并盖掉。"""
    factory, tz, user_id = web.context.session_factory, web.context.settings.tz, web.owner.id
    await _seed_raw(factory, 2, user_id)
    service = ItemService(factory, tz)
    created = await service.upsert(user_id, _candidate("周五下午在主楼开班会"), _outcome(location=None))
    assert created.item_id is not None
    item_id = created.item_id
    correction = ItemCorrection(
        title="班会", start_at=None, deadline_at=None, location=USER_LOCATION, action_required=None
    )
    rivals = _racing(
        monkeypatch,
        "list_merge_candidates",
        lambda: web.context.feedback.submit(user_id, item_id, FeedbackVerdict.CORRECTED, correction),
    )
    merged = await service.upsert(
        user_id, _candidate("提醒一下，周五下午开班会别忘了", raw_ids=(2,)), _outcome(location="模型给的地点")
    )
    await asyncio.gather(*rivals)
    assert rivals and merged.item_id == item_id
    assert (await _get(web, item_id)).location == USER_LOCATION


async def test_concurrent_invites_respect_the_limit(web: WebEnv) -> None:
    results = await asyncio.gather(
        *(
            web.context.invites.create(web.owner, max_uses=1, valid_days=1, note="")
            for _ in range(MAX_USABLE_INVITES_PER_CREATOR + 5)
        ),
        return_exceptions=True,
    )
    assert sum(isinstance(result, InviteLimitError) for result in results) == 5
    async with web.context.session_factory() as session:
        usable = await invite_dao.count_usable_by_creator(session, web.owner.id, now_millis())
    assert usable == MAX_USABLE_INVITES_PER_CREATOR


@pytest.mark.parametrize("scope", [ListScope.STARRED, ListScope.ITEMS, ListScope.TODAY])
@pytest.mark.parametrize("verdict", [FeedbackVerdict.RELEVANT, FeedbackVerdict.IRRELEVANT])
async def test_select_all_over_the_limit_reaches_every_item(
    web: WebEnv, monkeypatch: pytest.MonkeyPatch, scope: ListScope, verdict: FeedbackVerdict
) -> None:
    """处理后的事务仍符合筛选条件时，再次「选择全部」要接着处理后面的，而不是又取到同样的前几条。"""
    monkeypatch.setattr(bulk_service, "MAX_BULK_ITEMS", 2)
    ids = [await _add(web, f"第 {n} 条", is_starred=True, urgency=Urgency.DIGEST) for n in range(5)]
    outcomes = []
    for _ in range(4):
        summary = await web.context.bulk.apply_to_matching(web.owner.id, verdict, BulkCriteria(scope))
        outcomes.append((summary.changed_count, summary.remaining_count))
    assert outcomes == [(2, 3), (2, 1), (1, 0), (0, 0)]
    expected = ItemStatus.CONFIRMED if verdict == FeedbackVerdict.RELEVANT else ItemStatus.IGNORED
    assert {(await _get(web, item_id)).status for item_id in ids} == {expected}
