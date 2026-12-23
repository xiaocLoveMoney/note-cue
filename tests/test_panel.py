"""侧边面板 ``/panel``：内容、翻月的宽松解析、QQ 筛选、隔离与登录要求。"""

import re
from datetime import date

import pytest
from sqlalchemy import update

from note_cue.clock import now_millis, to_local
from note_cue.consts.calendar_view_consts import MAX_CALENDAR_YEAR, MIN_CALENDAR_YEAR
from note_cue.consts.item_consts import ItemCategory, Urgency
from note_cue.consts.time_consts import MILLIS_PER_DAY, MILLIS_PER_HOUR
from note_cue.consts.web_consts import UPCOMING_TIMELINE_DAYS
from note_cue.dao import user_qq_dao
from note_cue.model.orm import NoticeItem
from note_cue.service.manual_item_service import ManualItemDraft
from tests.conftest import WebEnv
from tests.test_account_export import add_item

PANEL = "/panel"
SELF_IDS = (800000011, 800000022)
MONTH_TITLE_PATTERN = re.compile(r'id="rail-month-title">([^<]+)<')


def _draft(title: str, start_at: int) -> ManualItemDraft:
    return ManualItemDraft(title, ItemCategory.EXAM, Urgency.BOARD_ONLY, start_at, None, "A301", None, "")


def _month_title(text: str) -> str:
    match = MONTH_TITLE_PATTERN.search(text)
    assert match is not None
    return match.group(1)


async def test_panel_shows_next_item_timeline_and_month(web: WebEnv) -> None:
    now = now_millis()
    await web.context.manual_items.create(web.owner.id, _draft("后面那件", now + 2 * MILLIS_PER_DAY))
    next_id = await web.context.manual_items.create(web.owner.id, _draft("<b>最近</b>", now + 3 * MILLIS_PER_HOUR))
    response = await web.client.get(PANEL)
    assert response.status_code == 200
    body = response.text.split("data-panel-body", 1)[1]
    assert f'href="/items/{next_id}?from=calendar"' in body
    assert "&lt;b&gt;最近&lt;/b&gt;" in body and "<b>最近" not in body and "后面那件" not in body
    assert body.count('class="timeline-day"') == UPCOMING_TIMELINE_DAYS
    today = to_local(now, web.context.settings.tz).date()
    assert f'href="/calendar?date={today.isoformat()}"' in body
    assert "已收消息" in body


async def test_empty_panel(web: WebEnv) -> None:
    response = await web.client.get(PANEL)
    assert response.status_code == 200 and "接下来没有带时间的事务" in response.text


async def test_month_navigation_stays_on_panel(web: WebEnv) -> None:
    text = (await web.client.get(PANEL, params={"month": "2030-01"})).text
    assert "2030" in _month_title(text)
    assert 'href="/panel?month=2029-12"' in text and 'href="/panel?month=2030-02"' in text
    assert 'href="/panel"' in text and "回到本月" in text


@pytest.mark.parametrize(
    "raw",
    ["", "2030-13", "2030-00", "2030-1", "abc", "2030-01-01", "２０３０-01", "x" * 500]
    + [f"{MIN_CALENDAR_YEAR - 1}-12", f"{MAX_CALENDAR_YEAR + 1}-01"],
)
async def test_invalid_month_falls_back_to_current(web: WebEnv, raw: str) -> None:
    response = await web.client.get(PANEL, params={"month": raw})
    assert response.status_code == 200
    today: date = to_local(now_millis(), web.context.settings.tz).date()
    assert str(today.year) in _month_title(response.text) and "回到本月" not in response.text


async def test_qq_filter_and_unknown_qq(web: WebEnv) -> None:
    owner_id, now = web.owner.id, now_millis()
    async with web.context.session_factory() as session:
        accounts = [await user_qq_dao.ensure_account(session, owner_id, self_id, now) for self_id in SELF_IDS]
        seqs = [account.seq for account in accounts]
        for index, account in enumerate(accounts):
            await add_item(session, owner_id, f"事务{index}", [account.id])
        await session.commit()
    async with web.context.session_factory() as session:
        await session.execute(update(NoticeItem).values(start_at=now + MILLIS_PER_DAY))
        await session.commit()
    for index, seq in enumerate(seqs):
        text = (await web.client.get(PANEL, params={"qq": seq, "month": "2030-01"})).text
        body = text.split("data-panel-body", 1)[1]
        assert f"事务{index}" in body and f"事务{1 - index}" not in body
        # 翻月与日期链接都带着当前的 QQ
        assert re.search(rf'href="/panel\?[^"]*qq={seq}[^"]*month=2030-02|month=2030-02[^"]*qq={seq}', body)
        assert f"qq={seq}" in body.split("mini-day-link", 1)[1]
    assert (await web.client.get(PANEL, params={"qq": max(seqs) + 1})).status_code == 404


async def test_other_users_items_are_hidden_and_login_required(web: WebEnv, make_user) -> None:
    other = await make_user()
    await web.context.manual_items.create(other.id, _draft("别人的事", now_millis() + MILLIS_PER_HOUR))
    assert "别人的事" not in (await web.client.get(PANEL)).text
    web.client.cookies.clear()
    response = await web.client.get(PANEL)
    assert response.status_code == 303 and response.headers["location"].startswith("/login")
