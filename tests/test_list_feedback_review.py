"""评审问题回归：改期对比、排序、截断、反馈一致性、返回列表参数、页码越界、过期扫描、非法选中项、侧栏计数。"""

import asyncio
import re
import secrets
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy import event

from note_cue.api.app import create_app
from note_cue.app_context import build_context
from note_cue.clock import from_local, now_millis, to_local
from note_cue.consts.item_consts import FeedbackVerdict, ItemStatus, UpsertChange, Urgency
from note_cue.consts.time_consts import MILLIS_PER_DAY, MILLIS_PER_HOUR
from note_cue.consts.web_consts import (
    DEFAULT_PAGE_SIZE,
    MAX_SEARCH_LENGTH,
    SESSION_COOKIE_NAME,
    HomePage,
    ItemSortField,
    ReadingPane,
)
from note_cue.dao import feedback_dao, item_dao
from note_cue.dao.item_dao import ItemQuery
from note_cue.model.orm import Feedback, NoticeItem, RawMessage
from note_cue.service import dashboard_service
from note_cue.service.agenda import build_view, detail_week, format_moment, local_midnight
from note_cue.service.errors import ItemNotFoundError
from note_cue.service.item_service import ItemService
from note_cue.service.user_settings_service import UiPreferences
from tests.test_item_service import TZ, _candidate, _outcome, _when
from tests.test_web import _csrf, _login, _settings, ensure_owner

GROUP_ID = 900000041
FINGERPRINT_BYTES = 8
CONCURRENT_PAIRS = 10
REPEAT_TIMES = 3
AGENDA_LIMIT = 3
CONFIRMED_EXPIRED_TEXT = "已确认相关"


def _item(title: str, now: int, **fields) -> NoticeItem:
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
    return NoticeItem(title=title, **{**values, **fields})


@pytest.fixture
async def web(tmp_path: Path, database_url: str, session_factory):
    settings = _settings(tmp_path, database_url=database_url)
    owner_id = await ensure_owner(session_factory, settings)
    context = build_context(settings, completer=None, notifiers=[], operator_id=owner_id)
    transport = httpx.ASGITransport(app=create_app(context))
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            await _login(client)
            yield client, context
    finally:
        await context.close()


async def seed_owner_raw(session_factory, count: int) -> int:
    """在 owner 名下插入 id 为 1..count 的原始消息（``_candidate`` 默认的群与发送者），返回 owner 的 id。"""
    owner_id = await ensure_owner(session_factory)
    now = now_millis()
    async with session_factory() as session:
        for raw_id in range(1, count + 1):
            session.add(
                RawMessage(
                    id=raw_id,
                    user_id=owner_id,
                    group_id=1,
                    message_id=str(raw_id),
                    sender_id=2,
                    sent_at=now,
                    segments=[],
                    plain_text="x",
                    prefilter_result="direct",
                    gmt_create=now,
                    gmt_modified=now,
                )
            )
        await session.commit()
    return owner_id


async def _add(context, *items: NoticeItem) -> list[int]:
    """把事务记到 owner 名下。"""
    for item in items:
        item.user_id = context.operator_id
    async with context.session_factory() as session:
        session.add_all(items)
        await session.commit()
        return [item.id for item in items]


# ---- C-1 改期只记录真正变了的字段 ----


async def test_reschedule_only_records_changed_field(session_factory) -> None:
    owner_id = await seed_owner_raw(session_factory, 2)
    service = ItemService(session_factory, TZ)
    start, deadline, new_deadline = _when(5 * MILLIS_PER_DAY), _when(6 * MILLIS_PER_DAY), _when(7 * MILLIS_PER_DAY)
    created = await service.upsert(
        owner_id,
        _candidate("A", raw_ids=[1]),
        _outcome(title="班会：寒假实践分组", start_time=start, deadline=deadline),
    )
    moved = await service.upsert(
        owner_id,
        _candidate("B", raw_ids=[2]),
        _outcome(title="班会改期", category="schedule_change", start_time=start, deadline=new_deadline),
    )
    assert moved.change == UpsertChange.RESCHEDULED and moved.item_id == created.item_id
    async with session_factory() as session:
        item = await session.get(NoticeItem, created.item_id)
    # 开始时间没变：不写原定开始时间；截止变了：写原定截止
    assert item.previous_start_at is None
    assert item.previous_deadline_at is not None and item.previous_deadline_at != item.deadline_at


async def test_reschedule_compare_skips_unchanged_field(web) -> None:
    client, context = web
    now = now_millis()
    start, deadline = now + 3 * MILLIS_PER_DAY, now + 5 * MILLIS_PER_DAY
    # 旧数据：两个原定时间都写了，但开始时间其实没变
    (item_id,) = await _add(
        context,
        _item(
            "只改截止",
            now,
            start_at=start,
            deadline_at=deadline,
            previous_start_at=start,
            previous_deadline_at=deadline - MILLIS_PER_DAY,
            reschedule_count=1,
        ),
    )
    page = (await client.get(f"/items/{item_id}")).text
    compare = re.search(r'<span class="reschedule-compare numeric">(.*?)</span>\s*</span>', page, re.S)
    assert compare, page
    struck = re.findall(r"<s>([^<]*)</s>", compare.group(1))
    # 只有截止一组对比；开始时间两边相同，不渲染
    assert struck == [format_moment(deadline - MILLIS_PER_DAY, now, TZ)]


def test_detail_week_marks_only_changed_previous_day() -> None:
    now = now_millis()
    # 开始时间已过（今天早些时候），锚点落在截止；开始时间没改过，只改了截止
    start, deadline = now - MILLIS_PER_HOUR, now + 2 * MILLIS_PER_DAY
    item = _item(
        "只改截止",
        now,
        start_at=start,
        deadline_at=deadline,
        previous_start_at=start,
        previous_deadline_at=deadline - MILLIS_PER_DAY,
    )
    week = detail_week(build_view(item, now, TZ, {}), now, TZ)
    marked = {cell.day for cell in week if cell.is_previous}
    assert to_local(start, TZ).date() not in marked
    expected = {to_local(deadline - MILLIS_PER_DAY, TZ).date()} & {cell.day for cell in week}
    assert marked == expected


# ---- C-2 按开始 / 截止时间排序时，无时间的排最后 ----


@pytest.mark.parametrize(
    ("sort", "field"), [(ItemSortField.START, "start_at"), (ItemSortField.DEADLINE, "deadline_at")]
)
async def test_sort_by_time_puts_untimed_last(session_factory, sort: ItemSortField, field: str) -> None:
    now = now_millis()
    owner_id = await ensure_owner(session_factory)
    async with session_factory() as session:
        session.add_all(
            [
                _item("无时间甲", now, user_id=owner_id),
                _item("后", now, **{field: now + 2 * MILLIS_PER_DAY}, user_id=owner_id),
                _item("无时间乙", now, user_id=owner_id),
                _item("先", now, **{field: now + MILLIS_PER_DAY}, user_id=owner_id),
            ]
        )
        await session.commit()
        items, total = await item_dao.list_page(session, owner_id, ItemQuery((), sort, 1, DEFAULT_PAGE_SIZE))
    assert total == 4
    assert [item.title for item in items] == ["先", "后", "无时间乙", "无时间甲"]


# ---- C-4 / C-5 / C-9 反馈一致性 ----


async def _feedback_rows(session_factory, item_id: int) -> list[Feedback]:
    owner_id = await ensure_owner(session_factory)
    async with session_factory() as session:
        return await feedback_dao.list_for_item(session, owner_id, item_id)


async def test_concurrent_feedback_matches_last_write(web) -> None:
    _, context = web
    now = now_millis()
    (item_id,) = await _add(context, _item("并发反馈", now, start_at=now + MILLIS_PER_DAY))
    verdicts = [FeedbackVerdict.RELEVANT, FeedbackVerdict.IRRELEVANT] * CONCURRENT_PAIRS
    await asyncio.gather(*(context.feedback.submit(context.operator_id, item_id, verdict) for verdict in verdicts))
    rows = await _feedback_rows(context.session_factory, item_id)
    async with context.session_factory() as session:
        item = await session.get(NoticeItem, item_id)
    last = rows[-1]
    expected_status = ItemStatus.CONFIRMED if last.verdict == FeedbackVerdict.RELEVANT else ItemStatus.IGNORED
    assert (item.status, item.is_relevant) == (expected_status, last.verdict == FeedbackVerdict.RELEVANT)
    assert last.expected["is_relevant"] == item.is_relevant
    # 相邻两条反馈不会是同一结论（状态没变就不写）
    assert all(earlier.verdict != later.verdict for earlier, later in zip(rows, rows[1:], strict=False))


async def test_repeated_feedback_is_recorded_once(web) -> None:
    _, context = web
    now = now_millis()
    (item_id,) = await _add(context, _item("连点确认", now, start_at=now + MILLIS_PER_DAY))
    for _ in range(REPEAT_TIMES):
        await context.feedback.submit(context.operator_id, item_id, FeedbackVerdict.RELEVANT)
    assert len(await _feedback_rows(context.session_factory, item_id)) == 1
    for _ in range(REPEAT_TIMES):
        await context.feedback.submit(context.operator_id, item_id, FeedbackVerdict.IRRELEVANT)
    rows = await _feedback_rows(context.session_factory, item_id)
    assert [row.verdict for row in rows] == [FeedbackVerdict.RELEVANT, FeedbackVerdict.IRRELEVANT]
    with pytest.raises(ItemNotFoundError):
        await context.feedback.submit(context.operator_id, item_id + 1, FeedbackVerdict.RELEVANT)


async def test_confirm_expired_then_expire_scan_keeps_one_feedback(web) -> None:
    _, context = web
    now = now_millis()
    expired, to_ignore = await _add(
        context,
        _item("已过期待确认", now, status=ItemStatus.EXPIRED, deadline_at=now - MILLIS_PER_DAY),
        _item("已过期待忽略", now, status=ItemStatus.EXPIRED, deadline_at=now - MILLIS_PER_DAY),
    )
    await context.feedback.submit(context.operator_id, expired, FeedbackVerdict.RELEVANT)
    await context.items.expire_items(context.operator_id)
    await context.feedback.submit(context.operator_id, expired, FeedbackVerdict.RELEVANT)
    async with context.session_factory() as session:
        item = await session.get(NoticeItem, expired)
    # 确认已过期事务：记一条相关反馈，状态保持已过期，扫描后也不翻转
    assert (item.status, item.is_relevant) == (ItemStatus.EXPIRED, True)
    rows = await _feedback_rows(context.session_factory, expired)
    assert [row.verdict for row in rows] == [FeedbackVerdict.RELEVANT]
    # 忽略已过期事务保持原样：状态变为已忽略
    await context.feedback.submit(context.operator_id, to_ignore, FeedbackVerdict.IRRELEVANT)
    async with context.session_factory() as session:
        assert (await session.get(NoticeItem, to_ignore)).status == ItemStatus.IGNORED


async def test_expire_scan_only_touches_active_items(web) -> None:
    _, context = web
    now = now_millis()
    past = now - MILLIS_PER_HOUR
    confirmed, ignored, future = await _add(
        context,
        _item("已确认已过去", now, status=ItemStatus.CONFIRMED, start_at=past),
        _item("已忽略已过去", now, status=ItemStatus.IGNORED, start_at=past),
        _item("还没到", now, start_at=now + MILLIS_PER_DAY, deadline_at=past),
    )
    assert await context.items.expire_items(context.operator_id) == 1
    async with context.session_factory() as session:
        statuses = [(await session.get(NoticeItem, item_id)).status for item_id in (confirmed, ignored, future)]
    assert statuses == [ItemStatus.EXPIRED, ItemStatus.IGNORED, ItemStatus.PENDING]


def _feedback_forms(page: str, item_id: int) -> set[str]:
    """页面上能对该事务做的一键反馈的结论（不含纠正）：详情里的表单，或列表行上带 formaction 的按钮。"""
    forms = re.findall(rf'<form method="post" action="/items/{item_id}/feedback".*?</form>', page, re.S)
    verdicts = {verdict for form in forms for verdict in re.findall(r'name="verdict" value="(\w+)"', form)}
    buttons = re.findall(rf'formaction="/items/{item_id}/feedback" name="verdict" value="(\w+)"', page)
    return (verdicts | set(buttons)) - {FeedbackVerdict.CORRECTED.value}


@pytest.mark.parametrize("pane", list(ReadingPane))
async def test_handled_items_hide_redundant_buttons(web, pane: ReadingPane) -> None:
    client, context = web
    await context.user_settings.update_ui_preferences(context.operator_id, UiPreferences(pane, HomePage.TODAY, False))
    now = now_millis()
    confirmed, ignored, expired = await _add(
        context,
        _item("已确认的", now, status=ItemStatus.CONFIRMED, start_at=now + MILLIS_PER_DAY),
        _item("已忽略的", now, status=ItemStatus.IGNORED, start_at=now + MILLIS_PER_DAY),
        _item("已过期确认", now, status=ItemStatus.EXPIRED, deadline_at=now - MILLIS_PER_DAY),
    )
    await context.feedback.submit(context.operator_id, expired, FeedbackVerdict.RELEVANT)
    detail = (await client.get(f"/items/{confirmed}")).text
    assert _feedback_forms(detail, confirmed) == {FeedbackVerdict.IRRELEVANT.value}
    assert _feedback_forms((await client.get(f"/items/{ignored}")).text, ignored) == {FeedbackVerdict.RELEVANT.value}
    expired_detail = (await client.get(f"/items/{expired}")).text
    assert _feedback_forms(expired_detail, expired) == {FeedbackVerdict.IRRELEVANT.value}
    assert CONFIRMED_EXPIRED_TEXT in expired_detail and "已过期" in expired_detail
    archive = (await client.get(f"/archive?item={expired}")).text
    assert CONFIRMED_EXPIRED_TEXT in archive
    assert _feedback_forms(archive, expired) <= {FeedbackVerdict.IRRELEVANT.value}


# ---- C-3 活跃事务超过上限时按紧迫度截断；P-2 侧栏计数用 COUNT ----


def _nav_count(page: str, path: str) -> int:
    match = re.search(rf'href="{path}"[^>]*>.*?(?:nav-count numeric">(\d+)<|</a>)', page, re.S)
    assert match, path
    return int(match.group(1) or 0)


@pytest.mark.parametrize("pane", list(ReadingPane))
async def test_truncated_agenda_keeps_most_urgent(web, monkeypatch: pytest.MonkeyPatch, pane: ReadingPane) -> None:
    client, context = web
    monkeypatch.setattr(dashboard_service, "MAX_AGENDA_ITEMS", AGENDA_LIMIT)
    await context.user_settings.update_ui_preferences(context.operator_id, UiPreferences(pane, HomePage.TODAY, False))
    now = now_millis()
    midnight = from_local(local_midnight(to_local(now, TZ).date() + timedelta(days=1), TZ), TZ)
    # 最早创建（id 最小）的那条最紧迫：今天稍后开始；其余在之后几天或没有时间
    items = [_item("最紧迫的事", now, start_at=now + (midnight - now) // 2)]
    items += [_item(f"之后第{offset}天", now, start_at=now + offset * MILLIS_PER_DAY) for offset in range(2, 6)]
    items += [_item(f"无时间{index}", now) for index in range(2)]
    await _add(context, *items)
    total = len(items)
    today = (await client.get("/today")).text
    assert "最紧迫的事" in today and "之后第2天" in today
    assert f"仅显示最紧迫的前 {AGENDA_LIMIT} 条" in today
    assert _nav_count(today, "/today") == 1 and _nav_count(today, "/inbox") == total
    inbox = (await client.get("/inbox")).text
    assert f"仅显示最紧迫的前 {AGENDA_LIMIT} 条" in inbox and "最紧迫的事" in inbox
    assert f"<span data-live-total>{total}</span> 件待确认" in inbox
    # 不触顶时没有提示
    monkeypatch.setattr(dashboard_service, "MAX_AGENDA_ITEMS", total)
    assert "仅显示最紧迫" not in (await client.get("/today")).text


async def test_pages_without_lists_skip_item_queries(web) -> None:
    client, context = web
    now = now_millis()
    await _add(context, _item("待确认", now, start_at=now + MILLIS_PER_DAY), _item("无时间", now))
    statements: list[str] = []

    def record(conn, cursor, statement, parameters, execution_context, executemany) -> None:
        statements.append(statement)

    event.listen(context.engine.sync_engine, "before_cursor_execute", record)
    try:
        for path in ("/settings", "/search", "/groups", "/qq"):
            statements.clear()
            page = (await client.get(path)).text
            # 侧栏计数照常显示，但只用 COUNT，不载入整行事务
            assert _nav_count(page, "/inbox") == 2, path
            assert not [sql for sql in statements if "notice_item.source_text" in sql], path
    finally:
        event.remove(context.engine.sync_engine, "before_cursor_execute", record)


# ---- C-6 反馈后回到列表保留白名单内的查询参数；C-7 页码越界 ----

ROW_FORM_ID = "row-form"
HIDDEN_FIELD_PATTERN = re.compile(r'<input type="hidden" name="(return_\w+)" value="([^"]*)">')


def _return_fields(page: str, item_id: int) -> dict[str, str]:
    """列表行上的反馈按钮提交时带的去向字段：各行共用页面上唯一的行表单。``return_notice`` 只管提示，另有用例。"""
    assert f'form="{ROW_FORM_ID}" formaction="/items/{item_id}/feedback"' in page, item_id
    form = re.search(rf'<form [^>]*id="{ROW_FORM_ID}".*?</form>', page, re.S)
    assert form, item_id
    fields = dict(HIDDEN_FIELD_PATTERN.findall(form.group(0)))
    assert fields.pop("return_notice") == "true"
    return fields


async def _post_feedback(client: httpx.AsyncClient, item_id: int, fields: dict[str, str]) -> httpx.Response:
    token = await _csrf(client, "/settings")
    data = {"csrf_token": token, "verdict": FeedbackVerdict.RELEVANT.value, **fields}
    return await client.post(f"/items/{item_id}/feedback", data=data)


@pytest.mark.parametrize("pane", list(ReadingPane))
async def test_feedback_returns_to_filtered_list(web, pane: ReadingPane) -> None:
    client, context = web
    await context.user_settings.update_ui_preferences(context.operator_id, UiPreferences(pane, HomePage.TODAY, False))
    now = now_millis()
    items = [
        _item(f"待确认{index}", now, urgency=Urgency.IMMEDIATE, start_at=now + (index + 1) * MILLIS_PER_DAY)
        for index in range(DEFAULT_PAGE_SIZE + 2)
    ]
    ids = await _add(context, *items)
    on_second_page = ids[DEFAULT_PAGE_SIZE]
    page = (await client.get(f"/items?status=pending&sort=start&page=2&item={on_second_page}")).text
    fields = _return_fields(page, on_second_page)
    expected = {"return_to": "items", "return_status": "pending", "return_sort": "start", "return_page": "2"}
    if pane == ReadingPane.RIGHT:
        expected["return_item"] = str(on_second_page)
    assert fields == expected
    response = await _post_feedback(client, on_second_page, fields)
    query = "status=pending&sort=start&page=2" + (f"&item={on_second_page}" if pane == ReadingPane.RIGHT else "")
    assert response.status_code == 303 and response.headers["location"] == f"/items?{query}"
    inbox_fields = _return_fields((await client.get("/inbox?urgency=immediate")).text, ids[0])
    assert inbox_fields["return_urgency"] == "immediate"
    response = await _post_feedback(client, ids[0], inbox_fields)
    assert response.headers["location"].startswith("/inbox?urgency=immediate")


async def test_return_fields_are_whitelisted_and_validated(web) -> None:
    client, context = web
    now = now_millis()
    (item_id,) = await _add(context, _item("待确认", now, start_at=now + MILLIS_PER_DAY))
    # 搜索页的行回到搜索结果，带着搜索词与页码；提交后由服务端重新编码拼接
    search = (await client.get("/search?q=待确认&page=1")).text
    assert _return_fields(search, item_id) == {"return_to": "search", "return_q": "待确认", "return_page": "1"}
    response = await _post_feedback(
        client, item_id, {"return_to": "search", "return_q": "a&page=9", "return_page": "2"}
    )
    assert response.headers["location"] == "/search?q=a%26page%3D9&page=2"
    # 不属于该去向的参数忽略
    response = await _post_feedback(client, item_id, {"return_to": "today", "return_status": "pending"})
    assert response.headers["location"] == "/today"
    response = await _post_feedback(client, item_id, {"return_to": "detail", "return_page": "3", "return_item": "5"})
    assert response.headers["location"] == f"/items/{item_id}"
    for bad in (
        {"return_q": "长" * (MAX_SEARCH_LENGTH + 1)},
        {"return_page": "0"},
        {"return_page": "javascript:x"},
        {"return_status": "bogus"},
        {"return_sort": "id;drop"},
        {"return_urgency": "//evil.example"},
        {"return_item": "-1"},
    ):
        response = await _post_feedback(client, item_id, {"return_to": "items", **bad})
        assert response.status_code == 422, bad


async def test_page_beyond_last_redirects(web) -> None:
    client, context = web
    now = now_millis()
    await _add(context, *[_item(f"已忽略{index}", now, status=ItemStatus.IGNORED) for index in range(3)])
    response = await client.get("/archive?page=50&page_size=2")
    assert response.status_code == 303 and response.headers["location"] == "/archive?page_size=2&page=2"
    assert (await client.get(response.headers["location"])).status_code == 200
    response = await client.get("/items?status=confirmed&page=9")
    assert response.headers["location"] == f"/items?status=confirmed&sort=created&page_size={DEFAULT_PAGE_SIZE}&page=1"


# ---- 会话版本被吊销的 Cookie：外壳按未登录渲染 ----


async def test_revoked_cookie_renders_bare_shell(web, monkeypatch: pytest.MonkeyPatch) -> None:
    client, context = web
    old_cookie = client.cookies[SESSION_COOKIE_NAME]
    token = await _csrf(client, "/settings")
    assert (await client.post("/logout", data={"csrf_token": token})).status_code == 303
    client.cookies.clear()
    client.cookies.set(SESSION_COOKIE_NAME, old_cookie)
    shell_reads: list[str] = []

    async def record_nav_counts(_user_id: int):
        shell_reads.append("nav_counts")

    async def record_ui_preferences(_user_id: int):
        shell_reads.append("ui")

    monkeypatch.setattr(context.dashboard, "nav_counts", record_nav_counts)
    monkeypatch.setattr(context.user_settings, "get_ui_preferences", record_ui_preferences)
    page = await client.get("/login")
    assert page.status_code == 200 and 'class="sidebar"' not in page.text
    assert shell_reads == []


async def test_repeating_same_deadline_is_not_reschedule(session_factory) -> None:
    owner_id = await seed_owner_raw(session_factory, 2)
    service = ItemService(session_factory, TZ)
    start, deadline = _when(5 * MILLIS_PER_DAY), _when(6 * MILLIS_PER_DAY)
    created = await service.upsert(
        owner_id,
        _candidate("A", raw_ids=[1]),
        _outcome(title="班会：寒假实践分组", start_time=start, deadline=deadline),
    )
    # 改期通知只重复了原有截止、没给开始时间：时间并没有变
    repeated = await service.upsert(
        owner_id,
        _candidate("B", raw_ids=[2]),
        _outcome(title="班会改期", category="schedule_change", deadline=deadline),
    )
    assert repeated.item_id == created.item_id and repeated.change == UpsertChange.MERGED
    async with session_factory() as session:
        item = await session.get(NoticeItem, created.item_id)
    assert item.reschedule_count == 0 and item.previous_deadline_at is None and item.start_at is not None
