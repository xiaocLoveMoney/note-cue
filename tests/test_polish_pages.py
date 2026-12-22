"""界面补完：右栏月历翻月、收件箱排序、详情页「本周」「日历」卡片与返回链接。"""

import re
import secrets
from datetime import date
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select

from note_cue.api.app import create_app
from note_cue.app_context import build_context
from note_cue.clock import now_millis, to_local
from note_cue.config import Settings
from note_cue.consts.calendar_view_consts import MAX_CALENDAR_YEAR, MIN_CALENDAR_YEAR
from note_cue.consts.item_consts import CALENDAR_CONFIDENCE_THRESHOLD, FeedbackVerdict, ItemStatus, Urgency
from note_cue.consts.time_consts import MILLIS_PER_DAY, MILLIS_PER_HOUR
from note_cue.consts.web_consts import HomePage, UiLayout
from note_cue.model.orm import GroupInfo, NoticeItem
from note_cue.service.agenda import week_of
from note_cue.service.user_settings_service import UiPreferences
from tests.fakes import ScriptedCompleter
from tests.test_web import _login, ensure_owner

SECRET_BYTES = 24
GROUP_ID = 900000001
CSRF_PATTERN = re.compile(r'name="csrf_token" value="([^"]+)"')
FOCUS_ROW_PATTERN = re.compile(r'<a class="row-title" href="/items/(\d+)[^"]*">')
TRIAGE_ROW_PATTERN = re.compile(r'<a class="triage-row" href="[^"]*item=(\d+)[^"]*"')
HEADING_PATTERN = re.compile(r'<h2 class="agenda-heading">([^<]+)</h2>')
MONTH_TITLE_PATTERN = re.compile(r'id="rail-month-title">([^<]+)</h2>')
BACK_LINK_PATTERN = re.compile(r'<a class="back-link detail-back" href="([^"]*)">.*?</svg>\s*([^<]+?)\s*</a>', re.S)
LOW_CONFIDENCE = CALENDAR_CONFIDENCE_THRESHOLD / 2
HIGH_CONFIDENCE = (CALENDAR_CONFIDENCE_THRESHOLD + 1) / 2
DAYS_AHEAD = 3
MONTHS_PER_YEAR = 12


class Titles:
    """种子事务的标题，测试里按标题取 id。"""

    SOON = "近的会议"
    FAR = "远的考试"
    UNDATED = "没有时间的通知"
    LOW = "置信度低的讲座"
    CONFIRMED = "已确认的答辩"
    IGNORED = "已忽略的广告"


def _item(title: str, now: int, **fields) -> NoticeItem:
    values = dict(
        category="meeting",
        urgency=Urgency.DIGEST,
        status=ItemStatus.PENDING,
        fingerprint=secrets.token_hex(8),
        group_id=GROUP_ID,
        confidence=HIGH_CONFIDENCE,
        gmt_create=now,
        gmt_modified=now,
    )
    return NoticeItem(title=title, **{**values, **fields})


def _seed(now: int) -> list[NoticeItem]:
    """收件箱四条待确认：截止时间与创建时间的先后故意和时间紧迫度的先后不同。"""
    return [
        # 开始最早，但截止最晚、创建最早
        _item(
            Titles.SOON,
            now - 3 * MILLIS_PER_HOUR,
            start_at=now + MILLIS_PER_HOUR,
            deadline_at=now + 30 * MILLIS_PER_DAY,
        ),
        # 开始较晚，截止较早，创建最晚
        _item(
            Titles.FAR,
            now,
            category="exam",
            urgency=Urgency.IMMEDIATE,
            start_at=now + 10 * MILLIS_PER_DAY,
            deadline_at=now + DAYS_AHEAD * MILLIS_PER_DAY,
        ),
        _item(Titles.UNDATED, now - MILLIS_PER_HOUR, category="notice"),
        _item(Titles.LOW, now - 2 * MILLIS_PER_HOUR, confidence=LOW_CONFIDENCE, start_at=now + 2 * MILLIS_PER_DAY),
        _item(Titles.CONFIRMED, now, status=ItemStatus.CONFIRMED, start_at=now + 5 * MILLIS_PER_DAY),
        _item(Titles.IGNORED, now, status=ItemStatus.IGNORED, start_at=now + 5 * MILLIS_PER_DAY),
    ]


async def _client(tmp_path: Path, database_url: str, session_factory, *, with_feed: bool):
    credentials = {
        "dashboard_password": secrets.token_urlsafe(SECRET_BYTES),
        "session_secret": secrets.token_urlsafe(SECRET_BYTES),
    }
    if with_feed:
        credentials["calendar_token"] = secrets.token_urlsafe(SECRET_BYTES)
    settings = Settings(
        _env_file=None,
        database_url=database_url,
        profile_path=tmp_path / "missing-profile.yaml",
        groups_path=tmp_path / "missing-groups.yaml",
        **credentials,
    )
    owner_id = await ensure_owner(session_factory, settings)
    context = build_context(settings, completer=ScriptedCompleter(["{}"]), notifiers=[], operator_id=owner_id)
    now = now_millis()
    items = _seed(now)
    for item in items:
        item.user_id = owner_id
    async with context.session_factory() as session:
        group = GroupInfo(
            user_id=owner_id,
            group_id=GROUP_ID,
            name="虚构群",
            note="班级群",
            tier="full",
            gmt_create=now,
            gmt_modified=now,
        )
        session.add_all([group, *items])
        await session.commit()
    ids = {item.title: item.id for item in items}
    return context, settings, ids, credentials["dashboard_password"]


@pytest.fixture
async def polish(tmp_path: Path, database_url: str, session_factory):
    context, settings, ids, _ = await _client(tmp_path, database_url, session_factory, with_feed=True)
    transport = httpx.ASGITransport(app=create_app(context))
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            await _login(client)
            yield client, context, settings, ids
    finally:
        await context.close()


@pytest.fixture
async def no_feed(tmp_path: Path, database_url: str, session_factory):
    context, _, ids, _ = await _client(tmp_path, database_url, session_factory, with_feed=False)
    transport = httpx.ASGITransport(app=create_app(context))
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            await _login(client)
            yield client, ids
    finally:
        await context.close()


async def _use_layout(context, layout: UiLayout) -> None:
    await context.user_settings.update_ui_preferences(context.operator_id, UiPreferences(layout, HomePage.TODAY))


def _month_key(day: date) -> str:
    return f"{day.year:04d}-{day.month:02d}"


def _shift_month(day: date, months: int) -> date:
    index = day.year * MONTHS_PER_YEAR + day.month - 1 + months
    return date(index // MONTHS_PER_YEAR, index % MONTHS_PER_YEAR + 1, 1)


# ---------------- 1. 右栏月历翻月 ----------------


async def test_rail_month_defaults_to_current_with_navigation(polish) -> None:
    client, _, settings, _ = polish
    today = to_local(now_millis(), settings.tz).date()
    page = (await client.get("/today")).text
    assert MONTH_TITLE_PATTERN.search(page).group(1) == f"{today.year}年{today.month}月"
    assert f'href="/today?month={_month_key(_shift_month(today, -1))}"' in page
    assert f'href="/today?month={_month_key(_shift_month(today, 1))}"' in page
    # 已经是本月：不给「回到本月」
    assert "回到本月" not in page
    # 日期可点，跳到日历页那一天
    assert f'href="/calendar?date={today.isoformat()}"' in page.split('class="mini-month"', 1)[1]


async def test_rail_month_param_keeps_other_query(polish) -> None:
    client, _, settings, _ = polish
    today = to_local(now_millis(), settings.tz).date()
    target = _shift_month(today, 2)
    page = (await client.get("/inbox", params={"urgency": "immediate", "month": _month_key(target)})).text
    assert MONTH_TITLE_PATTERN.search(page).group(1) == f"{target.year}年{target.month}月"
    assert '<td class="mini-day" aria-current="date">' not in page
    back = re.search(r'<a class="rail-month-today[^"]*" href="([^"]+)"', page).group(1)
    assert back == "/inbox?urgency=immediate"
    following = _month_key(_shift_month(target, 1))
    assert f'href="/inbox?urgency=immediate&amp;month={following}"' in page
    first_day = target.replace(day=1).isoformat()
    assert f'href="/calendar?date={first_day}"' in page


@pytest.mark.parametrize(
    "raw",
    [
        "2027-13",
        "2027-00",
        "27-01",
        "2027-1",
        "abcd-ef",
        f"{MIN_CALENDAR_YEAR - 1}-12",
        f"{MAX_CALENDAR_YEAR + 1}-01",
        "x" * 300,
    ],
)
async def test_rail_month_invalid_falls_back_to_current(polish, raw: str) -> None:
    client, _, settings, _ = polish
    today = to_local(now_millis(), settings.tz).date()
    response = await client.get("/today", params={"month": raw})
    assert response.status_code == 200
    assert MONTH_TITLE_PATTERN.search(response.text).group(1) == f"{today.year}年{today.month}月"


async def test_rail_month_edges_hide_out_of_range_arrows(polish) -> None:
    client, _, _, _ = polish
    first = (await client.get("/today", params={"month": f"{MIN_CALENDAR_YEAR}-01"})).text
    assert f"month={MIN_CALENDAR_YEAR - 1}-12" not in first and f"month={MIN_CALENDAR_YEAR}-02" in first
    last = (await client.get("/today", params={"month": f"{MAX_CALENDAR_YEAR}-12"})).text
    assert f"month={MAX_CALENDAR_YEAR + 1}-01" not in last and f"month={MAX_CALENDAR_YEAR}-11" in last


# ---------------- 2. 收件箱排序 ----------------


def _focus_order(page: str) -> list[int]:
    return [int(value) for value in FOCUS_ROW_PATTERN.findall(page)]


def _triage_order(page: str) -> list[int]:
    return [int(value) for value in TRIAGE_ROW_PATTERN.findall(page)]


@pytest.mark.parametrize("layout", list(UiLayout))
async def test_inbox_sort_options_and_flat_order(polish, layout: UiLayout) -> None:
    client, context, _, ids = polish
    await _use_layout(context, layout)
    order = _focus_order if layout == UiLayout.FOCUS else _triage_order
    default = (await client.get("/inbox")).text
    assert '<option value="urgency" selected>按时间紧迫度</option>' in default
    assert '<option value="deadline" >按截止时间</option>' in default
    assert '<option value="created" >按创建时间</option>' in default
    assert 'action="/inbox"' in default and "data-autosubmit" in default and "data-js-hidden" in default
    pending = [ids[Titles.SOON], ids[Titles.LOW], ids[Titles.FAR], ids[Titles.UNDATED]]
    assert order(default) == pending
    by_deadline = (await client.get("/inbox?sort=deadline")).text
    assert '<option value="deadline" selected>' in by_deadline
    # 有截止的按截止先后，没有截止的排最后（同为空时 id 大的在前，与 /items 一致）
    assert order(by_deadline) == [ids[Titles.FAR], ids[Titles.SOON], ids[Titles.LOW], ids[Titles.UNDATED]]
    by_created = (await client.get("/inbox?sort=created")).text
    assert order(by_created) == [ids[Titles.FAR], ids[Titles.UNDATED], ids[Titles.LOW], ids[Titles.SOON]]
    if layout == UiLayout.FOCUS:
        assert HEADING_PATTERN.findall(by_created) == [] and HEADING_PATTERN.findall(default)
    else:
        assert 'class="triage-section-title"' not in by_created


async def test_inbox_sort_combines_with_urgency_and_rejects_unknown(polish) -> None:
    client, _, _, ids = polish
    page = (await client.get("/inbox?sort=deadline&urgency=immediate")).text
    assert _focus_order(page) == [ids[Titles.FAR]]
    assert '<input type="hidden" name="urgency" value="immediate">' in page
    assert 'href="/inbox?sort=deadline&amp;urgency=digest"' in page
    assert (await client.get("/inbox?sort=start")).status_code == 422
    assert (await client.get("/inbox?sort=id;drop")).status_code == 422


async def test_inbox_sort_survives_feedback(polish) -> None:
    client, _, _, ids = polish
    page = (await client.get("/inbox?urgency=digest&sort=created")).text
    assert '<input type="hidden" name="return_sort" value="created">' in page
    token = CSRF_PATTERN.search(page).group(1)
    data = {
        "csrf_token": token,
        "verdict": FeedbackVerdict.RELEVANT.value,
        "return_to": "inbox",
        "return_sort": "created",
        "return_urgency": "digest",
    }
    response = await client.post(f"/items/{ids[Titles.SOON]}/feedback", data=data)
    assert response.status_code == 303 and response.headers["location"] == "/inbox?urgency=digest&sort=created"
    # 收件箱的排序值不能带去全部事务，反之亦然
    for return_to, sort in (("items", "urgency"), ("inbox", "start")):
        data = {**data, "return_to": return_to, "return_sort": sort}
        assert (await client.post(f"/items/{ids[Titles.SOON]}/feedback", data=data)).status_code == 422


# ---------------- 3 / 4. 详情页右栏「本周」「日历」卡片 ----------------


def _side(page: str) -> str:
    return page.split('<aside class="detail-side">', 1)[1].split("</aside>", 1)[0]


async def test_detail_week_card_sits_between_feedback_and_log(polish) -> None:
    client, context, settings, ids = polish
    page = (await client.get(f"/items/{ids[Titles.SOON]}")).text
    side = _side(page)
    feedback = side.index('class="detail-feedback"')
    week = side.index('class="detail-card detail-week-card"')
    log = side.index('class="detail-log"')
    assert feedback < week < log
    # 周卡片画的是开始时间（现在 + 1 小时）所在的那一周：周日深夜跑测试时它落在下一周，标题是「所在周」
    async with context.session_factory() as session:
        start_at = await session.scalar(select(NoticeItem.start_at).where(NoticeItem.id == ids[Titles.SOON]))
    today = to_local(now_millis(), settings.tz).date()
    is_this_week = to_local(start_at, settings.tz).date() in week_of(today)
    assert f'id="detail-week-title">{"本周" if is_this_week else "所在周"}</h2>' in side
    # 窄屏单列时用的那份仍在时间块里，由样式按宽度二选一
    main = page.split('<div class="detail-main">', 1)[1].split('<aside class="detail-side">', 1)[0]
    assert 'class="detail-week" data-placement="inline"' in main


async def test_triage_pane_keeps_week_inline_without_cards(polish) -> None:
    client, context, _, ids = polish
    await _use_layout(context, UiLayout.TRIAGE)
    page = (await client.get(f"/inbox?item={ids[Titles.SOON]}")).text
    pane = page.split("data-triage-pane", 1)[1]
    assert 'class="detail-week"' in pane
    assert "detail-week-card" not in pane and "detail-calendar" not in pane and "ICS" not in pane


@pytest.mark.parametrize(
    ("title", "text"),
    [
        (Titles.SOON, "已同步到 ICS 订阅"),
        (Titles.CONFIRMED, "已同步到 ICS 订阅"),
        (Titles.UNDATED, "没有明确时间"),
        (Titles.IGNORED, "已忽略"),
        (Titles.LOW, "置信度未达同步门槛，确认后会同步"),
    ],
)
async def test_detail_calendar_card_reason(polish, title: str, text: str) -> None:
    client, _, settings, ids = polish
    page = (await client.get(f"/items/{ids[title]}")).text
    card = _side(page).split('class="detail-card detail-calendar"', 1)[1]
    assert text in card
    assert settings.calendar_token.get_secret_value() not in page and ".ics" not in page


async def test_detail_calendar_card_without_feed(no_feed) -> None:
    client, ids = no_feed
    page = (await client.get(f"/items/{ids[Titles.SOON]}")).text
    assert "未配置日历订阅" in _side(page).split('class="detail-card detail-calendar"', 1)[1]


async def test_calendar_card_matches_ics_export(polish) -> None:
    """卡片的判定与 ICS 导出同源：导出里有的显示已同步，没有的都不显示已同步。"""
    client, context, settings, ids = polish
    feed = await client.get(f"/calendar/{settings.calendar_token.get_secret_value()}.ics")
    for title, item_id in ids.items():
        page = (await client.get(f"/items/{item_id}")).text
        is_synced = "已同步到 ICS 订阅" in page
        assert is_synced == (title in feed.text), title


# ---------------- 5. 详情页返回链接 ----------------


@pytest.mark.parametrize(
    ("origin", "href", "text"),
    [
        ("today", "/today", "今天"),
        ("inbox", "/inbox", "收件箱"),
        ("items", "/items", "全部事务"),
        ("archive", "/archive", "已归档"),
        ("calendar", "/calendar", "日历"),
        ("search", "/search", "搜索"),
        (None, "/", "返回"),
        ("detail", "/", "返回"),
        ("//evil.example", "/", "返回"),
        ("x" * 300, "/", "返回"),
    ],
)
async def test_detail_back_link_follows_origin(polish, origin: str | None, href: str, text: str) -> None:
    client, _, _, ids = polish
    params = {"from": origin} if origin is not None else {}
    response = await client.get(f"/items/{ids[Titles.SOON]}", params=params)
    assert response.status_code == 200
    assert BACK_LINK_PATTERN.search(response.text).groups() == (href, text)
    # 侧栏高亮跟着来源走；搜索或没有来源时高亮「全部事务」
    nav_path = href if href not in ("/", "/search") else "/items"
    assert re.search(rf'href="{nav_path}"[^>]*aria-current="page"', response.text)


async def test_list_links_carry_origin(polish) -> None:
    client, _, _, ids = polish
    item_id = ids[Titles.SOON]
    for path, origin in (("/today", "today"), ("/inbox", "inbox"), ("/items", "items")):
        assert f'href="/items/{item_id}?from={origin}"' in (await client.get(path)).text, path
    search = (await client.get("/search", params={"q": Titles.SOON})).text
    assert f'href="/items/{item_id}?from=search"' in search
    calendar = (await client.get("/calendar", params={"view": "agenda"})).text
    assert f'href="/items/{item_id}?from=calendar"' in calendar
