"""列表页（今天 / 收件箱 / 已加星标 / 已延后 / 全部事务 / 已归档）与搜索结果页的渲染。

数据口径（未读、延后、计数）在 test_item_state*，批量处理在 test_bulk_actions，侧边面板在 test_panel。
"""

import html
import re
import secrets
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest

from note_cue.api.app import create_app
from note_cue.api.deps import STATIC_DIR
from note_cue.app_context import AppContext, build_context
from note_cue.clock import now_millis, to_local
from note_cue.config import Settings
from note_cue.consts.item_consts import ItemStatus, Urgency
from note_cue.consts.time_consts import MILLIS_PER_DAY, MILLIS_PER_HOUR, MILLIS_PER_MINUTE
from note_cue.consts.web_consts import HomePage, ReadingPane
from note_cue.model.orm import GroupInfo, NoticeItem
from note_cue.service.user_settings_service import UiPreferences
from tests.fakes import ScriptedCompleter
from tests.test_web import _login, ensure_owner

SECRET_BYTES = 24
CREDENTIAL_FIELDS = ("dashboard_password", "session_secret", "calendar_token")
GROUP_ID = 900000001
CSRF_PATTERN = re.compile(r'name="csrf_token" value="([^"]+)"')
ROW_PATTERN = re.compile(r'<li class="mail-row".*?</li>', re.S)
ROW_LINK_PATTERN = re.compile(r'<a class="mail-row-link" href="([^"]+)" data-row-link( aria-current="true")?>')
RETURN_TO_PATTERN = re.compile(r'name="return_to" value="(\w+)"')
SECTION_PATTERN = re.compile(
    r'<section class="mail-section" data-bucket="(\w+)">\s*'
    r'<h2 class="mail-section-title"[^>]*>\s*<span class="mail-section-name">([^<]+)</span>(.*?)</section>',
    re.S,
)
STRIP_PATTERN = re.compile(r'<div class="day-strip" data-day-strip>.*?(?=<div class="mail-scroll")', re.S)
DAY_COUNT_PATTERN = re.compile(r'data-day-count="(\w+)">(\d+)<')
DAY_ITEM_PATTERN = re.compile(r'data-day-item="(\d+)"')
SECTION_DATE_PATTERN = re.compile(r'<span class="mail-section-date numeric">([^<]+)</span>')
SECTION_COUNT_PATTERN = re.compile(r"<span data-section-count>(\d+)</span>")
STATIC_PATTERN = re.compile(r'(?:src|href)="/static/([^"]+)"')
HTML_TITLE = "<b>期末</b>考试"
ESCAPED_TITLE = html.escape(HTML_TITLE, quote=False)
MINUTES_AHEAD = 10
LATER_DAYS = 30
OVERDUE_DAYS = 2
SNOOZE_DAYS = 3
MISSING_ITEM_ID = 999_999
LIST_PATHS = ("/today", "/inbox", "/starred", "/snoozed", "/items", "/archive")
ListWeb = tuple[httpx.AsyncClient, dict[str, int], AppContext]


def _next_local_midnight(now: int, settings: Settings) -> int:
    """本地时区下一个零点（毫秒）。"""
    local = to_local(now, settings.tz)
    tomorrow = datetime(local.year, local.month, local.day, tzinfo=settings.tz) + timedelta(days=1)
    return int(tomorrow.timestamp() * 1000)


def _item(title: str, now: int, **fields) -> NoticeItem:
    values = dict(
        category="meeting",
        urgency=Urgency.DIGEST,
        fingerprint=secrets.token_hex(8),
        group_id=GROUP_ID,
        confidence=0.9,
        gmt_create=now,
        gmt_modified=now,
    )
    return NoticeItem(title=title, **{**values, **fields})


def _seed_items(now: int, settings: Settings) -> dict[str, NoticeItem]:
    # 今天的事务放在「现在」和零点之间，接近零点时也不会跑到明天
    today_at = min(now + MINUTES_AHEAD * MILLIS_PER_MINUTE, (now + _next_local_midnight(now, settings)) // 2)
    later_at = now + LATER_DAYS * MILLIS_PER_DAY
    return {
        "overdue": _item(
            "补交成绩单",
            now,
            category="deadline",
            status=ItemStatus.EXPIRED,
            deadline_at=now - OVERDUE_DAYS * MILLIS_PER_DAY,
        ),
        "today": _item("班会：寒假社会实践分组", now, start_at=today_at, location="A301", reschedule_count=1),
        "later": _item(HTML_TITLE, now, category="exam", urgency=Urgency.IMMEDIATE, start_at=later_at),
        "confirmed": _item(
            "已确认的讲座", now, category="activity", status=ItemStatus.CONFIRMED, start_at=later_at + MILLIS_PER_DAY
        ),
        "undated": _item("程序设计竞赛报名", now, category="activity", summary="三人一队\n报名后拉群"),
        "ignored": _item("无关的广告", now, category="other", status=ItemStatus.IGNORED),
    }


@pytest.fixture
async def list_web(tmp_path: Path, database_url: str, session_factory):
    credentials = {field: secrets.token_urlsafe(SECRET_BYTES) for field in CREDENTIAL_FIELDS}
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
    items = _seed_items(now, settings)
    for item in items.values():
        item.user_id = owner_id
    async with context.session_factory() as session:
        group = GroupInfo(
            user_id=owner_id,
            group_id=GROUP_ID,
            name="虚构群",
            note="班级通知群",
            tier="full",
            gmt_create=now,
            gmt_modified=now,
        )
        session.add_all([group, *items.values()])
        await session.commit()
    ids = {key: item.id for key, item in items.items()}
    transport = httpx.ASGITransport(app=create_app(context))
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            await _login(client)
            yield client, ids, context
    finally:
        await context.close()


async def _use_pane(context: AppContext, pane: ReadingPane) -> None:
    await context.user_settings.update_ui_preferences(context.operator_id, UiPreferences(pane, HomePage.TODAY))


def _rows(page: str) -> list[str]:
    return ROW_PATTERN.findall(page)


def _row_of(page: str, item_id: int) -> str:
    return next(row for row in _rows(page) if f'data-item="{item_id}"' in row)


def _item_ids(page: str) -> list[int]:
    return [int(re.search(r'data-item="(\d+)"', row).group(1)) for row in _rows(page)]


def _links(page: str) -> list[tuple[str, bool]]:
    return [(html.unescape(href), bool(current)) for href, current in ROW_LINK_PATTERN.findall(page)]


def _buckets(page: str) -> list[str]:
    return [bucket for bucket, _, _ in SECTION_PATTERN.findall(page)]


def _pane(page: str) -> str:
    return page.split('<aside class="mail-pane"', 1)[1].split("</aside>", 1)[0]


async def _post(client: httpx.AsyncClient, path: str, fields: list[tuple[str, str]]) -> httpx.Response:
    token = CSRF_PATTERN.search((await client.get("/inbox")).text).group(1)
    names = dict.fromkeys(name for name, _ in fields)
    data = {name: [value for key, value in fields if key == name] for name in names}
    return await client.post(path, data={"csrf_token": token, **data})


# ---------------- 分组与行 ----------------


@pytest.mark.parametrize("pane", list(ReadingPane))
async def test_today_groups_subtitle_and_rows(list_web: ListWeb, pane: ReadingPane) -> None:
    client, ids, context = list_web
    await _use_pane(context, pane)
    page = (await client.get("/today")).text
    # 没有事务的分组不出现：明天没有安排由上方的概要条说
    sections = SECTION_PATTERN.findall(page)
    assert [text for _, text, _ in sections] == ["已逾期", "今天", "之后", "无日期"]
    assert {bucket: len(_rows(body)) for bucket, _, body in sections}["later"] == 2
    assert "2 件事需要你处理" in page
    assert set(RETURN_TO_PATTERN.findall(page.split('data-live="list"', 1)[1])) >= {"today"}
    # 已逾期行的时间用危险色；已确认的事务标题前有已确认标记，且不再给「确认」按钮
    assert 'data-tone="danger"' in _row_of(page, ids["overdue"])
    today_row = _row_of(page, ids["today"])
    assert "改期 1" in today_row and "A301" in today_row and 'data-category="meeting"' in today_row
    confirmed = _row_of(page, ids["confirmed"])
    assert re.search(r'class="mail-confirmed" data-confirmed-mark title="已确认">', confirmed)
    assert 'value="relevant"' not in confirmed
    # 待确认的行：有「确认」「忽略」，确认后留在「今天」，忽略与延后之后收走
    pending = _row_of(page, ids["undated"])
    assert 'data-vanish="irrelevant snooze"' in pending
    assert pending.count('value="relevant"') == 1 and pending.count('value="irrelevant"') == 1
    assert re.search(r'data-confirmed-mark title="已确认" hidden>', pending)
    assert "班级通知群" in pending and "无明确时间" in pending
    assert ids["ignored"] not in _item_ids(page)


async def _add_item(context: AppContext, item: NoticeItem) -> int:
    item.user_id = context.operator_id
    async with context.session_factory() as session:
        session.add(item)
        await session.commit()
    return item.id


def _tomorrow_item(context: AppContext, title: str, hour: int, **fields) -> NoticeItem:
    now = now_millis()
    start_at = _next_local_midnight(now, context.settings) + hour * MILLIS_PER_HOUR
    return _item(title, now, start_at=start_at, **fields)


def _strip(page: str) -> str:
    return STRIP_PATTERN.search(page).group(0)


async def test_section_titles_carry_date_and_count(list_web: ListWeb) -> None:
    client, _, context = list_web
    await _add_item(context, _tomorrow_item(context, "高数考试", 9))
    today = to_local(now_millis(), context.settings.tz)
    for path in ("/today", "/inbox"):
        sections = {bucket: body for bucket, _, body in SECTION_PATTERN.findall((await client.get(path)).text)}
        assert {"today", "tomorrow"} <= set(sections)
        for bucket, body in sections.items():
            head = body.split("</h2>", 1)[0]
            assert SECTION_COUNT_PATTERN.findall(head) == [str(len(_rows(body)))], (path, bucket)
            assert bool(SECTION_DATE_PATTERN.search(head)) is (bucket in ("today", "tomorrow"))
        assert f"{today.month}月{today.day}日 周" in SECTION_DATE_PATTERN.search(sections["today"]).group(1)


@pytest.mark.parametrize("pane", list(ReadingPane))
async def test_day_strip_sums_up_today_and_tomorrow(list_web: ListWeb, pane: ReadingPane) -> None:
    client, ids, context = list_web
    await _use_pane(context, pane)
    late = await _add_item(context, _tomorrow_item(context, "英语课", 14, reschedule_count=1))
    early = await _add_item(
        context, _tomorrow_item(context, HTML_TITLE, 9, urgency=Urgency.IMMEDIATE, category="exam", location="综合楼")
    )
    page = (await client.get("/today")).text
    strip = _strip(page)
    assert dict(DAY_COUNT_PATTERN.findall(strip)) == {"resurfaced": "0", "overdue": "1", "today": "1", "confirmed": "0"}
    # 今天的下一件在前，明天的按时间排；每件都链接到该事务，地址与列表里的那一行相同
    assert [int(item_id) for item_id in DAY_ITEM_PATTERN.findall(strip)] == [ids["today"], early, late]
    for item_id in (ids["today"], early, late):
        assert ROW_LINK_PATTERN.search(_row_of(page, item_id)).group(1) in strip
    assert re.search(r"<span data-day-total>2</span> 件 · 最早 <span data-day-first>09:00</span>", strip)
    assert re.search(r"data-day-none hidden>暂无安排", strip)
    assert ESCAPED_TITLE in strip and HTML_TITLE not in strip
    assert "综合楼" in strip and "改期 1" in strip and 'data-category="exam"' in strip and "A301" in strip
    # 明天的事务在列表里照样有，批量与键盘要用
    assert {early, late} <= set(_item_ids(page))


async def test_day_strip_scrolls_without_script_and_survives_swaps(list_web: ListWeb) -> None:
    client, _, _ = list_web
    page = (await client.get("/today")).text
    strip = _strip(page)
    scroller = re.search(r"<div class=\"day-scroller\"[^>]*>", strip)
    assert all(text in scroller.group(0) for text in ('role="region"', 'aria-label="', 'tabindex="0"'))
    # 换内容的是滚动容器里面的那一块
    assert scroller.end() < strip.index('data-live="days"')
    for target in ("day-today", "day-tomorrow"):
        assert f'href="#{target}"' in strip and f'id="{target}"' in strip
    assert "style=" not in strip


async def test_day_strip_without_plans(list_web: ListWeb) -> None:
    client, ids, _ = list_web
    await _post(client, f"/items/{ids['today']}/feedback", [("verdict", "irrelevant"), ("return_to", "today")])
    page = (await client.get("/today")).text
    strip = _strip(page)
    assert DAY_ITEM_PATTERN.findall(strip) == [] and "今天接下来没有安排" in strip
    assert re.search(r"data-day-none>暂无安排", strip) and re.search(r"data-day-some hidden", strip)
    # 没有事务的今天、明天不在列表里占一行
    assert _buckets(page) == ["overdue", "later", "undated"]


async def test_day_strip_only_on_today(list_web: ListWeb) -> None:
    client, _, _ = list_web
    for path in LIST_PATHS[1:]:
        assert "day-strip" not in (await client.get(path)).text, path


async def test_row_shows_state_and_offers_the_opposite(list_web: ListWeb) -> None:
    client, ids, context = list_web
    before = _row_of((await client.get("/inbox")).text, ids["undated"])
    assert " data-unread" in before.split(">", 1)[0] and " data-starred" not in before.split(">", 1)[0]
    assert "未读，" in before and re.search(r"data-unread-mark>", before)
    assert re.search(r'name="is_starred" value="true"[^>]*aria-label="加星标" title="加星标"', before)
    assert re.search(r'name="is_read" value="true"[^>]*aria-label="标为已读" title="标为已读"', before)
    # 摘要并成一行，标题与摘要都在整行的链接里
    link = before.split('<a class="mail-row-link"', 1)[1].split("</a>", 1)[0]
    assert "程序设计竞赛报名" in link and "三人一队 报名后拉群" in link

    await _post(client, f"/items/{ids['undated']}/star", [("is_starred", "true")])
    await _post(client, f"/items/{ids['undated']}/read", [("is_read", "true")])
    after = _row_of((await client.get("/inbox")).text, ids["undated"])
    assert " data-starred" in after.split(">", 1)[0] and " data-unread" not in after.split(">", 1)[0]
    assert re.search(r"data-unread-mark hidden>", after)
    assert re.search(r'name="is_starred" value="false"[^>]*aria-label="取消星标"', after)
    assert re.search(r'name="is_read" value="false"[^>]*aria-label="标为未读"', after)


async def test_row_buttons_share_one_form(list_web: ListWeb) -> None:
    """行内按钮都挂在同一个行表单上：各自用 formaction 指明地址，CSRF 只有一份。"""
    client, ids, _ = list_web
    page = (await client.get("/inbox")).text
    assert page.count('<form method="post" action="/items" id="row-form"') == 1
    row = _row_of(page, ids["today"])
    for action in ("star", "read", "feedback"):
        assert f'form="row-form" formaction="/items/{ids["today"]}/{action}"' in row, action
    # 每个图标按钮都有名字
    content = page.split('<main class="content', 1)[1].split("</main>", 1)[0]
    buttons = re.findall(r'<(?:button|summary)[^>]*class="icon-btn[^>]*>', content)
    assert buttons and all('aria-label="' in button and 'title="' in button for button in buttons)


async def test_snooze_menu_only_for_active_items(list_web: ListWeb) -> None:
    client, ids, _ = list_web
    page = (await client.get("/items")).text
    for key, is_offered in (("today", True), ("confirmed", True), ("ignored", False), ("overdue", False)):
        assert (f'action="/items/{ids[key]}/snooze"' in _row_of(page, ids[key])) is is_offered, key
    menu = _row_of(page, ids["today"]).split("<details", 1)[1]
    assert 'value="tomorrow"' in menu and 'value="next_week"' in menu and 'value="none"' not in menu
    # 在时间框里按回车用的是第一个提交按钮：必须是「自定义时间」，不能误选别的预设
    assert re.search(r'<button type="submit"[^>]*name="preset" value="(\w+)"', menu).group(1) == "custom"


async def test_snoozed_page_and_labels(list_web: ListWeb) -> None:
    client, ids, context = list_web
    until = to_local(now_millis() + SNOOZE_DAYS * MILLIS_PER_DAY, context.settings.tz).strftime("%Y-%m-%dT%H:%M")
    fields = [("preset", "custom"), ("until", until), ("return_to", "inbox")]
    response = await _post(client, f"/items/{ids['today']}/snooze", fields)
    assert response.status_code == 303 and response.headers["location"] == "/inbox"
    assert ids["today"] not in _item_ids((await client.get("/inbox")).text)
    page = (await client.get("/snoozed")).text
    assert _item_ids(page) == [ids["today"]] and "共 <span data-live-total>1</span> 条 · 按到点时间" in page
    row = _row_of(page, ids["today"])
    # 行首的标记给 js/live.js 用：延后中的不在收件箱未读数里，处理它时不能减
    assert "data-snoozed" in row[: row.index(">")]
    assert "data-snoozed" in row and "延后到 " in row and until[-5:] in row
    # 可以取消延后；确认、忽略、取消延后之后都离开这一页
    assert 'value="none"' in row and 'data-vanish="relevant irrelevant unsnooze"' in row


async def test_starred_page_shows_any_status(list_web: ListWeb) -> None:
    client, ids, _ = list_web
    for key in ("undated", "ignored"):
        await _post(client, f"/items/{ids[key]}/star", [("is_starred", "true")])
    page = (await client.get("/starred")).text
    assert sorted(_item_ids(page)) == sorted([ids["undated"], ids["ignored"]])
    assert all('data-vanish="unstar"' in row and "pk-badge" in row for row in _rows(page))


# ---------------- 各页的筛选、排序与分页 ----------------


async def test_inbox_only_pending_and_urgency_filter(list_web: ListWeb) -> None:
    client, ids, _ = list_web
    page = (await client.get("/inbox")).text
    assert ids["confirmed"] not in _item_ids(page) and "<span data-live-total>4</span> 件待确认" in page
    assert 'href="/inbox?urgency=immediate"' in page and 'aria-label="按紧急度筛选"' in page
    assert 'data-first="1" data-last="4" data-total="4">1–4 / 共 4<' in page
    filtered = (await client.get("/inbox?urgency=immediate")).text
    assert "<span data-live-total>1</span> 件待确认 · 只看即时" in filtered and _item_ids(filtered) == [ids["later"]]
    assert re.search(r'<a class="mail-tab" href="/inbox\?urgency=immediate" aria-current="true">', filtered)
    assert re.search(r'<a class="mail-tab" href="/inbox"><', filtered)


async def test_items_filters_sort_and_pager(list_web: ListWeb) -> None:
    client, ids, _ = list_web
    page = (await client.get("/items?page_size=2")).text
    assert _buckets(page) == [] and 'class="mail-section-title"' not in page
    assert len(_rows(page)) == 2 and 'aria-label="按状态筛选"' in page
    assert "1–2 / 共 6" in page and 'href="/items?page_size=2&amp;page=2"' in page
    assert 'href="/items?page_size=2&amp;status=confirmed"' in page
    assert "data-autosubmit" in page and "data-js-hidden" in page and 'action="/items"' in page
    filtered = (await client.get("/items?status=ignored&sort=start")).text
    assert '<input type="hidden" name="status" value="ignored">' in filtered
    assert '<option value="start" selected>' in filtered
    assert _item_ids(filtered) == [ids["ignored"]]
    # 页码超过总页数：重定向到最后一页
    beyond = await client.get("/items?status=expired&page=2")
    assert beyond.status_code == 303
    assert beyond.headers["location"] == "/items?status=expired&sort=created&page_size=50&page=1"


@pytest.mark.parametrize("pane", list(ReadingPane))
async def test_archive_has_badges_instead_of_checks(list_web: ListWeb, pane: ReadingPane) -> None:
    client, ids, context = list_web
    await _use_pane(context, pane)
    page = (await client.get("/archive")).text
    rows = _rows(page)
    assert sorted(_item_ids(page)) == sorted([ids["ignored"], ids["overdue"]]) and _buckets(page) == []
    assert all(re.search(r"data-confirmed-mark[^>]* hidden>", row) and "pk-badge" in row for row in rows)
    assert 'name="return_to" value="archive"' in page
    # 已忽略的不再给「忽略」、给「恢复」；已过期的仍可确认或忽略
    ignored, overdue = _row_of(page, ids["ignored"]), _row_of(page, ids["overdue"])
    assert 'value="irrelevant"' not in ignored and 'aria-label="恢复：无关的广告"' in ignored
    assert 'value="irrelevant"' in overdue and 'aria-label="确认：补交成绩单"' in overdue


async def test_search_results_and_empty_states(list_web: ListWeb) -> None:
    client, ids, _ = list_web
    page = (await client.get("/search", params={"q": "竞赛"})).text
    assert "「竞赛」" in page and "共 1 条" in page and _item_ids(page) == [ids["undated"]]
    assert "pk-badge" in _row_of(page, ids["undated"]) and 'name="return_to" value="search"' in page
    # 搜索页没有批量处理
    assert "data-bulk-check" not in page and "bulk.js" not in page
    missing = (await client.get("/search", params={"q": "不存在的词"})).text
    assert "没有找到与「不存在的词」相关的事务" in missing and not _rows(missing)
    blank = (await client.get("/search")).text
    assert "输入标题或摘要里的词" in blank and not _rows(blank)


async def test_detail_links_carry_the_list_filters(list_web: ListWeb) -> None:
    """不分屏时详情链接带着来源列表的筛选，详情页据此算返回链接与上一条 / 下一条。"""
    client, ids, _ = list_web
    cases = [
        ("/today", {}, "undated", f"/items/{ids['undated']}?from=today"),
        ("/inbox", {"urgency": "digest", "sort": "created"}, "undated", None),
        ("/items", {"status": "pending", "sort": "start", "page": "1"}, "undated", None),
        ("/search", {"q": "竞赛报名"}, "undated", None),
    ]
    for path, params, key, exact in cases:
        page = (await client.get(path, params=params)).text
        href = next(link for link, _ in _links(page) if link.startswith(f"/items/{ids[key]}?"))
        query = dict(httpx.URL(href).params)
        assert query == {"from": path.removeprefix("/"), **params}, path
        assert exact is None or href == exact
        assert (await client.get(href)).status_code == 200


async def test_titles_and_keywords_are_escaped(list_web: ListWeb) -> None:
    client, ids, context = list_web
    for pane in ReadingPane:
        await _use_pane(context, pane)
        for path in ("/today", f"/inbox?item={ids['later']}", "/items", "/search?q=期末"):
            page = (await client.get(path)).text
            assert HTML_TITLE not in page and ESCAPED_TITLE in page, path
    keyword = "<i>x</i>"
    page = (await client.get("/search", params={"q": keyword})).text
    assert keyword not in page and html.escape(keyword, quote=False) in page


# ---------------- 右侧分屏 ----------------


async def test_all_list_pages_share_one_template(list_web: ListWeb) -> None:
    client, _, context = list_web
    for pane in ReadingPane:
        await _use_pane(context, pane)
        for path in LIST_PATHS:
            response = await client.get(path)
            assert response.status_code == 200, path
            page, is_split = response.text, pane == ReadingPane.RIGHT
            assert 'data-live="list"' in page and "content-fill" in page, path
            assert ("data-pane data-live" in page) is is_split and ("data-split" in page) is is_split, path


async def test_split_does_not_open_anything_by_itself(list_web: ListWeb) -> None:
    client, ids, context = list_web
    await _use_pane(context, ReadingPane.RIGHT)
    page = (await client.get("/today")).text
    links = _links(page)
    assert links[0] == (f"/today?item={ids['overdue']}", False) and not any(current for _, current in links)
    assert "没有选中的事务" in _pane(page) and "data-item=" not in _pane(page)


async def test_item_query_opens_that_row(list_web: ListWeb) -> None:
    client, ids, context = list_web
    await _use_pane(context, ReadingPane.RIGHT)
    selected = ids["undated"]
    page = (await client.get(f"/inbox?item={selected}")).text
    assert [href for href, is_current in _links(page) if is_current] == [f"/inbox?item={selected}"]
    pane = _pane(page)
    assert "程序设计竞赛报名" in pane and 'name="return_to" value="inbox"' in pane and f'data-item="{selected}"' in pane
    # 返回列表的链接不带 item；打开过的这一行变成已读，操作后仍打开着它
    assert re.search(r'href="/inbox" data-pane-close', pane)
    assert " data-unread" not in _row_of(page, selected).split(">", 1)[0]
    assert f'name="return_item" value="{selected}"' in page.split('id="row-form"', 1)[1].split("</form>", 1)[0]
    # 不在当前列表里的、不存在的：右栏留空，列表照常
    for missing in (ids["ignored"], MISSING_ITEM_ID):
        page = (await client.get(f"/inbox?item={missing}")).text
        assert "没有选中的事务" in _pane(page) and len(_rows(page)) == 4


async def test_split_rows_keep_filters(list_web: ListWeb) -> None:
    client, ids, context = list_web
    await _use_pane(context, ReadingPane.RIGHT)
    page = (await client.get("/inbox?urgency=immediate")).text
    assert _links(page) == [(f"/inbox?urgency=immediate&item={ids['later']}", False)]
    page = (await client.get("/items?status=pending&sort=start")).text
    hrefs = [href for href, _ in _links(page)]
    assert len(hrefs) == 3
    assert all(href.startswith("/items?status=pending&sort=start&item=") for href in hrefs)


# ---------------- 工具栏 ----------------


async def test_toolbar_offers_every_selection_and_action(list_web: ListWeb) -> None:
    client, _, _ = list_web
    page = (await client.get("/inbox")).text
    toolbar = page.split('data-live="bulk"', 1)[1].split('data-live="summary"', 1)[0]
    modes = re.findall(r'data-bulk-select="(\w+)"', toolbar)
    assert modes == ["all", "none", "read", "unread", "starred", "pending", "confirmed"]
    assert 'href="/inbox?select=unread"' in toolbar and 'href="/inbox" data-bulk-select="none"' in toolbar
    actions = re.findall(r'data-bulk-action="(\w+)"', toolbar)
    assert actions == ["relevant", "irrelevant", "read", "unread", "star", "unstar"]
    assert "data-bulk-snooze" in toolbar and "data-refresh" in toolbar and "全部标为已读" in toolbar
    assert "data-shortcut-help" in toolbar


async def test_button_action_wins_over_the_hidden_snooze(list_web: ListWeb) -> None:
    """批量表单开头有隐藏的 ``action=snooze`` 给延后菜单用；别的按钮自带 action 排在后面，以后一个为准。"""
    client, ids, _ = list_web
    page = (await client.get("/inbox")).text
    form = page.split('id="bulk-form"', 1)[1].split("</form>", 1)[0]
    assert form.index('name="action" value="snooze"') < form.index('name="action" value="relevant"')
    fields = [("action", "snooze"), ("scope", "inbox"), ("until", ""), ("item_ids", str(ids["undated"]))]
    starred = await _post(client, "/items/bulk", [*fields, ("action", "star")])
    assert starred.status_code == 303 and "bulk_notice=starred" in starred.headers["location"]
    snoozed = await _post(client, "/items/bulk", [*fields, ("preset", "tomorrow")])
    assert "bulk_notice=snoozed" in snoozed.headers["location"]
    assert "已延后，到时间会回到收件箱最上面。" in (await client.get(snoozed.headers["location"])).text


async def test_nothing_snoozable_is_explained(list_web: ListWeb) -> None:
    client, ids, _ = list_web
    fields = [("action", "snooze"), ("scope", "items"), ("preset", "tomorrow"), ("item_ids", str(ids["ignored"]))]
    response = await _post(client, "/items/bulk", fields)
    assert "bulk_notice=not_snoozable" in response.headers["location"]
    page = (await client.get(response.headers["location"])).text
    assert "没有延后：勾选的事务都已完成、忽略或过期" in page and 'role="alert"' in page


# ---------------- 空状态与页面约束 ----------------


@pytest.mark.parametrize("pane", list(ReadingPane))
async def test_empty_states(list_web: ListWeb, pane: ReadingPane) -> None:
    client, _, context = list_web
    await _use_pane(context, pane)
    page = (await client.get("/inbox?urgency=board_only")).text
    assert _rows(page) == [] and _buckets(page) == []
    assert "当前筛选下没有事务" in page and "清除筛选" in page
    assert ("没有选中的事务" in page) is (pane == ReadingPane.RIGHT)
    # 没有内容时没有可以批量处理的，刷新仍在
    assert "data-bulk-form" not in page and "data-refresh" in page
    assert "还没有加星标的事务" in (await client.get("/starred")).text
    assert "没有延后的事务" in (await client.get("/snoozed")).text


async def test_pages_follow_strict_csp_and_reference_existing_files(list_web: ListWeb) -> None:
    client, ids, context = list_web
    await _use_pane(context, ReadingPane.RIGHT)
    for path in (*LIST_PATHS, f"/inbox?item={ids['today']}", "/search?q=报名"):
        page = (await client.get(path)).text
        assert not re.search(r"<style|\sstyle=|\son[a-z]+=|<script(?![^>]*\ssrc=)", page), path
        names = {name for name in STATIC_PATTERN.findall(page) if name.startswith(("css/list", "css/snooze", "js/"))}
        assert {"css/list.css", "css/snooze.css", "js/live.js", "js/keys.js", "js/snooze.js"} <= names, path


@pytest.mark.parametrize(
    "name",
    ["css/list.css", "css/snooze.css", "css/keys.css", "js/live.js", "js/bulk.js", "js/keys.js", "js/snooze.js"],
)
def test_list_assets_exist(name: str) -> None:
    assert (STATIC_DIR / name).is_file()


def test_old_list_assets_are_gone() -> None:
    """旧的两套板式已合并，不能留下没人用的文件或残留引用。"""
    names = ("focus.css", "triage.css", "bulk.css", "triage.js", "lists/focus.html", "lists/triage.html")
    sources = [
        path.read_text(encoding="utf-8")
        for folder in (STATIC_DIR, STATIC_DIR.parent / "templates")
        for path in folder.rglob("*")
        if path.suffix in {".css", ".js", ".html"}
    ]
    for name in names:
        assert not any(name in source for source in sources), name
