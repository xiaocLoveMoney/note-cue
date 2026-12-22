"""聚焦板式的列表页（今天 / 收件箱 / 全部事务 / 已归档）、右栏与搜索结果页的渲染。"""

import html
import re
import secrets
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest

from note_cue.api.app import create_app
from note_cue.app_context import build_context
from note_cue.clock import now_millis, to_local
from note_cue.config import Settings
from note_cue.consts.agenda_consts import WEEKDAY_TEXTS
from note_cue.consts.item_consts import ItemStatus, Urgency
from note_cue.consts.time_consts import MILLIS_PER_DAY, MILLIS_PER_MINUTE
from note_cue.model.orm import GroupInfo, NoticeItem
from tests.fakes import ScriptedCompleter
from tests.test_web import _login, ensure_owner

SECRET_BYTES = 24
CREDENTIAL_FIELDS = ("dashboard_password", "session_secret", "calendar_token")
GROUP_ID = 900000001
CSRF_PATTERN = re.compile(r'name="csrf_token" value="([^"]+)"')
ROW_PATTERN = re.compile(r'<li class="agenda-row[^"]*" data-status="(\w+)".*?</li>', re.S)
RETURN_TO_PATTERN = re.compile(r'name="return_to" value="(\w+)"')
HEADING_PATTERN = re.compile(r'<h2 class="agenda-heading">([^<]+)</h2>')
HTML_TITLE = "<b>期末</b>考试"
MINUTES_AHEAD = 10
LATER_DAYS = 30
OVERDUE_DAYS = 2
TIMELINE_DAYS = 14
MIN_MONTH_CELLS = 28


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
        "undated": _item("程序设计竞赛报名", now, category="activity"),
        "ignored": _item("无关的广告", now, category="other", status=ItemStatus.IGNORED),
    }


@pytest.fixture
async def focus_web(tmp_path: Path, database_url: str, session_factory):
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
            yield client, ids, settings
    finally:
        await context.close()


def _rows(page: str) -> list[str]:
    return [match.group(0) for match in ROW_PATTERN.finditer(page)]


def _row_of(page: str, item_id: int) -> str:
    return next(row for row in _rows(page) if f'href="/items/{item_id}?' in row)


async def test_today_groups_subtitle_and_rows(focus_web) -> None:
    client, ids, settings = focus_web
    page = (await client.get("/today")).text
    # 「今天」「明天」没有事务也保留并显示「暂无安排」；「本周」为空就不出现
    assert HEADING_PATTERN.findall(page) == ["已逾期", "今天", "明天", "之后", "无日期"]
    assert page.count("暂无安排") == 1
    local = to_local(now_millis(), settings.tz)
    assert f"{local.month}月{local.day}日 周{WEEKDAY_TEXTS[local.weekday()]} · 2 件事需要你处理" in page
    assert set(RETURN_TO_PATTERN.findall(page)) == {"today"}
    # 已逾期行用危险色胶囊；已确认的事务标题前有已确认标记，且不再给「确认」按钮
    assert 'data-tone="danger"' in _row_of(page, ids["overdue"])
    today_row = _row_of(page, ids["today"])
    assert "改期 1" in today_row and "A301" in today_row and 'data-category="meeting"' in today_row
    confirmed = _row_of(page, ids["confirmed"])
    assert re.search(r'class="row-confirmed" data-confirmed-mark', confirmed) and 'value="relevant"' not in confirmed
    # 待确认的行：行尾有「确认」「忽略」，确认后留在「今天」、忽略后收走
    pending = _row_of(page, ids["undated"])
    assert (
        'data-vanish="irrelevant"' in pending
        and pending.count('value="relevant"') == 1
        and 'value="irrelevant"' in pending
    )
    assert "班级通知群" in pending and "无明确时间" in pending
    assert f'href="/items/{ids["ignored"]}?' not in page


async def test_week_strip_and_rail(focus_web) -> None:
    client, ids, settings = focus_web
    page = (await client.get("/today")).text
    local = to_local(now_millis(), settings.tz)
    assert page.count('class="week-day"') == len(WEEKDAY_TEXTS)
    assert f'href="/calendar?date={local.date().isoformat()}" aria-current="date"' in page
    assert "下一件事" in page and f'class="rail-next-name" href="/items/{ids["today"]}?from=today"' in page
    assert 'class="countdown-value"' in page
    assert f"未来 {TIMELINE_DAYS} 天" in page and page.count('class="timeline-day"') == TIMELINE_DAYS
    assert f"{local.year}年{local.month}月" in page
    assert page.count('class="mini-day') >= MIN_MONTH_CELLS and '<td class="mini-day" aria-current="date">' in page
    assert "已收消息 0 · 今日模型调用 0 · $0.0000" in page


async def test_inbox_only_pending_and_urgency_filter(focus_web) -> None:
    client, ids, _ = focus_web
    page = (await client.get("/inbox")).text
    assert f'href="/items/{ids["confirmed"]}?' not in page
    assert "4 件待确认" in page and set(RETURN_TO_PATTERN.findall(page)) == {"inbox"}
    assert 'href="/inbox?urgency=immediate"' in page and 'class="week-strip"' in page
    filtered = (await client.get("/inbox?urgency=immediate")).text
    assert "1 件待确认 · 只看" in filtered
    assert _rows(filtered) == [_row_of(filtered, ids["later"])]
    assert re.search(r'href="/inbox"[^>]*data-state="inactive">全部', filtered)


async def test_items_filters_sort_and_pager(focus_web) -> None:
    client, ids, _ = focus_web
    page = (await client.get("/items?page_size=2")).text
    assert HEADING_PATTERN.findall(page) == [] and 'class="week-strip"' not in page
    assert len(_rows(page)) == 2 and set(RETURN_TO_PATTERN.findall(page)) == {"items"}
    assert "第 1 / 3 页" in page and 'href="/items?page_size=2&amp;page=2"' in page
    assert 'href="/items?page_size=2&amp;status=confirmed"' in page
    assert "data-autosubmit" in page and "data-js-hidden" in page and 'action="/items"' in page
    filtered = (await client.get("/items?status=ignored&sort=start")).text
    assert '<input type="hidden" name="status" value="ignored">' in filtered
    assert '<option value="start" selected>' in filtered
    assert _rows(filtered) == [_row_of(filtered, ids["ignored"])]
    # 页码超过总页数：重定向到最后一页
    beyond = await client.get("/items?status=expired&page=2")
    assert beyond.status_code == 303
    assert beyond.headers["location"] == "/items?status=expired&sort=created&page_size=20&page=1"


async def test_archive_has_badges_instead_of_checks(focus_web) -> None:
    client, ids, _ = focus_web
    page = (await client.get("/archive")).text
    rows = _rows(page)
    assert sorted(rows) == sorted([_row_of(page, ids["ignored"]), _row_of(page, ids["overdue"])])
    assert all('class="check' not in row and "pk-badge" in row for row in rows)
    assert set(RETURN_TO_PATTERN.findall(page)) == {"archive"}
    # 已忽略的不再给「忽略」，已过期的仍可确认或忽略
    assert 'value="irrelevant"' not in _row_of(page, ids["ignored"])
    assert 'value="irrelevant"' in _row_of(page, ids["overdue"])
    assert "下一件事" in page


async def test_search_results_and_empty_states(focus_web) -> None:
    client, ids, _ = focus_web
    page = (await client.get("/search", params={"q": "竞赛"})).text
    assert "「竞赛」" in page and "共 1 条" in page
    assert "pk-badge" in _row_of(page, ids["undated"]) and set(RETURN_TO_PATTERN.findall(page)) == {"search"}
    missing = (await client.get("/search", params={"q": "不存在的词"})).text
    assert "没有找到与「不存在的词」相关的事务" in missing and not _rows(missing)
    blank = (await client.get("/search")).text
    assert "输入标题或摘要里的词" in blank and not _rows(blank)


async def test_titles_and_keywords_are_escaped(focus_web) -> None:
    client, _, _ = focus_web
    escaped = html.escape(HTML_TITLE, quote=False)
    for path in ("/today", "/inbox", "/items", "/search?q=期末"):
        page = (await client.get(path)).text
        assert HTML_TITLE not in page and escaped in page, path
    keyword = "<i>x</i>"
    page = (await client.get("/search", params={"q": keyword})).text
    assert keyword not in page and html.escape(keyword, quote=False) in page
