"""看板 v2 新路由端到端：默认首页、列表页两种阅读窗格、筛选、已逾期、选中、跳转白名单、搜索、外观、群统计、改期。"""

import asyncio
from datetime import timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest
from sqlalchemy import select

from note_cue.api import settings_routes
from note_cue.api.app import create_app
from note_cue.api.security import CooldownLimiter
from note_cue.app_context import build_context
from note_cue.clock import from_local, now_millis, to_local
from note_cue.consts.group_consts import GroupTier
from note_cue.consts.item_consts import STUDY_ORIGINS, FeedbackVerdict, ItemOrigin, ItemStatus, UpsertChange, Urgency
from note_cue.consts.setting_consts import UserSettingKey
from note_cue.consts.time_consts import MILLIS_PER_DAY, MILLIS_PER_HOUR
from note_cue.consts.web_consts import (
    ACTIVITY_BAR_LEVELS,
    MAX_SEARCH_LENGTH,
    RETURN_PATHS,
    AgendaBucket,
    HomePage,
    ListScope,
    ReadingPane,
    ReturnTo,
)
from note_cue.dao import item_dao
from note_cue.dao.database import create_engine, create_session_factory
from note_cue.model.orm import Feedback, GroupInfo, NoticeItem, RawMessage, UserSetting
from note_cue.service.agenda import local_midnight
from note_cue.service.dashboard_service import DashboardService
from note_cue.service.item_service import ItemService
from note_cue.service.user_settings_service import UiPreferences
from note_cue.tools import seed_demo
from tests.fakes import ScriptedCompleter
from tests.test_item_service import _candidate, _outcome, _when
from tests.test_list_feedback_review import seed_owner_raw
from tests.test_web import _csrf, _login, _settings, make_owner

PROJECT_ROOT = Path(__file__).resolve().parents[1]
TZ = ZoneInfo("Asia/Shanghai")
CLASS_GROUP = 900000021
NOTICE_GROUP = 900000022
MUTED_GROUP = 900000023
SENDER = 800000031
LIST_PATHS = ("/today", "/inbox", "/starred", "/snoozed", "/items", "/archive")
XSS_TITLE = "满_减 100% 优惠 <script>x</script>"


class Titles:
    """夹具里各条事务的标题（彼此不互为子串）。"""

    PENDING_IMMEDIATE = "收件箱待确认事务"
    CONFIRMED = "已确认事务"
    PENDING_UNDATED = "摘要级无日期"
    OVERDUE = "逾期未处理"
    EXPIRED_HANDLED = "过期已反馈"
    EXPIRED_OLD = "过期很久"
    IGNORED = "已忽略事务"
    DECOY = "满x减 1000 优惠"


def _local_day_start(offset_days: int, now: int, tz) -> int:
    day = to_local(now, tz).date() + timedelta(days=offset_days)
    return from_local(local_midnight(day, tz), tz)


@pytest.fixture
async def board(tmp_path: Path, database_url: str, session_factory, monkeypatch: pytest.MonkeyPatch):
    for name in ("test_mail_limiter", "test_bark_limiter", "test_llm_limiter"):
        monkeypatch.setattr(settings_routes, name, CooldownLimiter(60))
    settings = _settings(tmp_path, database_url=database_url)
    owner_id = (await make_owner(session_factory, settings)).id
    context = build_context(settings, completer=ScriptedCompleter(["{}"]), notifiers=[], operator_id=owner_id)
    now = now_millis()
    tz = context.settings.tz
    specs = {
        Titles.PENDING_IMMEDIATE: (ItemStatus.PENDING, Urgency.IMMEDIATE, now + 3 * MILLIS_PER_DAY, None),
        Titles.CONFIRMED: (ItemStatus.CONFIRMED, Urgency.DIGEST, now + 2 * MILLIS_PER_DAY, None),
        Titles.PENDING_UNDATED: (ItemStatus.PENDING, Urgency.DIGEST, None, None),
        Titles.OVERDUE: (ItemStatus.EXPIRED, Urgency.BOARD_ONLY, None, now - 2 * MILLIS_PER_DAY),
        Titles.EXPIRED_HANDLED: (ItemStatus.EXPIRED, Urgency.DIGEST, now - MILLIS_PER_DAY, None),
        Titles.EXPIRED_OLD: (ItemStatus.EXPIRED, Urgency.DIGEST, None, now - 9 * MILLIS_PER_DAY),
        Titles.IGNORED: (ItemStatus.IGNORED, Urgency.DIGEST, now + MILLIS_PER_DAY, None),
        XSS_TITLE: (ItemStatus.PENDING, Urgency.DIGEST, now + 4 * MILLIS_PER_DAY, None),
        Titles.DECOY: (ItemStatus.PENDING, Urgency.DIGEST, now + 5 * MILLIS_PER_DAY, None),
    }
    ids: dict[str, int] = {}
    async with context.session_factory() as session:
        for group_id, name, note, tier in (
            (CLASS_GROUP, "虚构一班", "班级群", GroupTier.FULL),
            (NOTICE_GROUP, "虚构通知群", "", GroupTier.NOTICE_ONLY),
            (MUTED_GROUP, "虚构闲聊群", "", GroupTier.IGNORE),
        ):
            session.add(
                GroupInfo(
                    user_id=owner_id,
                    group_id=group_id,
                    name=name,
                    note=note,
                    tier=tier,
                    gmt_create=now,
                    gmt_modified=now,
                )
            )
        # 群消息：班级群今天 3 条、昨天 2 条；通知群 6 天前 1 条；闲聊群 10 天前 5 条（在统计窗口外）
        message_times = [(CLASS_GROUP, now)] * 3
        message_times += [(CLASS_GROUP, _local_day_start(0, now, tz) - MILLIS_PER_HOUR)] * 2
        message_times += [(NOTICE_GROUP, _local_day_start(-6, now, tz) + MILLIS_PER_HOUR)]
        message_times += [(MUTED_GROUP, now - 10 * MILLIS_PER_DAY)] * 5
        for index, (group_id, sent_at) in enumerate(message_times):
            session.add(
                RawMessage(
                    user_id=owner_id,
                    group_id=group_id,
                    message_id=str(index),
                    sender_id=SENDER,
                    sent_at=sent_at,
                    segments=[],
                    plain_text="虚构消息",
                    prefilter_result="candidate",
                    gmt_create=sent_at,
                    gmt_modified=sent_at,
                )
            )
        for index, (title, (status, urgency, start_at, deadline_at)) in enumerate(specs.items()):
            item = NoticeItem(
                user_id=owner_id,
                title=title,
                category="meeting",
                urgency=urgency,
                status=status,
                fingerprint=f"f{index}",
                group_id=CLASS_GROUP if index % 2 == 0 else NOTICE_GROUP,
                start_at=start_at,
                deadline_at=deadline_at,
                gmt_create=now,
                gmt_modified=now,
            )
            session.add(item)
            await session.flush()
            ids[title] = item.id
        session.add(
            Feedback(
                user_id=owner_id,
                item_id=ids[Titles.EXPIRED_HANDLED],
                verdict=FeedbackVerdict.RELEVANT,
                source_text="",
                expected={"is_relevant": True},
                gmt_create=now,
            )
        )
        await session.commit()
    transport = httpx.ASGITransport(app=create_app(context))
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            await _login(client)
            yield client, context, ids
    finally:
        await context.close()


async def _set_pane(context, pane: ReadingPane, home: HomePage = HomePage.TODAY) -> None:
    await context.user_settings.update_ui_preferences(context.operator_id, UiPreferences(pane, home, False))


def _assert_titles(page: str, present: tuple[str, ...], absent: tuple[str, ...], where: object) -> None:
    for title in present:
        assert title in page, (where, title)
    for title in absent:
        assert title not in page, (where, title)


async def test_home_redirects_to_default_home(board) -> None:
    client, context, _ = board
    assert (await client.get("/")).headers["location"] == "/today"
    for home, path in ((HomePage.INBOX, "/inbox"), (HomePage.CALENDAR, "/calendar"), (HomePage.TODAY, "/today")):
        await _set_pane(context, ReadingPane.NONE, home)
        response = await client.get("/")
        assert response.status_code == 303 and response.headers["location"] == path


@pytest.mark.parametrize("pane", list(ReadingPane))
async def test_list_pages_with_either_pane(board, pane: ReadingPane) -> None:
    client, context, _ = board
    await _set_pane(context, pane)
    active = (Titles.PENDING_IMMEDIATE, Titles.CONFIRMED, Titles.PENDING_UNDATED, Titles.DECOY)
    archived = (Titles.EXPIRED_HANDLED, Titles.EXPIRED_OLD, Titles.IGNORED)
    expectations = {
        # 「今天」：全部活跃事务加上已逾期；已反馈或太久以前的过期事务、已忽略的不在
        "/today": ((*active, Titles.OVERDUE), archived),
        # 「收件箱」：只看待确认，已逾期也算
        "/inbox": ((Titles.PENDING_IMMEDIATE, Titles.PENDING_UNDATED, Titles.OVERDUE), (Titles.CONFIRMED, *archived)),
        "/items": ((*active, Titles.OVERDUE, *archived), ()),
        "/archive": ((Titles.OVERDUE, *archived), active),
        "/starred": ((), (*active, *archived, Titles.OVERDUE)),
        "/snoozed": ((), (*active, *archived, Titles.OVERDUE)),
    }
    for path, (present, absent) in expectations.items():
        response = await client.get(path)
        assert response.status_code == 200, (pane, path)
        assert f'data-reading-pane="{pane.value}"' in response.text
        _assert_titles(response.text, present, absent, (pane, path))
        # 标题里的标签被转义
        assert "<script>x</script>" not in response.text
    assert "&lt;script&gt;x&lt;/script&gt;" in (await client.get("/today")).text
    inbox = context.dashboard.agenda(await context.dashboard.snapshot(context.operator_id), ListScope.INBOX)
    assert Titles.CONFIRMED not in {view.item.title for view in inbox.views}
    filtered = (await client.get("/items?status=ignored")).text
    _assert_titles(filtered, (Titles.IGNORED,), (Titles.EXPIRED_HANDLED, Titles.OVERDUE), "/items?status=ignored")
    assert (await client.get("/items?status=bogus")).status_code == 422


async def test_inbox_urgency_filter(board) -> None:
    client, context, _ = board
    for pane in ReadingPane:
        await _set_pane(context, pane)
        page = (await client.get("/inbox?urgency=immediate")).text
        _assert_titles(page, (Titles.PENDING_IMMEDIATE,), (Titles.PENDING_UNDATED, Titles.OVERDUE), pane)
        board_only = (await client.get("/inbox?urgency=board_only")).text
        _assert_titles(board_only, (Titles.OVERDUE,), (Titles.PENDING_IMMEDIATE,), pane)
    assert (await client.get("/inbox?urgency=urgent")).status_code == 422


async def test_overdue_section_and_ignore(board) -> None:
    client, context, ids = board
    dashboard = context.dashboard
    owner_id = context.operator_id
    sections = dashboard.agenda(await dashboard.snapshot(owner_id), ListScope.TODAY).sections
    overdue = next(section for section in sections if section.bucket == AgendaBucket.OVERDUE)
    # 只有「expired、没有反馈、在 7 天内」的那条
    assert [view.item.id for view in overdue.views] == [ids[Titles.OVERDUE]]
    assert all(view.is_overdue and view.item.status == ItemStatus.EXPIRED for view in overdue.views)
    detail = await dashboard.item_detail(owner_id, ids[Titles.OVERDUE])
    assert detail.view.is_overdue and detail.view.bucket == AgendaBucket.OVERDUE
    for title in (Titles.EXPIRED_HANDLED, Titles.EXPIRED_OLD):
        assert not (await dashboard.item_detail(owner_id, ids[title])).view.is_overdue, title

    token = await _csrf(client, "/settings")
    response = await client.post(
        f"/items/{ids[Titles.OVERDUE]}/feedback",
        data={"csrf_token": token, "verdict": "irrelevant", "return_to": "today"},
    )
    assert response.status_code == 303 and response.headers["location"] == "/today"
    assert Titles.OVERDUE not in (await client.get("/today")).text
    assert Titles.OVERDUE not in (await client.get("/inbox")).text
    assert Titles.OVERDUE in (await client.get("/archive")).text
    async with context.session_factory() as session:
        assert (await session.get(NoticeItem, ids[Titles.OVERDUE])).status == ItemStatus.IGNORED


async def test_selected_item_opens_in_the_right_pane(board) -> None:
    client, context, ids = board
    await _set_pane(context, ReadingPane.RIGHT)
    chosen = ids[Titles.CONFIRMED]
    pane_marker = f'data-pane data-live="pane" data-keep-scroll tabindex="-1" data-item="{chosen}"'
    # 没有点名时不自动展开第一条：打开就算读过，不能替用户决定
    assert "没有选中的事务" in (await client.get("/today")).text
    assert pane_marker in (await client.get(f"/today?item={chosen}")).text
    # 不在当前列表里的 id、非法 id（非数字、0、负数、超大）都当作没有选中
    hidden = str(ids[Titles.IGNORED])
    for bad in (hidden, "999999", "0", "abc", "-1", "99999999999999999999", "1e3", " 1"):
        response = await client.get("/today", params={"item": bad})
        assert response.status_code == 200 and "没有选中的事务" in response.text, bad
    # 不分屏时列表页不显示详情
    await _set_pane(context, ReadingPane.NONE)
    response = await client.get(f"/today?item={chosen}")
    assert response.status_code == 200 and 'data-live="pane"' not in response.text


def test_return_paths_cover_every_list_page() -> None:
    assert RETURN_PATHS == {
        ReturnTo.TODAY: "/today",
        ReturnTo.INBOX: "/inbox",
        ReturnTo.STARRED: "/starred",
        ReturnTo.SNOOZED: "/snoozed",
        ReturnTo.ITEMS: "/items",
        ReturnTo.ARCHIVE: "/archive",
        ReturnTo.CALENDAR: "/calendar",
        ReturnTo.SEARCH: "/search",
    }


async def test_feedback_return_to_whitelist(board) -> None:
    client, _, ids = board
    item_id = ids[Titles.PENDING_IMMEDIATE]
    token = await _csrf(client, "/settings")
    for target in ReturnTo:
        response = await client.post(
            f"/items/{item_id}/feedback", data={"csrf_token": token, "verdict": "relevant", "return_to": target.value}
        )
        expected = RETURN_PATHS.get(target, f"/items/{item_id}")
        assert response.status_code == 303 and response.headers["location"] == expected, target
    for bad in ("https://evil.example.com", "//evil.example.com", "/today", "settings"):
        response = await client.post(
            f"/items/{item_id}/feedback", data={"csrf_token": token, "verdict": "relevant", "return_to": bad}
        )
        assert response.status_code == 422, bad


async def test_calendar_feedback_keeps_week(board) -> None:
    client, _, ids = board
    item_id = ids[Titles.PENDING_IMMEDIATE]
    token = await _csrf(client, "/settings")

    async def post(**fields: str) -> httpx.Response:
        data = {"csrf_token": token, "verdict": "relevant", **fields}
        return await client.post(f"/items/{item_id}/feedback", data=data)

    response = await post(return_to="calendar", return_view="agenda", return_date="2027-01-05")
    assert response.status_code == 303 and response.headers["location"] == "/calendar?view=agenda&date=2027-01-05"
    assert (await post(return_to="calendar", return_view="week")).headers["location"] == "/calendar?view=week"
    assert (await post(return_to="calendar", return_date="2026-12-31")).headers[
        "location"
    ] == "/calendar?date=2026-12-31"
    assert (await post(return_to="calendar")).headers["location"] == "/calendar"
    # 只有回日历时才生效
    assert (await post(return_to="today", return_view="week", return_date="2027-01-05")).headers["location"] == "/today"
    for bad in (
        {"return_view": "month"},
        {"return_date": "2027-13-01"},
        {"return_date": "tomorrow"},
        {"return_date": "2027-01-05&x=1"},
        {"return_date": "//evil.example"},
    ):
        assert (await post(return_to="calendar", **bad)).status_code == 422, bad


async def test_search_is_literal_and_escaped(board) -> None:
    client, _, _ = board
    for keyword in ("100%", "满_减", "<script>"):
        response = await client.get("/search", params={"q": keyword})
        assert response.status_code == 200, keyword
        # % 和 _ 不当通配符：不会匹配到「满x减 1000」
        _assert_titles(response.text, ("满_减 100% 优惠",), (Titles.DECOY,), keyword)
        assert "<script>x</script>" not in response.text and "&lt;script&gt;" in response.text
    echo = (await client.get("/search", params={"q": "<b>无结果</b>"})).text
    assert "<b>无结果</b>" not in echo and "&lt;b&gt;无结果&lt;/b&gt;" in echo
    assert (await client.get("/search")).status_code == 200
    assert (await client.get("/search", params={"q": "长" * (MAX_SEARCH_LENGTH + 1)})).status_code == 422
    assert (await client.get("/search", params={"q": "长" * MAX_SEARCH_LENGTH})).status_code == 200


async def test_appearance_preferences(board) -> None:
    client, context, _ = board
    token = await _csrf(client, "/settings?tab=appearance")
    form = {"csrf_token": token, "reading_pane": "right", "default_home": "inbox", "calendar_show_ignored": "on"}
    response = await client.post("/settings/appearance", data=form)
    assert response.headers["location"] == "/settings?tab=appearance&notice=saved"
    preferences = await context.user_settings.get_ui_preferences(context.operator_id)
    assert preferences == UiPreferences(ReadingPane.RIGHT, HomePage.INBOX, True)
    assert (await client.get("/")).headers["location"] == "/inbox"
    assert 'data-reading-pane="right"' in (await client.get("/today")).text
    # 不勾选即关闭
    await client.post("/settings/appearance", data={**form, "calendar_show_ignored": ""})
    assert not (await context.user_settings.get_ui_preferences(context.operator_id)).is_calendar_showing_ignored

    for bad in ({"reading_pane": "grid"}, {"default_home": "/evil"}, {"default_home": "items"}):
        assert (await client.post("/settings/appearance", data={**form, **bad})).status_code == 422, bad
    assert (await client.post("/settings/appearance", data={**form, "csrf_token": "x"})).status_code == 403
    preferences = await context.user_settings.get_ui_preferences(context.operator_id)
    assert preferences == UiPreferences(ReadingPane.RIGHT, HomePage.INBOX, False)


async def test_invalid_stored_preferences_fall_back(board) -> None:
    client, context, _ = board
    now = now_millis()
    async with context.session_factory() as session:
        for key in (UserSettingKey.READING_PANE, UserSettingKey.UI_DEFAULT_HOME):
            session.add(
                UserSetting(user_id=context.operator_id, key=key, value="bogus", gmt_create=now, gmt_modified=now)
            )
        await session.commit()
    assert await context.user_settings.get_ui_preferences(context.operator_id) == UiPreferences()
    assert (await client.get("/")).headers["location"] == "/today"
    for path in (*LIST_PATHS, "/settings?tab=appearance"):
        response = await client.get(path)
        assert response.status_code == 200 and 'data-reading-pane="none"' in response.text, path


async def test_group_activity_stats(board) -> None:
    client, context, ids = board
    rows = {row.group.group_id: row for row in await context.dashboard.list_groups(context.operator_id)}
    class_row, notice_row, muted_row = rows[CLASS_GROUP], rows[NOTICE_GROUP], rows[MUTED_GROUP]
    assert class_row.daily_counts == (0, 0, 0, 0, 0, 2, 3) and class_row.message_total == 5
    assert notice_row.daily_counts == (1, 0, 0, 0, 0, 0, 0) and notice_row.message_total == 1
    # 10 天前的消息不在窗口内
    assert muted_row.daily_counts == (0,) * 7 and muted_row.message_total == 0
    # 全页按最忙的一天（3 条）归一；有消息至少一档
    assert class_row.bar_levels == (0, 0, 0, 0, 0, 7, ACTIVITY_BAR_LEVELS)
    assert notice_row.bar_levels == (3, 0, 0, 0, 0, 0, 0) and muted_row.bar_levels == (0,) * 7
    assert class_row.item_count + notice_row.item_count == len(ids) and muted_row.item_count == 0
    page = await client.get("/groups")
    assert page.status_code == 200 and "虚构一班" in page.text and "bar-h-10" in page.text
    # 群号只显示尾号（表单地址里的群号不是展示内容）
    assert f">{CLASS_GROUP}<" not in page.text and ">*0021<" in page.text


async def test_reschedule_records_previous_time(session_factory) -> None:
    owner_id = await seed_owner_raw(session_factory, 3)
    service = ItemService(session_factory, TZ)
    created = await service.upsert(
        owner_id,
        _candidate("A", raw_ids=[1]),
        _outcome(title="班会：寒假实践分组", start_time=_when(5 * MILLIS_PER_DAY)),
    )
    async with session_factory() as session:
        original = (await session.get(NoticeItem, created.item_id)).start_at
    assert original is not None
    # 只补充地点：不算改期，不写原定时间
    await service.upsert(owner_id, _candidate("B", raw_ids=[2]), _outcome(title="班会：寒假实践分组", location="A301"))
    async with session_factory() as session:
        item = await session.get(NoticeItem, created.item_id)
    assert item.previous_start_at is None and item.reschedule_count == 0
    moved = await service.upsert(
        owner_id,
        _candidate("C", raw_ids=[3]),
        _outcome(title="班会改期", category="schedule_change", start_time=_when(6 * MILLIS_PER_DAY)),
    )
    assert moved.change == UpsertChange.RESCHEDULED and moved.item_id == created.item_id
    async with session_factory() as session:
        item = await session.get(NoticeItem, created.item_id)
    assert item.previous_start_at == original and item.previous_deadline_at is None
    assert item.start_at != original and item.reschedule_count == 1
    assert to_local(item.start_at, TZ).date() - to_local(original, TZ).date() == timedelta(days=1)


async def test_seed_demo_records_which_qq_each_message_came_from(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(PROJECT_ROOT)
    for is_multi_qq in (False, True):
        url = f"sqlite+aiosqlite:///{tmp_path / f'demo-{is_multi_qq}.db'}"
        await seed_demo.seed(url, TZ, is_multi_qq=is_multi_qq)
        engine = create_engine(url)
        try:
            async with create_session_factory(engine)() as session:
                rows = (await session.execute(select(NoticeItem.id, NoticeItem.user_id, NoticeItem.origin))).all()
                item_ids, user_id = [row.id for row in rows if row.origin == ItemOrigin.GROUP], rows[0].user_id
                seqs = await item_dao.map_item_qq_seqs(session, user_id, item_ids)
        finally:
            await engine.dispose()
        # 群消息来的每条事务都有来源 QQ，按 QQ 筛选后不会是空的
        assert len(item_ids) == sum(spec.group is not None for spec in seed_demo.DEMO_ITEMS)
        assert set(seqs) == set(item_ids)
        assert set(seqs.values()) == ({(1,), (2,), (1, 2), (3,)} if is_multi_qq else {(1,)})


async def test_seed_demo_covers_every_bucket_and_refuses_twice(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(PROJECT_ROOT)
    url = f"sqlite+aiosqlite:///{tmp_path / 'demo.db'}"
    tz = TZ
    study_count = sum(spec.item_status is not None for spec in seed_demo.DEMO_TASKS)
    item_count = len(seed_demo.DEMO_ITEMS) + study_count
    assert await seed_demo.seed(url, tz) == item_count
    engine = create_engine(url)
    try:
        session_factory = create_session_factory(engine)
        async with session_factory() as session:
            items = list(await session.scalars(select(NoticeItem)))
            group_count = len(list(await session.scalars(select(GroupInfo.group_id))))
        dashboard = DashboardService(session_factory, tz)
        # 演示数据全部归同一个用户（演示库里的 owner）
        user_ids = {item.user_id for item in items}
        assert len(user_ids) == 1
        snapshot = await dashboard.snapshot(user_ids.pop(), is_hiding_snoozed=True)
        sections = dashboard.agenda(snapshot, ListScope.TODAY).sections
    finally:
        await engine.dispose()
    assert group_count == len(seed_demo.DEMO_GROUPS)
    filled = {section.bucket for section in sections if section.views}
    # 周六、周日运行时没有「本周」可放（后天已经是下周）
    expected = set(AgendaBucket)
    if to_local(now_millis(), tz).weekday() >= seed_demo.SUNDAY_WEEKDAY - 1:
        expected.discard(AgendaBucket.THIS_WEEK)
    assert expected <= filled
    assert {item.status for item in items} == set(ItemStatus)
    assert {item.urgency for item in items} == set(Urgency)
    assert len({item.category for item in items}) == len(seed_demo.ItemCategory)
    assert sum(1 for item in items if item.previous_start_at is not None) >= 2
    # 未读与已读、星标、延后中与到点、手动新建的、学习平台来的都有
    views = [view for section in sections for view in section.views]
    assert {view.is_unread for view in views} == {True, False}
    assert all(view.is_unread for view in views if view.is_resurfaced) and any(view.is_resurfaced for view in views)
    assert any(item.is_starred for item in items)
    assert any(item.snoozed_until is not None and item.snoozed_until > now_millis() for item in items)
    assert len(items) == item_count
    manual = [item for item in items if item.origin == ItemOrigin.MANUAL]
    assert len(manual) == sum(spec.group is None for spec in seed_demo.DEMO_ITEMS) == 1
    assert sum(item.origin in STUDY_ORIGINS for item in items) == study_count
    assert all((item.group_id is None) == (item.origin != ItemOrigin.GROUP) for item in items)
    assert all(item.status == ItemStatus.CONFIRMED and item.read_at is not None for item in manual)
    assert all(str(item.group_id).startswith("9000000") for item in items if item.group_id is not None)

    with pytest.raises(seed_demo.DemoDatabaseNotEmptyError):
        await seed_demo.seed(url, tz)
    monkeypatch.setenv("DATABASE_URL", url)
    # main() 内部用 asyncio.run，放到没有事件循环的线程里跑
    assert await asyncio.to_thread(seed_demo.main) == seed_demo.EXIT_NOT_EMPTY
