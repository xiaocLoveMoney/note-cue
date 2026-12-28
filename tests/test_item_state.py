"""已读、星标、延后的判定与服务：SQL 与 Python 两种写法一致、预设时间、列表与计数口径、批量与撤销、手动事务。"""

import secrets
from datetime import datetime
from itertools import product
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from note_cue.clock import from_local, now_millis
from note_cue.consts.bulk_consts import BulkAction
from note_cue.consts.item_consts import FeedbackVerdict, ItemOrigin, ItemStatus, UpsertChange, Urgency
from note_cue.consts.snooze_consts import MAX_SNOOZE_DAYS, SnoozePreset
from note_cue.consts.time_consts import MILLIS_PER_DAY, MILLIS_PER_HOUR, MILLIS_PER_MINUTE
from note_cue.consts.web_consts import DATETIME_INPUT_FORMAT, AgendaBucket, ItemSortField, ListScope
from note_cue.dao import item_dao
from note_cue.dao.item_dao import ItemQuery
from note_cue.model.orm import NoticeItem
from note_cue.service import bulk_service
from note_cue.service.bulk_service import BulkCriteria, BulkService, BulkStateChange
from note_cue.service.dashboard_service import DashboardService, agenda_statuses
from note_cue.service.errors import InvalidInputError, ItemNotFoundError
from note_cue.service.feedback_service import FeedbackService
from note_cue.service.item_service import ItemService
from note_cue.service.item_state_service import (
    ItemNotSnoozableError,
    ItemStateService,
    preset_time,
    resolve_snooze_time,
    snooze_options,
)
from tests.test_item_service import _candidate, _outcome, _when
from tests.test_list_feedback_review import seed_owner_raw

TZ = ZoneInfo("Asia/Shanghai")
GROUP_ID = 900000061
FINGERPRINT_BYTES = 8
MISSING_ID = 2_000_000_000
PAGE_SIZE = 50


def _at(day: int, hour: int, minute: int = 0) -> int:
    """2026 年 12 月某天某时；12-16 是周三，12-21 是周一。"""
    return from_local(datetime(2026, 12, day, hour, minute), TZ)


def _item(title: str, user_id: int, now: int, **fields) -> NoticeItem:
    values = dict(
        summary="",
        category="meeting",
        urgency=Urgency.DIGEST,
        status=ItemStatus.PENDING,
        fingerprint=secrets.token_hex(FINGERPRINT_BYTES),
        group_id=GROUP_ID,
        gmt_create=now,
        gmt_modified=now,
    )
    return NoticeItem(user_id=user_id, title=title, **{**values, **fields})


async def _add(session_factory, *items: NoticeItem) -> list[int]:
    async with session_factory() as session:
        session.add_all(items)
        await session.commit()
        return [item.id for item in items]


async def _get(session_factory, item_id: int) -> NoticeItem:
    async with session_factory() as session:
        item = await session.get(NoticeItem, item_id)
    assert item is not None
    return item


@pytest.fixture
async def owner_id(owner_user) -> int:
    return owner_user.id


# ---------------------------------------------------------------- 判定


async def test_sql_and_python_rules_agree(session_factory, owner_id: int) -> None:
    now = now_millis()
    moments = (None, now - 1, now, now + 1)
    await _add(
        session_factory,
        *(
            _item(f"{status}/{read_at}/{snoozed}", owner_id, now, status=status, read_at=read_at, snoozed_until=snoozed)
            for status, read_at, snoozed in product(ItemStatus, moments, moments)
        ),
    )
    async with session_factory() as session:
        items = list(await session.scalars(select(NoticeItem)))
        for condition, rule in (
            (item_dao.unread_condition(now), item_dao.is_unread),
            (item_dao.snoozed_condition(now), item_dao.is_snoozed),
        ):
            matched = set(await session.scalars(select(NoticeItem.id).where(condition)))
            assert matched == {item.id for item in items if rule(item, now)}, rule.__name__
            assert matched and len(matched) < len(items)
        visible = await item_dao.list_active_ids(
            session, owner_id, None, statuses=item_dao.ACTIVE_STATUSES, visible_at=now
        )
        active = [item for item in items if item.status in item_dao.ACTIVE_STATUSES]
        assert set(visible) == {item.id for item in active if not item_dao.is_snoozed(item, now)}
        # 延后到点的排在最前
        resurfaced = {item.id for item in active if item_dao.is_resurfaced(item, now)}
        assert resurfaced and set(visible[: len(resurfaced)]) == resurfaced


# ---------------------------------------------------------------- 预设时间


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (_at(16, 0), _at(16, 18)),
        (_at(16, 16, 59), _at(16, 18)),
        (_at(16, 17), _at(16, 20)),
        (_at(16, 20, 59), _at(16, 23, 59)),
        (_at(16, 21), None),
        (_at(16, 23, 59), None),
    ],
)
def test_later_today(now: int, expected: int | None) -> None:
    assert preset_time(SnoozePreset.LATER_TODAY, now, TZ) == expected
    offered = [option.preset for option in snooze_options(now, TZ)]
    assert (SnoozePreset.LATER_TODAY in offered) == (expected is not None)
    assert offered[-2:] == [SnoozePreset.TOMORROW, SnoozePreset.NEXT_WEEK]


@pytest.mark.parametrize(
    ("day", "next_monday"), [(14, 21), (16, 21), (20, 21), (21, 28)], ids=["周一", "周三", "周日", "下个周一"]
)
def test_tomorrow_and_next_week(day: int, next_monday: int) -> None:
    now = _at(day, 10)
    assert preset_time(SnoozePreset.TOMORROW, now, TZ) == _at(day + 1, 8)
    assert preset_time(SnoozePreset.NEXT_WEEK, now, TZ) == _at(next_monday, 8)


def test_resolve_snooze_time() -> None:
    now = _at(16, 21, 30)

    def text(millis: int) -> str:
        return datetime.fromtimestamp(millis / 1000, TZ).strftime(DATETIME_INPUT_FORMAT)

    assert resolve_snooze_time(SnoozePreset.NONE, "", now, TZ) is None
    assert resolve_snooze_time(SnoozePreset.TOMORROW, "忽略这一项", now, TZ) == _at(17, 8)
    soon, latest = now + MILLIS_PER_MINUTE, now + MAX_SNOOZE_DAYS * MILLIS_PER_DAY
    for at in (soon, latest):
        assert resolve_snooze_time(SnoozePreset.CUSTOM, text(at), now, TZ) == at
    for bad in (
        "",
        "明天",
        "2026-13-01T08:00",
        "2026-12-17",
        text(now),
        text(now - 1),
        text(latest + MILLIS_PER_MINUTE),
    ):
        with pytest.raises(InvalidInputError):
            resolve_snooze_time(SnoozePreset.CUSTOM, bad, now, TZ)
    # 设备不在服务端时区：按它报的偏移解释，范围也按换算后的时刻判断；预设不受影响
    tokyo, newyork = 9 * 60, -5 * 60
    chosen = "2026-12-17T08:00"
    assert resolve_snooze_time(SnoozePreset.CUSTOM, chosen, now, TZ, 8 * 60) == _at(17, 8)
    assert resolve_snooze_time(SnoozePreset.CUSTOM, chosen, now, TZ, tokyo) == _at(17, 7)
    assert resolve_snooze_time(SnoozePreset.CUSTOM, chosen, now, TZ, newyork) == _at(17, 21)
    assert resolve_snooze_time(SnoozePreset.TOMORROW, "", now, TZ, newyork) == _at(17, 8)
    assert resolve_snooze_time(SnoozePreset.CUSTOM, "2026-12-16T09:00", now, TZ, newyork) == _at(16, 22)
    with pytest.raises(InvalidInputError):
        resolve_snooze_time(SnoozePreset.CUSTOM, "2026-12-16T22:00", now, TZ, tokyo)
    # 夜里已经没有「今天晚些」
    with pytest.raises(InvalidInputError):
        resolve_snooze_time(SnoozePreset.LATER_TODAY, "", now, TZ)


# ---------------------------------------------------------------- 单条的标记


async def test_marks_never_touch_modified_time(session_factory, owner_id: int, make_user) -> None:
    now = now_millis()
    created = now - MILLIS_PER_DAY
    (item_id,) = await _add(session_factory, _item("标记", owner_id, created))
    service = ItemStateService(session_factory)
    assert await service.mark_opened(owner_id, item_id) and not await service.mark_opened(owner_id, item_id)
    opened = await _get(session_factory, item_id)
    assert opened.read_at is not None and opened.read_at >= now
    await service.set_read(owner_id, item_id, is_read=False)
    assert (await _get(session_factory, item_id)).read_at is None
    await service.set_starred(owner_id, item_id, is_starred=True)
    await service.snooze(owner_id, item_id, now + MILLIS_PER_DAY)
    marked = await _get(session_factory, item_id)
    assert (marked.is_starred, marked.snoozed_until) == (True, now + MILLIS_PER_DAY)
    await service.snooze(owner_id, item_id, None)
    await service.set_starred(owner_id, item_id, is_starred=False)
    cleared = await _get(session_factory, item_id)
    assert (cleared.is_starred, cleared.snoozed_until, cleared.gmt_modified) == (False, None, created)

    # 别人的与不存在的一样，且什么都不改
    stranger = (await make_user()).id
    for user_id, target in ((stranger, item_id), (owner_id, MISSING_ID)):
        assert not await service.mark_opened(user_id, target)
        for attempt in (
            service.set_read(user_id, target, is_read=True),
            service.set_starred(user_id, target, is_starred=True),
            service.snooze(user_id, target, now + MILLIS_PER_DAY),
        ):
            with pytest.raises(ItemNotFoundError):
                await attempt
    untouched = await _get(session_factory, item_id)
    assert (untouched.read_at, untouched.is_starred, untouched.snoozed_until) == (None, False, None)


@pytest.mark.parametrize("status", [ItemStatus.IGNORED, ItemStatus.EXPIRED])
async def test_only_active_items_can_be_snoozed(session_factory, owner_id: int, status: ItemStatus) -> None:
    now = now_millis()
    (item_id,) = await _add(session_factory, _item("已归档", owner_id, now, status=status))
    with pytest.raises(ItemNotSnoozableError):
        await ItemStateService(session_factory).snooze(owner_id, item_id, now + MILLIS_PER_DAY)
    assert (await _get(session_factory, item_id)).snoozed_until is None


async def test_feedback_ends_the_snooze(session_factory, owner_id: int) -> None:
    now = now_millis()
    until = now + MILLIS_PER_DAY
    ids = await _add(
        session_factory,
        _item("延后后确认", owner_id, now, snoozed_until=until),
        _item("已确认又延后", owner_id, now, status=ItemStatus.CONFIRMED, snoozed_until=until),
    )
    service = FeedbackService(session_factory, TZ)
    for item_id in ids:
        await service.submit(owner_id, item_id, FeedbackVerdict.RELEVANT)
        item = await _get(session_factory, item_id)
        assert (item.status, item.snoozed_until) == (ItemStatus.CONFIRMED, None), item.title


async def test_content_change_makes_item_unread_again(session_factory) -> None:
    user_id = await seed_owner_raw(session_factory, 3)
    items, states = ItemService(session_factory, TZ), ItemStateService(session_factory)
    title = "班会：寒假实践分组"
    created = await items.upsert(
        user_id, _candidate("A", raw_ids=[1]), _outcome(title=title, start_time=_when(5 * MILLIS_PER_DAY))
    )
    assert (await _get(session_factory, created.item_id)).read_at is None
    await states.mark_opened(user_id, created.item_id)
    moved = await items.upsert(
        user_id,
        _candidate("B", raw_ids=[2]),
        _outcome(title="班会改期", category="schedule_change", start_time=_when(6 * MILLIS_PER_DAY)),
    )
    assert (moved.change, moved.item_id) == (UpsertChange.RESCHEDULED, created.item_id)
    assert (await _get(session_factory, created.item_id)).read_at is None


# ---------------------------------------------------------------- 列表与计数


async def test_lists_and_counts_follow_the_snooze(session_factory, owner_id: int) -> None:
    now = now_millis()
    soon = now + MILLIS_PER_MINUTE
    visible, read, snoozed_late, snoozed_soon, resurfaced = await _add(
        session_factory,
        _item("普通", owner_id, now, start_at=soon),
        _item("读过", owner_id, now, start_at=soon + 1, read_at=now, is_starred=True),
        _item("后延后", owner_id, now, start_at=soon, snoozed_until=now + 2 * MILLIS_PER_DAY),
        _item("先延后", owner_id, now, start_at=soon, snoozed_until=now + MILLIS_PER_DAY, is_starred=True),
        _item(
            "到点",
            owner_id,
            now,
            start_at=now + 9 * MILLIS_PER_DAY,
            snoozed_until=now - MILLIS_PER_HOUR,
            read_at=now - MILLIS_PER_DAY,
        ),
    )
    dashboard = DashboardService(session_factory, TZ)
    for scope in (ListScope.TODAY, ListScope.INBOX):
        snapshot = await dashboard.snapshot(owner_id, statuses=agenda_statuses(scope), is_hiding_snoozed=True)
        listing = dashboard.agenda(snapshot, scope)
        assert [view.item.id for view in listing.views] == [resurfaced, visible, read]
        assert listing.sections[0].bucket == AgendaBucket.RESURFACED
        assert (listing.total, listing.range_start, listing.range_end) == (3, 1, 3)
        # 上一条 / 下一条与列表的先后一致
        assert listing.neighbor_ids(visible) == (resurfaced, read)
        assert listing.neighbor_ids(resurfaced) == (None, visible) and listing.neighbor_ids(read) == (visible, None)
        assert listing.neighbor_ids(snoozed_soon) is None
    counts = await dashboard.nav_counts(owner_id)
    # 收件箱只数未读；延后中的都不算
    assert counts.inbox == 2
    query = ItemQuery((), ItemSortField.CREATED, 1, PAGE_SIZE)
    snoozed = await dashboard.paged(owner_id, ListScope.SNOOZED, query)
    assert [view.item.id for view in snoozed.views] == [snoozed_soon, snoozed_late]
    starred = await dashboard.paged(owner_id, ListScope.STARRED, query)
    assert [view.item.id for view in starred.views] == [snoozed_soon, read]
    # 日历的待确认面板与「日程概览」仍列出延后中的，时间到了照样看得见
    assert len((await dashboard.snapshot(owner_id)).views) == 5


async def test_neighbors_match_the_listing_across_pages(session_factory, owner_id: int) -> None:
    now = now_millis()
    items = [_item(f"相邻{index}", owner_id, now + index % 2, start_at=now + index // 2) for index in range(7)]
    await _add(session_factory, *items)
    dashboard = DashboardService(session_factory, TZ)
    for sort in ItemSortField:
        query = ItemQuery((ItemStatus.PENDING,), sort, 1, PAGE_SIZE)
        order = [view.item.id for view in (await dashboard.paged(owner_id, ListScope.ITEMS, query)).views]
        for index, item_id in enumerate(order):
            expected = (order[index - 1] if index else None, order[index + 1] if index + 1 < len(order) else None)
            # 页码、每页条数不影响结果
            narrow = ItemQuery((ItemStatus.PENDING,), sort, 3, 1)
            assert await dashboard.neighbors(owner_id, ListScope.ITEMS, narrow, item_id) == expected, sort
        assert await dashboard.neighbors(owner_id, ListScope.ARCHIVE, query, order[0]) is None
    found = [view.item.id for view in (await dashboard.search(owner_id, "相邻", 1, PAGE_SIZE)).views]
    assert await dashboard.search_neighbors(owner_id, "相邻", found[1]) == (found[0], found[2])
    # 列表里只有它一条，与它不在列表里是两回事
    assert await dashboard.search_neighbors(owner_id, "相邻3", items[3].id) == (None, None)
    assert await dashboard.search_neighbors(owner_id, "相邻3", items[4].id) is None
    assert await dashboard.search_neighbors(owner_id, "", items[3].id) is None


# ---------------------------------------------------------------- 批量


async def test_bulk_states_apply_to_matching_beyond_the_limit(
    session_factory, owner_id, make_user, monkeypatch
) -> None:
    monkeypatch.setattr(bulk_service, "MAX_BULK_ITEMS", 2)
    monkeypatch.setattr(bulk_service, "BULK_STATE_CHUNK_SIZE", 2)
    now, stranger = now_millis(), (await make_user()).id
    until = now + MILLIS_PER_DAY
    ids = await _add(session_factory, *(_item(f"批量{index}", owner_id, now) for index in range(5)))
    (foreign,) = await _add(session_factory, _item("别人的", stranger, now))
    service = BulkService(session_factory, TZ)
    everything = BulkCriteria(ListScope.ITEMS)
    for change, field, expected in (
        (BulkStateChange(BulkAction.STAR), "is_starred", True),
        (BulkStateChange(BulkAction.UNSTAR), "is_starred", False),
        (BulkStateChange(BulkAction.SNOOZE, until), "snoozed_until", until),
        (BulkStateChange(BulkAction.SNOOZE), "snoozed_until", None),
    ):
        assert await service.change_state_of_matching(owner_id, change, everything) == len(ids)
        rows = [await _get(session_factory, item_id) for item_id in ids]
        assert {getattr(row, field) for row in rows} == {expected}, change
        assert {row.gmt_modified for row in rows} == {now}
    await service.change_state_of_matching(owner_id, BulkStateChange(BulkAction.READ), everything)
    assert all([(await _get(session_factory, item_id)).read_at for item_id in ids])
    await service.change_state_of_matching(owner_id, BulkStateChange(BulkAction.UNREAD), everything)
    assert not any([(await _get(session_factory, item_id)).read_at for item_id in ids])

    with pytest.raises(ItemNotFoundError):
        await service.change_state_of_ids(owner_id, BulkStateChange(BulkAction.STAR), [ids[0], foreign])
    with pytest.raises(InvalidInputError):
        await service.change_state_of_ids(owner_id, BulkStateChange(BulkAction.RELEVANT), ids[:1])
    assert not (await _get(session_factory, ids[0])).is_starred
    other = await _get(session_factory, foreign)
    assert (other.read_at, other.is_starred, other.snoozed_until) == (None, False, None)


async def test_bulk_selects_exactly_what_the_page_lists(session_factory, owner_id: int) -> None:
    now = now_millis()
    listed, snoozed, resurfaced = await _add(
        session_factory,
        _item("在列表里", owner_id, now),
        _item("延后中", owner_id, now, snoozed_until=now + MILLIS_PER_DAY, is_starred=True),
        _item("到点", owner_id, now, snoozed_until=now - 1),
    )
    service = BulkService(session_factory, TZ)
    expected = {
        ListScope.INBOX: {listed, resurfaced},
        ListScope.TODAY: {listed, resurfaced},
        ListScope.STARRED: {snoozed},
        ListScope.SNOOZED: {snoozed},
        ListScope.ITEMS: {listed, snoozed, resurfaced},
        ListScope.ARCHIVE: set(),
    }
    assert set(expected) == set(ListScope)
    for scope, ids in expected.items():
        await service.change_state_of_matching(owner_id, BulkStateChange(BulkAction.READ), BulkCriteria(scope))
        read = {item_id for item_id in (listed, snoozed, resurfaced) if (await _get(session_factory, item_id)).read_at}
        assert read == ids, scope
        await service.change_state_of_ids(owner_id, BulkStateChange(BulkAction.UNREAD), [listed, snoozed, resurfaced])


async def test_bulk_undo_restores_the_snooze(session_factory, owner_id: int) -> None:
    now = now_millis()
    until = now + MILLIS_PER_DAY
    snoozed, plain, resnoozed = await _add(
        session_factory,
        _item("延后中", owner_id, now, status=ItemStatus.CONFIRMED, snoozed_until=until),
        _item("没延后", owner_id, now),
        _item("忽略后又恢复并延后", owner_id, now, snoozed_until=until),
    )
    service = BulkService(session_factory, TZ)
    batch = await service.apply_to_ids(owner_id, FeedbackVerdict.RELEVANT, [snoozed, plain, resnoozed])
    assert batch.changed_count == 3
    assert (await _get(session_factory, snoozed)).snoozed_until is None
    # 批量之后又改到别的时间：不算改动内容，撤销时状态恢复，但保留后来选的时间
    later = until + MILLIS_PER_DAY
    await ItemStateService(session_factory).snooze(owner_id, resnoozed, later)
    assert (await service.undo(owner_id, batch.batch_id)).restored_count == 3
    rows = [await _get(session_factory, item_id) for item_id in (snoozed, plain, resnoozed)]
    assert [(row.status, row.snoozed_until) for row in rows] == [
        (ItemStatus.CONFIRMED, until),
        (ItemStatus.PENDING, None),
        (ItemStatus.PENDING, later),
    ]


# ---------------------------------------------------------------- 手动事务


async def test_manual_items_stay_out_of_message_rules(session_factory, owner_id: int) -> None:
    now = now_millis()
    past = now - MILLIS_PER_HOUR
    manual = dict(group_id=None, origin=ItemOrigin.MANUAL, fingerprint="", status=ItemStatus.CONFIRMED, read_at=now)
    upcoming, passed, from_group = await _add(
        session_factory,
        _item("手动新建", owner_id, now, **manual, start_at=now + MILLIS_PER_DAY),
        _item("手动已过去", owner_id, now, **manual, start_at=past),
        _item("群里来的", owner_id, now, start_at=past),
    )
    async with session_factory() as session:
        assert await item_dao.expire_due(session, owner_id, now) == 2
        await session.commit()
        # 到期照常归档，但手动新建的不算「没处理过」，不进已逾期
        overdue = await item_dao.list_recent_expired_unhandled(session, owner_id, now - MILLIS_PER_DAY, PAGE_SIZE)
        assert [item.id for item in overdue] == [from_group]
        # 后来的群消息不会并进手动新建的事务
        candidates = await item_dao.list_merge_candidates(session, owner_id, now - MILLIS_PER_DAY)
        assert upcoming not in [item.id for item in candidates] and passed not in [item.id for item in candidates]
        assert await item_dao.count_by_group(session, owner_id) == {GROUP_ID: 1}
