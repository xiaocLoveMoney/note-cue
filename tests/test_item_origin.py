"""事务来源与「已完成」：群消息专有的逻辑不碰手动新建的与学习平台的事务；已完成的不提醒、不进收件箱与今天、
日历里没有，仍可手动恢复、忽略、纠正。"""

import secrets
from zoneinfo import ZoneInfo

import pytest

from note_cue.clock import now_millis
from note_cue.consts.bulk_consts import BulkAction
from note_cue.consts.calendar_consts import CalendarSyncState
from note_cue.consts.compose_consts import ITEM_SOURCE_FIELD
from note_cue.consts.item_consts import STUDY_ORIGINS, FeedbackVerdict, ItemOrigin, ItemStatus, Urgency
from note_cue.consts.notify_consts import NotifyKind
from note_cue.consts.time_consts import MILLIS_PER_DAY, MILLIS_PER_HOUR
from note_cue.consts.web_consts import CalendarView, ItemSortField, ListScope
from note_cue.dao import feedback_dao, item_dao, user_dao
from note_cue.dao.item_dao import ItemQuery, QqFilter
from note_cue.labels import SOURCE_LABELS
from note_cue.manager.password_hasher import token_digest
from note_cue.model.orm import NoticeItem
from note_cue.service.agenda import build_view
from note_cue.service.bulk_service import BulkCriteria, BulkService, BulkStateChange
from note_cue.service.calendar_service import CalendarService
from note_cue.service.calendar_view_service import CalendarViewService
from note_cue.service.dashboard_service import DashboardService
from note_cue.service.feedback_service import FeedbackService, ItemCorrection
from note_cue.service.item_state_service import ItemNotSnoozableError, ItemStateService
from note_cue.service.notify_service import format_item, format_item_mail
from tests.test_item_state import GROUP_ID, _add, _get, _item

TZ = ZoneInfo("Asia/Shanghai")
TOKEN_BYTES = 16
PAGE_SIZE = 50
OTHER_ORIGINS = (ItemOrigin.MANUAL, *sorted(STUDY_ORIGINS))


@pytest.fixture
async def owner_id(owner_user) -> int:
    return owner_user.id


def _of(origin: ItemOrigin, owner_id: int, now: int, title: str = "", **fields) -> NoticeItem:
    """某种来源的一条事务；不是群消息来的没有来源群。"""
    group_id = GROUP_ID if origin == ItemOrigin.GROUP else None
    return _item(title or origin.value, owner_id, now, origin=origin, group_id=group_id, **fields)


# ---------------------------------------------------------------- 来源


async def test_origin_defaults_to_group(session_factory, owner_id: int) -> None:
    (item_id,) = await _add(session_factory, _item("没写来源", owner_id, now_millis()))
    assert (await _get(session_factory, item_id)).origin == ItemOrigin.GROUP


async def test_message_only_queries_see_group_items_only(session_factory, owner_id: int) -> None:
    """指纹、归并、按群计数：四种来源各一条，指纹相同，只认群消息那条。"""
    now = now_millis()
    since = now - MILLIS_PER_DAY
    ids = await _add(session_factory, *(_of(origin, owner_id, now, fingerprint="same") for origin in ItemOrigin))
    group_item = ids[list(ItemOrigin).index(ItemOrigin.GROUP)]
    async with session_factory() as session:
        by_fingerprint = await item_dao.list_by_fingerprint(session, owner_id, "same", since)
        candidates = await item_dao.list_merge_candidates(session, owner_id, since)
        assert [item.id for item in by_fingerprint] == [item.id for item in candidates] == [group_item]
        assert await item_dao.count_by_group(session, owner_id) == {GROUP_ID: 1}


async def test_feedback_is_recorded_but_only_group_items_become_examples(session_factory, owner_id: int) -> None:
    now = now_millis()
    ids = dict(zip(ItemOrigin, await _add(session_factory, *(_of(o, owner_id, now) for o in ItemOrigin)), strict=True))
    service = FeedbackService(session_factory, TZ)
    verdicts = dict(zip(ItemOrigin, (*FeedbackVerdict, FeedbackVerdict.RELEVANT), strict=False))
    correction = ItemCorrection("改过的标题", None, now + MILLIS_PER_DAY, None, None)
    for origin, item_id in ids.items():
        assert await service.submit(owner_id, item_id, verdicts[origin], correction)
    async with session_factory() as session:
        examples = await feedback_dao.list_recent(session, owner_id, PAGE_SIZE)
        assert [feedback.item_id for feedback in examples] == [ids[ItemOrigin.GROUP]]
        for item_id in ids.values():
            assert len(await feedback_dao.list_for_item(session, owner_id, item_id)) == 1


async def test_overdue_includes_study_but_not_manual(session_factory, owner_id: int) -> None:
    now = now_millis()
    past = now - MILLIS_PER_HOUR
    fields = {"status": ItemStatus.EXPIRED, "deadline_at": past}
    ids = dict(
        zip(
            ItemOrigin, await _add(session_factory, *(_of(o, owner_id, now, **fields) for o in ItemOrigin)), strict=True
        )
    )
    dashboard = DashboardService(session_factory, TZ)
    snapshot = await dashboard.snapshot(owner_id)
    expected = {item_id for origin, item_id in ids.items() if origin != ItemOrigin.MANUAL}
    assert {view.item.id for view in snapshot.views if view.is_overdue} == expected
    assert snapshot.counts.today == len(expected)
    # 详情页按同一口径判断
    for item_id in ids.values():
        detail = await dashboard.item_detail(owner_id, item_id)
        assert detail.view.is_overdue == (item_id in expected)


async def test_qq_filter_hides_items_without_messages(session_factory, owner_id: int) -> None:
    now = now_millis()
    await _add(session_factory, *(_of(origin, owner_id, now) for origin in OTHER_ORIGINS))
    dashboard = DashboardService(session_factory, TZ)
    query = ItemQuery((), ItemSortField.CREATED, 1, PAGE_SIZE)
    assert (await dashboard.paged(owner_id, ListScope.ITEMS, query)).total == len(OTHER_ORIGINS)
    filtered = ItemQuery((), ItemSortField.CREATED, 1, PAGE_SIZE, QqFilter((1,)))
    assert (await dashboard.paged(owner_id, ListScope.ITEMS, filtered)).total == 0


@pytest.mark.parametrize("origin", list(ItemOrigin))
def test_view_and_push_name_the_source(origin: ItemOrigin) -> None:
    now = now_millis()
    item = _of(origin, 1, now, deadline_at=now + MILLIS_PER_DAY, confidence=1.0, reschedule_count=0)
    item.id = 1
    view = build_view(item, now, TZ, {GROUP_ID: "班级群"})
    assert view.origin == origin and view.is_manual == (origin == ItemOrigin.MANUAL)
    push, mail = format_item(item, TZ), format_item_mail(item, NotifyKind.IMMEDIATE, (), TZ)
    if origin == ItemOrigin.GROUP:
        assert view.source_label == "班级群"
        assert ITEM_SOURCE_FIELD not in push and ITEM_SOURCE_FIELD not in mail
        return
    name = SOURCE_LABELS[origin]
    assert view.source_label == view.group_label == name
    # 与「手动新建」同一字段、同一位置：最后一行
    assert push.splitlines()[-1] == f"{ITEM_SOURCE_FIELD}：{name}"
    assert mail.splitlines()[-1] == f"{ITEM_SOURCE_FIELD}: {name}"


# ---------------------------------------------------------------- 已完成


async def _add_done(session_factory, owner_id: int, **fields) -> int:
    now = now_millis()
    values = {"deadline_at": now + MILLIS_PER_DAY, "confidence": 1.0, "is_relevant": True, **fields}
    (item_id,) = await _add(
        session_factory, _of(ItemOrigin.CHAOXING, owner_id, now, "交过的作业", status=ItemStatus.DONE, **values)
    )
    return item_id


async def test_done_is_archived_and_leaves_the_agenda(session_factory, owner_id: int) -> None:
    item_id = await _add_done(session_factory, owner_id)
    dashboard = DashboardService(session_factory, TZ)
    snapshot = await dashboard.snapshot(owner_id)
    for scope in (ListScope.TODAY, ListScope.INBOX):
        assert dashboard.agenda(snapshot, scope).views == []
    assert (snapshot.counts.today, snapshot.counts.inbox) == (0, 0)
    archive = await dashboard.paged(owner_id, ListScope.ARCHIVE, ItemQuery((), ItemSortField.CREATED, 1, PAGE_SIZE))
    assert [view.item.id for view in archive.views] == [item_id]
    detail = await dashboard.item_detail(owner_id, item_id)
    assert detail.is_done and not detail.is_confirmed and not detail.is_ignored


async def test_done_is_not_in_calendar_or_ics(session_factory, owner_id: int) -> None:
    async with session_factory() as session:
        token = secrets.token_urlsafe(TOKEN_BYTES)
        await user_dao.set_calendar_token_hash(session, owner_id, token_digest(token), now_millis())
        await session.commit()
    item_id = await _add_done(session_factory, owner_id)
    calendar = CalendarService(session_factory, TZ)
    assert "交过的作业" not in (await calendar.build_ics(owner_id)).decode()
    assert await calendar.sync_state(owner_id, await _get(session_factory, item_id)) == CalendarSyncState.DONE
    snapshot = await DashboardService(session_factory, TZ).snapshot(owner_id)
    page = await CalendarViewService(session_factory, TZ).page(
        owner_id, CalendarView.WEEK, None, is_showing_ignored=True, snapshot=snapshot
    )
    assert "交过的作业" not in repr(page)


async def test_done_does_not_expire(session_factory, owner_id: int) -> None:
    now = now_millis()
    item_id = await _add_done(session_factory, owner_id, deadline_at=now - MILLIS_PER_HOUR)
    async with session_factory() as session:
        assert await item_dao.expire_due(session, owner_id, now) == 0
    assert (await _get(session_factory, item_id)).status == ItemStatus.DONE


@pytest.mark.parametrize(
    ("verdict", "status"),
    [
        (FeedbackVerdict.RELEVANT, ItemStatus.CONFIRMED),
        (FeedbackVerdict.IRRELEVANT, ItemStatus.IGNORED),
        # 改个标题不代表要再做一遍
        (FeedbackVerdict.CORRECTED, ItemStatus.DONE),
    ],
)
async def test_feedback_on_done_item(session_factory, owner_id: int, verdict, status) -> None:
    item_id = await _add_done(session_factory, owner_id)
    correction = ItemCorrection("改过的标题", None, None, None, None)
    assert await FeedbackService(session_factory, TZ).submit(owner_id, item_id, verdict, correction)
    item = await _get(session_factory, item_id)
    assert item.status == status
    assert (item.title == "改过的标题") == (verdict == FeedbackVerdict.CORRECTED)


async def test_marks_on_done_item(session_factory, owner_id: int) -> None:
    item_id = await _add_done(session_factory, owner_id)
    service = ItemStateService(session_factory)
    await service.set_starred(owner_id, item_id, is_starred=True)
    await service.set_read(owner_id, item_id, is_read=True)
    with pytest.raises(ItemNotSnoozableError):
        await service.snooze(owner_id, item_id, now_millis() + MILLIS_PER_DAY)
    item = await _get(session_factory, item_id)
    assert item.is_starred and item.read_at is not None and item.snoozed_until is None
    assert item.status == ItemStatus.DONE


@pytest.mark.parametrize("verdict", [FeedbackVerdict.RELEVANT, FeedbackVerdict.IRRELEVANT])
async def test_bulk_on_named_done_item_can_be_undone(session_factory, owner_id: int, verdict) -> None:
    item_id = await _add_done(session_factory, owner_id)
    service = BulkService(session_factory, TZ)
    batch = await service.apply_to_ids(owner_id, verdict, [item_id])
    assert batch.changed_count == 1
    assert (await _get(session_factory, item_id)).status != ItemStatus.DONE
    assert (await service.undo(owner_id, batch.batch_id)).restored_count == 1
    assert (await _get(session_factory, item_id)).status == ItemStatus.DONE


@pytest.mark.parametrize(
    ("criteria", "is_restored"),
    [
        (BulkCriteria(ListScope.ITEMS), False),
        (BulkCriteria(ListScope.STARRED), False),
        (BulkCriteria(ListScope.ARCHIVE), True),
        (BulkCriteria(ListScope.ITEMS, status=ItemStatus.DONE), True),
    ],
)
async def test_confirming_everything_restores_done_only_when_asked(
    session_factory, owner_id: int, criteria: BulkCriteria, is_restored: bool
) -> None:
    item_id = await _add_done(session_factory, owner_id, is_starred=True)
    batch = await BulkService(session_factory, TZ).apply_to_matching(owner_id, FeedbackVerdict.RELEVANT, criteria)
    assert (batch.changed_count, batch.remaining_count) == (int(is_restored), 0)
    expected = ItemStatus.CONFIRMED if is_restored else ItemStatus.DONE
    assert (await _get(session_factory, item_id)).status == expected


async def test_bulk_snooze_skips_done_item(session_factory, owner_id: int) -> None:
    now = now_millis()
    done = await _add_done(session_factory, owner_id)
    (pending,) = await _add(session_factory, _of(ItemOrigin.CHAOXING, owner_id, now, urgency=Urgency.DIGEST))
    change = BulkStateChange(BulkAction.SNOOZE, now + MILLIS_PER_DAY)
    assert await BulkService(session_factory, TZ).change_state_of_ids(owner_id, change, [done, pending]) == 1
    assert (await _get(session_factory, done)).snoozed_until is None
