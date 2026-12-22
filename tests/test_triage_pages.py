"""分诊板式的四个列表页：分组头与计数、选中行、?item= 选中、空状态、行链接保留筛选、转义。"""

import re
import secrets
from pathlib import Path

import httpx
import pytest

from note_cue.api.app import create_app
from note_cue.app_context import build_context
from note_cue.clock import now_millis
from note_cue.config import Settings
from note_cue.consts.item_consts import ItemStatus, Urgency
from note_cue.consts.time_consts import MILLIS_PER_DAY
from note_cue.consts.web_consts import HomePage, UiLayout
from note_cue.model.orm import GroupInfo, NoticeItem
from note_cue.service.user_settings_service import UiPreferences
from tests.fakes import ScriptedCompleter
from tests.test_web import _login, ensure_owner

GROUP_ID = 900000001
CSRF_PATTERN = re.compile(r'name="csrf_token" value="([^"]+)"')
ROW_PATTERN = re.compile(r'<a class="triage-row" href="([^"]+)" data-triage-row\s*(aria-current="true")?>')
SECTION_PATTERN = re.compile(
    r'<h2 class="triage-section-title" data-bucket="([a-z_]+)">([^<]+) · <span class="numeric">(\d+)</span>'
)
HTML_TITLE = "<b>直播</b>"
ESCAPED_TITLE = "&lt;b&gt;直播&lt;/b&gt;"
LIST_PATHS = ("/today", "/inbox", "/items", "/archive")
FAR_DAYS = 40
PAST_DAYS = 2
LOGIN_WORD_BYTES = 16
SIGNING_KEY_BYTES = 32


def _item(title: str, status: ItemStatus, now: int, **fields) -> NoticeItem:
    return NoticeItem(
        title=title,
        category=fields.pop("category", "activity"),
        urgency=fields.pop("urgency", Urgency.DIGEST),
        status=status,
        fingerprint=secrets.token_hex(8),
        group_id=GROUP_ID,
        confidence=0.9,
        source_text=title,
        gmt_create=now,
        gmt_modified=now,
        **fields,
    )


@pytest.fixture
async def triage(tmp_path: Path, database_url: str, session_factory):
    """登录好、板式切到分诊的客户端，以及按标题索引的事务 id。口令与签名密钥运行时生成。"""
    login_word = secrets.token_urlsafe(LOGIN_WORD_BYTES)
    credentials = {
        "dashboard_password": login_word,
        "session_secret": secrets.token_urlsafe(SIGNING_KEY_BYTES),
        "calendar_token": secrets.token_urlsafe(SIGNING_KEY_BYTES),
    }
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
    items = [
        _item("逾期的作业", ItemStatus.EXPIRED, now, category="deadline", deadline_at=now - PAST_DAYS * MILLIS_PER_DAY),
        _item(HTML_TITLE, ItemStatus.PENDING, now, start_at=now + FAR_DAYS * MILLIS_PER_DAY, location="A301"),
        _item("没有时间的通知", ItemStatus.PENDING, now, urgency=Urgency.IMMEDIATE),
        _item("已确认的考试", ItemStatus.CONFIRMED, now, category="exam", start_at=now + FAR_DAYS * MILLIS_PER_DAY),
        _item("已忽略的活动", ItemStatus.IGNORED, now),
    ]
    for item in items:
        item.user_id = owner_id
    async with context.session_factory() as session:
        session.add(
            GroupInfo(
                user_id=owner_id,
                group_id=GROUP_ID,
                name="虚构群",
                note="班级群",
                tier="full",
                gmt_create=now,
                gmt_modified=now,
            )
        )
        session.add_all(items)
        await session.commit()
        ids = {item.title: item.id for item in items}
    await context.user_settings.update_ui_preferences(owner_id, UiPreferences(UiLayout.TRIAGE, HomePage.TODAY))
    transport = httpx.ASGITransport(app=create_app(context))
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            await _login(client)
            yield client, ids
    finally:
        await context.close()


def _rows(page: str) -> list[tuple[str, bool]]:
    return [(href.replace("&amp;", "&"), bool(current)) for href, current in ROW_PATTERN.findall(page)]


def _sections(page: str) -> list[tuple[str, str, int]]:
    return [(bucket, text, int(count)) for bucket, text, count in SECTION_PATTERN.findall(page)]


def _pane(page: str) -> str:
    return page.split("data-triage-pane", 1)[1]


async def test_all_list_pages_use_triage_layout(triage) -> None:
    client, _ = triage
    for path in LIST_PATHS:
        response = await client.get(path)
        assert response.status_code == 200, path
        page = response.text
        assert 'data-layout="triage"' in page and "content-fill" in page, path
        assert "data-triage-list" in page and "data-triage-pane" in page, path
        assert '<script src="/static/js/triage.js" defer></script>' in page, path


async def test_today_sections_with_counts_and_no_empty_groups(triage) -> None:
    client, _ = triage
    page = (await client.get("/today")).text
    sections = _sections(page)
    assert [bucket for bucket, _, _ in sections] == ["overdue", "later", "undated"]
    assert sections[0][1:] == ("已逾期", 1)
    assert {bucket: count for bucket, _, count in sections}["later"] == 2
    # 空的分组（今天、明天、本周）不出现
    assert 'data-bucket="today"' not in page and 'data-bucket="tomorrow"' not in page


async def test_first_row_selected_by_default(triage) -> None:
    client, ids = triage
    page = (await client.get("/today")).text
    rows = _rows(page)
    assert rows[0] == (f"/today?item={ids['逾期的作业']}", True)
    assert sum(current for _, current in rows) == 1
    # 右栏展开的就是第一条，反馈后回到当前列表页
    assert "逾期的作业" in _pane(page) and 'name="return_to" value="today"' in _pane(page)


async def test_item_query_selects_that_row(triage) -> None:
    client, ids = triage
    selected = ids["没有时间的通知"]
    page = (await client.get(f"/inbox?item={selected}")).text
    assert [href for href, is_current in _rows(page) if is_current] == [f"/inbox?item={selected}"]
    assert "没有时间的通知" in _pane(page) and 'name="return_to" value="inbox"' in _pane(page)
    # 不在当前列表里的 id：退回第一条
    page = (await client.get(f"/inbox?item={ids['已忽略的活动']}")).text
    assert _rows(page)[0][1] is True


async def test_inbox_urgency_filter_and_row_links_keep_filters(triage) -> None:
    client, ids = triage
    page = (await client.get("/inbox?urgency=immediate")).text
    assert _rows(page) == [(f"/inbox?urgency=immediate&item={ids['没有时间的通知']}", True)]
    assert re.search(r'href="/inbox\?urgency=immediate"\s*aria-current="true">即时</a>', page)
    # 收件箱只有待确认和已逾期
    assert "已确认的考试" not in (await client.get("/inbox")).text


async def test_items_page_is_flat_and_rows_keep_status_and_sort(triage) -> None:
    client, _ = triage
    page = (await client.get("/items?status=pending&sort=start")).text
    assert _sections(page) == []
    hrefs = [href for href, _ in _rows(page)]
    assert len(hrefs) == 2
    assert all(href.startswith("/items?status=pending&sort=start&item=") for href in hrefs)
    assert 'aria-label="按状态筛选"' in page and 'name="sort"' in page


async def test_empty_list_shows_empty_states(triage) -> None:
    client, _ = triage
    page = (await client.get("/inbox?urgency=board_only")).text
    assert _rows(page) == []
    assert "当前筛选下没有事务" in page and "清除筛选" in page and "没有选中的事务。" in page
    assert 'class="triage-section-title"' not in page


async def test_archive_lists_ignored_and_expired(triage) -> None:
    client, _ = triage
    page = (await client.get("/archive")).text
    assert "已忽略的活动" in page and "逾期的作业" in page
    assert len(_rows(page)) == 2 and _sections(page) == []
    assert 'name="return_to" value="archive"' in page


async def test_titles_are_escaped(triage) -> None:
    client, ids = triage
    for path in ("/today", f"/inbox?item={ids[HTML_TITLE]}"):
        page = (await client.get(path)).text
        assert HTML_TITLE not in page and ESCAPED_TITLE in page, path
