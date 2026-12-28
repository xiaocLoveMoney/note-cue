"""消息积累之后页面仍然快：规划器的连接顺序、不做多余的查询，以及优化后的结果与逐一查询时一致。"""

import secrets
import time
from collections.abc import Awaitable, Callable
from datetime import timedelta
from itertools import product
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import func, insert, select, text

from note_cue.clock import from_local, now_millis, to_local
from note_cue.consts.item_consts import ACTIVE_STATUSES, ItemStatus, Urgency
from note_cue.consts.message_consts import PrefilterResult
from note_cue.consts.time_consts import DEFAULT_TIMEZONE, MILLIS_PER_DAY
from note_cue.dao import item_dao, quota_dao, raw_message_dao
from note_cue.dao.database import refresh_statistics
from note_cue.dao.dialect import SQLITE_DIALECT, dialect_name
from note_cue.dao.item_dao import ALL_QQ
from note_cue.model.orm import GroupInfo, ItemSource, NoticeItem, RawMessage, RawMessageQq, UserQq
from note_cue.service import calendar_view_service
from note_cue.service.agenda import local_midnight, week_of
from note_cue.service.calendar_view_service import CalendarViewService
from note_cue.service.dashboard_service import DashboardService, NavCounts, overdue_after
from note_cue.service.pipeline import Pipeline
from tests.conftest import WebEnv
from tests.perf_support import BASE_MILLIS, FIRST_GROUP_ID, SENDER_ID, Workload, recorded_statements, seed_workload

TZ = ZoneInfo(DEFAULT_TIMEZONE)
MESSAGES, ITEMS, GROUPS = 15_000, 750, 40
SMALL_MESSAGES, SMALL_ITEMS, SMALL_GROUPS = 40, 8, 4
MAX_QUERY_SECONDS = 1.0
"""宽松的上限：修好后是毫秒级，留足余量防止 CI 抖动。"""
IDLE_SEQ = 3
"""没有任何消息的 QQ。"""
CHATTY_SEQ = 4
FULL_SCAN_PREFIX = "SCAN"
MESSAGE_ONLY_TABLES = ("raw_message_qq", "item_source")
QQ_ONLY_LOOKUP = "(user_qq_id=?)"
FINGERPRINT_BYTES = 8
PURGE_LIMIT = 500
MAX_DETAIL_QUERIES = 21
"""从日程类列表进详情页的查询条数上限，其中一条是侧边栏的作业待交数。多出来时先看是不是又重复载入或重复计数了。"""
NAV_QUERIES = 3
"""侧边栏导航计数：活跃的一条，已逾期的一条，学习平台的作业待交数一条。"""

Query = Callable[..., Awaitable[object]]


async def _add_idle_qq(session_factory, user_id: int) -> None:
    async with session_factory() as session:
        session.add(UserQq(user_id=user_id, seq=IDLE_SEQ, gmt_create=BASE_MILLIS, gmt_modified=BASE_MILLIS))
        await session.commit()


async def _add_chatty_qq(session_factory, workload: Workload) -> None:
    """收到过很多消息、但没有一条整理成事务的 QQ。"""
    async with session_factory() as session:
        account = UserQq(user_id=workload.user_id, seq=CHATTY_SEQ, gmt_create=BASE_MILLIS, gmt_modified=BASE_MILLIS)
        session.add(account)
        await session.flush()
        sources = set(await session.scalars(select(ItemSource.raw_message_id)))
        rows = [
            {"raw_message_id": message_id, "user_qq_id": account.id}
            for message_id in workload.message_ids
            if message_id not in sources
        ]
        await session.execute(insert(RawMessageQq), rows)
        await session.commit()


async def _timed(session_factory, query: Query) -> tuple[object, float, list[str]]:
    """执行查询，返回 (结果, 秒数, SQLite 的执行计划；别的数据库为空)。"""
    async with session_factory() as session:
        with recorded_statements(session_factory) as statements:
            started = time.perf_counter()
            result = await query(session)
            elapsed = time.perf_counter() - started
        plan: list[str] = []
        if dialect_name(session) == SQLITE_DIALECT:
            connection = await session.connection()
            for sql, parameters in statements:
                rows = await connection.exec_driver_sql(f"EXPLAIN QUERY PLAN {sql}", parameters)
                plan += [row[-1] for row in rows]
    return result, elapsed, plan


def _assert_starts_from_items(plan: list[str]) -> None:
    """没有全表扫描来源表，也没有把某个 QQ 的全部消息都过一遍。"""
    for step in plan:
        is_source_step = any(table in step for table in MESSAGE_ONLY_TABLES)
        assert not (is_source_step and (step.startswith(FULL_SCAN_PREFIX) or QQ_ONLY_LOOKUP in step)), plan


async def _assert_fast_and_correct(session_factory, workload: Workload) -> None:
    pending, elapsed, plan = await _timed(
        session_factory,
        lambda session: item_dao.count_by_qq(session, workload.user_id, statuses=(ItemStatus.PENDING,)),
    )
    assert pending == workload.pending_by_qq()
    assert elapsed < MAX_QUERY_SECONDS
    _assert_starts_from_items(plan)

    seqs, elapsed, plan = await _timed(
        session_factory, lambda session: item_dao.map_item_qq_seqs(session, workload.user_id, workload.item_ids)
    )
    assert seqs == workload.seqs_by_item
    assert elapsed < MAX_QUERY_SECONDS
    _assert_starts_from_items(plan)

    # 一条都没有时要全部找过才知道，最慢
    seqs_with_items, elapsed, plan = await _timed(
        session_factory,
        lambda session: item_dao.list_qq_seqs_with_items(session, workload.user_id, [2, IDLE_SEQ, CHATTY_SEQ]),
    )
    assert seqs_with_items == {2}
    assert elapsed < MAX_QUERY_SECONDS
    _assert_starts_from_items(plan)


async def test_qq_queries_do_not_pair_every_message_with_every_item(session_factory, make_user) -> None:
    user = await make_user()
    workload = await seed_workload(session_factory, user.id, messages=MESSAGES, items=ITEMS, groups=GROUPS)
    await _add_idle_qq(session_factory, user.id)
    await _add_chatty_qq(session_factory, workload)
    # 没有统计信息时
    await _assert_fast_and_correct(session_factory, workload)
    async with session_factory() as session:
        await refresh_statistics(session)
    await _assert_fast_and_correct(session_factory, workload)


async def test_qq_queries_stay_fast_with_outdated_statistics(session_factory, make_user) -> None:
    """统计信息是数据还很少时收集的，之后一天内来了很多消息。"""
    early, busy = await make_user(), await make_user()
    await seed_workload(session_factory, early.id, messages=SMALL_MESSAGES, items=SMALL_ITEMS, groups=SMALL_GROUPS)
    async with session_factory() as session:
        await refresh_statistics(session)
    workload = await seed_workload(session_factory, busy.id, messages=MESSAGES, items=ITEMS, groups=GROUPS)
    await _add_idle_qq(session_factory, busy.id)
    await _add_chatty_qq(session_factory, workload)
    await _assert_fast_and_correct(session_factory, workload)


async def test_refresh_statistics_covers_tables_this_connection_never_read(session_factory, make_user) -> None:
    user = await make_user()
    await seed_workload(session_factory, user.id, messages=SMALL_MESSAGES, items=SMALL_ITEMS, groups=SMALL_GROUPS)
    async with session_factory() as session:
        is_sqlite = dialect_name(session) == SQLITE_DIALECT
        with recorded_statements(session_factory) as statements:
            await refresh_statistics(session)
        assert bool(statements) == is_sqlite
        if is_sqlite:
            analyzed = set(await session.scalars(text("SELECT DISTINCT tbl FROM sqlite_stat1")))
            assert {"raw_message", "raw_message_qq", "item_source", "notice_item"} <= analyzed


async def test_purging_messages_looks_up_sources_by_index(session_factory, make_user) -> None:
    user = await make_user()
    workload = await seed_workload(session_factory, user.id, messages=MESSAGES, items=ITEMS, groups=GROUPS)
    expire_all = workload.message_ids[-1] * MILLIS_PER_DAY + BASE_MILLIS
    async with session_factory() as session:
        assert await quota_dao.delete_expired_messages(session, user.id, expire_all, PURGE_LIMIT) == PURGE_LIMIT
        await session.commit()
        # 仍是事务来源的都留着
        assert await session.scalar(select(func.count()).select_from(RawMessage)) == MESSAGES - PURGE_LIMIT
        assert len(await item_dao.map_item_qq_seqs(session, user.id, workload.item_ids)) == ITEMS
        if dialect_name(session) == SQLITE_DIALECT:
            # 外键级联执行的就是这条语句
            plan = await session.execute(text("EXPLAIN QUERY PLAN DELETE FROM item_source WHERE raw_message_id = 1"))
            assert ["idx_item_source_message" in row[-1] for row in plan] == [True]


# ---------------------------------------------------------------- 不做多余的查询，结果不变


async def test_history_is_only_checked_for_retired_qqs(session_factory, make_user) -> None:
    user, stranger = await make_user(), await make_user()
    workload = await seed_workload(
        session_factory, user.id, messages=SMALL_MESSAGES, items=SMALL_ITEMS, groups=SMALL_GROUPS
    )
    await _add_idle_qq(session_factory, user.id)
    service = DashboardService(session_factory, TZ)
    with recorded_statements(session_factory) as statements:
        counts = await service.count_items_by_qq(user.id)
    assert len(statements) == 1
    assert counts.pending == workload.pending_by_qq() and not counts.retired_with_items
    counts = await service.count_items_by_qq(user.id, [2, IDLE_SEQ])
    assert counts.pending == workload.pending_by_qq() and set(counts.retired_with_items) == {2}
    assert not (await service.count_items_by_qq(stranger.id, [1, 2])).retired_with_items


def _item(user_id: int, title: str, **fields) -> NoticeItem:
    values = dict(
        user_id=user_id,
        title=title,
        category="meeting",
        urgency=Urgency.DIGEST,
        status=ItemStatus.PENDING,
        fingerprint=secrets.token_hex(FINGERPRINT_BYTES),
        group_id=FIRST_GROUP_ID,
        gmt_create=BASE_MILLIS,
        gmt_modified=BASE_MILLIS,
    )
    return NoticeItem(**{**values, **fields})


async def _seed_board(session_factory, user_id: int) -> None:
    """各种状态、紧急度与时间的组合，含已逾期的。"""
    now = now_millis()
    offsets = (-1, 1, 5, 12, 40)
    async with session_factory() as session:
        for status in ItemStatus:
            for urgency in Urgency:
                session.add(_item(user_id, "无时间", status=status, urgency=urgency))
                for offset in offsets:
                    start_at = now + offset * MILLIS_PER_DAY
                    session.add(_item(user_id, f"第{offset}天", status=status, urgency=urgency, start_at=start_at))
        moved = {"start_at": now + 60 * MILLIS_PER_DAY, "previous_start_at": now}
        session.add(_item(user_id, "从本周改走", status=ItemStatus.CONFIRMED, **moved))
        await session.commit()


@pytest.mark.parametrize("urgency", [None, *Urgency])
async def test_snapshot_total_counts_active_and_overdue_items(session_factory, make_user, urgency) -> None:
    user = await make_user()
    await _seed_board(session_factory, user.id)
    service = DashboardService(session_factory, TZ)
    statuses = (ItemStatus.PENDING,)
    snapshot = await service.snapshot(user.id, statuses=statuses, urgency=urgency)
    async with session_factory() as session:
        active = await item_dao.count_active(session, user.id, statuses=statuses, urgency=urgency)
    assert snapshot.total == active + sum(view.is_overdue for view in snapshot.views)


async def _seed_nav_marks(session_factory, user_id: int) -> None:
    """已读、延后与时间的各种组合，每个状态一份。"""
    now = now_millis()
    snoozes = (None, now - MILLIS_PER_DAY, now + MILLIS_PER_DAY)
    reads = (None, now - 2 * MILLIS_PER_DAY, now)
    starts = (None, now - MILLIS_PER_DAY, now, now + 3 * MILLIS_PER_DAY)
    async with session_factory() as session:
        for status, snoozed_until, read_at, start_at in product(ItemStatus, snoozes, reads, starts):
            marks = {"snoozed_until": snoozed_until, "read_at": read_at, "start_at": start_at}
            session.add(_item(user_id, "标记", status=status, **marks))
        await session.commit()


async def test_detail_reuses_counts_of_the_origin_snapshot(web: WebEnv) -> None:
    """从「今天」「收件箱」进详情页时，导航计数取自算上一条 / 下一条时载入的快照，只数一遍。"""
    now = now_millis()
    async with web.context.session_factory() as session:
        items = [_item(web.owner.id, f"详情{index}", start_at=now + index * MILLIS_PER_DAY) for index in (1, 2)]
        session.add_all(items)
        await session.commit()
        item_id = items[0].id
    await web.client.get(f"/items/{item_id}")  # 先标为已读，之后每次打开执行的查询一样多
    for path in (f"/items/{item_id}?from=inbox", f"/items/{item_id}?from=today"):
        with recorded_statements(web.context.session_factory) as statements:
            page = await web.client.get(path)
        assert "data-next-item" in page.text, path
        assert len(statements) <= MAX_DETAIL_QUERIES, (path, len(statements))


async def test_nav_counts_match_item_by_item_rules(session_factory, make_user) -> None:
    """条件聚合数出来的，与逐条按 Python 规则数的一致；快照带的计数也一样。"""
    user, stranger = await make_user(), await make_user()
    await _seed_nav_marks(session_factory, user.id)
    await _seed_nav_marks(session_factory, stranger.id)
    service = DashboardService(session_factory, TZ)
    with recorded_statements(session_factory) as statements:
        counts = await service.nav_counts(user.id)
    assert len(statements) == NAV_QUERIES
    now = now_millis()
    tomorrow = from_local(local_midnight(to_local(now, TZ).date() + timedelta(days=1), TZ), TZ)
    async with session_factory() as session:
        items = list(await session.scalars(select(NoticeItem).where(NoticeItem.user_id == user.id)))
    visible = [item for item in items if item.status in ACTIVE_STATUSES and not item_dao.is_snoozed(item, now)]
    # 没有反馈记录，自动过期、时间在回看窗口内的都算已逾期
    overdue = [
        item
        for item in items
        if item.status == ItemStatus.EXPIRED and item.start_at is not None and item.start_at >= overdue_after(now)
    ]
    due = [item for item in visible if item.start_at is not None and item.start_at < tomorrow]
    inbox = [item for item in visible if item.status == ItemStatus.PENDING] + overdue
    unread = [item for item in inbox if item_dao.is_unread(item, now)]
    assert due and overdue and 0 < len(unread) < len(inbox)
    assert counts == NavCounts(today=len(due) + len(overdue), inbox=len(unread))
    for urgency in (None, Urgency.DIGEST):
        assert (await service.snapshot(user.id, urgency=urgency)).counts == counts


async def test_nav_counts_are_zero_without_items(session_factory, make_user) -> None:
    user = await make_user()
    service = DashboardService(session_factory, TZ)
    assert await service.nav_counts(user.id) == NavCounts(today=0, inbox=0)
    assert (await service.snapshot(user.id)).counts == NavCounts(today=0, inbox=0)


@pytest.mark.parametrize("limit", [1000, 5])
@pytest.mark.parametrize("week_offset", [-1, 0, 2, 3, 4])
@pytest.mark.parametrize("statuses", [ACTIVE_STATUSES, (*ACTIVE_STATUSES, ItemStatus.IGNORED)])
async def test_calendar_split_equals_separate_queries(
    session_factory, make_user, monkeypatch, statuses, week_offset: int, limit: int
) -> None:
    user = await make_user()
    await _seed_board(session_factory, user.id)
    monkeypatch.setattr(calendar_view_service, "MAX_CALENDAR_ITEMS", limit)
    monday = week_of(to_local(now_millis(), TZ).date())[0]

    def millis(weeks: int) -> int:
        return from_local(local_midnight(monday + timedelta(weeks=weeks), TZ), TZ)

    week = (millis(week_offset), millis(week_offset + 1))
    heat = (millis(0), millis(4))
    async with session_factory() as session:
        items, heat_items = await CalendarViewService._load_week_and_heat(
            session, user.id, week, heat, statuses, ALL_QQ
        )
        expected = await item_dao.list_timed_between(session, user.id, *week, statuses, limit)
        expected_heat = await item_dao.list_timed_between(session, user.id, *heat, ACTIVE_STATUSES, limit)
    assert [item.id for item in items] == [item.id for item in expected]
    assert [item.id for item in heat_items] == [item.id for item in expected_heat]


async def test_item_detail_reads_groups_once(session_factory, make_user) -> None:
    user = await make_user()
    async with session_factory() as session:
        for offset, (name, note) in enumerate((("群名", "备注"), ("只有群名", ""), ("", ""))):
            times = {"gmt_create": BASE_MILLIS, "gmt_modified": BASE_MILLIS}
            session.add(
                GroupInfo(user_id=user.id, group_id=FIRST_GROUP_ID + offset, name=name, note=note, tier="full", **times)
            )
        items = [_item(user.id, "详情", group_id=FIRST_GROUP_ID + offset) for offset in range(3)]
        session.add_all(items)
        await session.commit()
    service = DashboardService(session_factory, TZ)
    with recorded_statements(session_factory) as statements:
        detail = await service.item_detail(user.id, items[0].id)
    assert sum("FROM group_info" in sql for sql, _ in statements) == 1
    assert detail.group_names == {FIRST_GROUP_ID: "群名", FIRST_GROUP_ID + 1: "只有群名", FIRST_GROUP_ID + 2: ""}
    assert detail.view.group_label == "备注"
    assert (await service.item_detail(user.id, items[1].id)).view.group_label == "只有群名"
    unnamed = (await service.item_detail(user.id, items[2].id)).view.group_label
    assert unnamed and unnamed not in ("备注", "只有群名")


# ---------------------------------------------------------------- 流水线


def _message(user_id: int, group_id: int, message_id: str, plain_text: str, reply_to: str | None = None) -> RawMessage:
    return RawMessage(
        user_id=user_id,
        group_id=group_id,
        message_id=message_id,
        sender_id=SENDER_ID,
        sent_at=BASE_MILLIS,
        segments=[],
        plain_text=plain_text,
        reply_to_message_id=reply_to,
        prefilter_result=PrefilterResult.DIRECT,
        gmt_create=BASE_MILLIS,
        gmt_modified=BASE_MILLIS,
    )


async def test_idle_round_does_not_load_groups(session_factory, make_user) -> None:
    user = await make_user()
    # 没有消息时用不到后面各环节
    pipeline = Pipeline(session_factory, None, None, None, 0)
    with recorded_statements(session_factory) as statements:
        stats = await pipeline.run_once(user.id)
    assert stats.messages == 0
    assert len(statements) == 1 and "raw_message" in statements[0][0]


async def test_reply_texts_match_one_by_one_lookups(session_factory, make_user) -> None:
    user, stranger = await make_user(), await make_user()
    other_group = FIRST_GROUP_ID + 1
    async with session_factory() as session:
        session.add_all(
            [
                _message(user.id, FIRST_GROUP_ID, "1", "甲群原文"),
                _message(user.id, other_group, "1", "乙群同号"),
                _message(user.id, other_group, "2", "乙群原文"),
                _message(stranger.id, FIRST_GROUP_ID, "3", "别人的"),
            ]
        )
        await session.commit()
        batch = [
            _message(user.id, FIRST_GROUP_ID, "10", "", "1"),
            _message(user.id, other_group, "11", "", "1"),
            _message(user.id, other_group, "12", "", "2"),
            _message(user.id, FIRST_GROUP_ID, "13", "", "3"),
            _message(user.id, FIRST_GROUP_ID, "14", ""),
        ]
        with recorded_statements(session_factory) as statements:
            texts = await Pipeline._load_reply_texts(session, user.id, batch)
            if dialect_name(session) == SQLITE_DIALECT:
                sql, parameters = statements[0]
                connection = await session.connection()
                plan = (await connection.exec_driver_sql(f"EXPLAIN QUERY PLAN {sql}", parameters)).all()
                assert ["group_id=? AND message_id=?" in row[-1] for row in plan] == [True], plan
        assert sum("raw_message" in sql and "EXPLAIN" not in sql for sql, _ in statements) == 1
        # 与逐条查询时一致：同一个 id 以先出现的那条所在的群为准，查不到的为空串
        assert texts == {"1": "甲群原文", "2": "乙群原文", "3": ""}
        assert await raw_message_dao.map_plain_texts(session, user.id, [], []) == {}
