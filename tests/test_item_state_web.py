"""已读、星标、延后、阅读窗格的页面与接口：跳转、校验、越权、打开即已读、上一条 / 下一条、批量。"""

import re
import secrets

import httpx
import pytest

from note_cue.api import item_routes
from note_cue.api.render import render_page
from note_cue.clock import now_millis, to_local
from note_cue.consts.item_consts import ItemStatus, Urgency
from note_cue.consts.snooze_consts import MAX_SNOOZE_DAYS
from note_cue.consts.time_consts import MILLIS_PER_DAY, MILLIS_PER_HOUR
from note_cue.consts.web_consts import DATETIME_INPUT_FORMAT, HomePage, ReadingPane
from note_cue.model.orm import NoticeItem
from note_cue.service.user_settings_service import UiPreferences
from tests.conftest import WebEnv

GROUP_ID = 900000071
FINGERPRINT_BYTES = 8
MISSING_ID = 2_000_000_000
OK, SEE_OTHER, FORBIDDEN, NOT_FOUND, UNPROCESSABLE = 200, 303, 403, 404, 422
STATE_FORMS = {"star": {"is_starred": "true"}, "read": {"is_read": "true"}, "snooze": {"preset": "tomorrow"}}
PANE_ITEM_PATTERN = re.compile(r'<aside class="mail-pane"[^>]*data-item="(\d+)"')
UNREAD_ROW_PATTERN = re.compile(r"<li [^>]*data-item=\"(\d+)\"[^>]*data-unread")
NAV_INBOX_PATTERN = re.compile(r'href="/inbox"[^>]*>.*?(?:nav-count numeric">(\d+)<|</a>)', re.S)


async def _add(web: WebEnv, title: str, *, user_id: int | None = None, **fields) -> int:
    now = now_millis()
    values = dict(
        summary="",
        category="meeting",
        urgency=Urgency.DIGEST,
        status=ItemStatus.PENDING,
        fingerprint=secrets.token_hex(FINGERPRINT_BYTES),
        group_id=GROUP_ID,
        start_at=now + 3 * MILLIS_PER_DAY,
        gmt_create=now,
        gmt_modified=now - MILLIS_PER_HOUR,
    )
    item = NoticeItem(user_id=user_id or web.owner.id, title=title, **{**values, **fields})
    async with web.context.session_factory() as session:
        session.add(item)
        await session.commit()
        return item.id


async def _get(web: WebEnv, item_id: int) -> NoticeItem:
    async with web.context.session_factory() as session:
        item = await session.get(NoticeItem, item_id)
    assert item is not None
    return item


async def _post(web: WebEnv, path: str, **data) -> httpx.Response:
    return await web.client.post(path, data={"csrf_token": web.csrf, **data})


async def _set_pane(web: WebEnv, pane: ReadingPane) -> None:
    await web.context.user_settings.update_ui_preferences(web.owner.id, UiPreferences(pane, HomePage.TODAY, False))


def _until(web: WebEnv, millis: int) -> str:
    return to_local(millis, web.context.settings.tz).strftime(DATETIME_INPUT_FORMAT)


def _unread_count(page: str) -> int:
    match = NAV_INBOX_PATTERN.search(page)
    assert match
    return int(match.group(1) or 0)


# ---------------------------------------------------------------- 单条接口


async def test_star_read_snooze_and_back(web: WebEnv) -> None:
    item_id = await _add(web, "单条")
    modified = (await _get(web, item_id)).gmt_modified
    back = {"return_to": "inbox", "return_urgency": "digest"}

    response = await _post(web, f"/items/{item_id}/star", is_starred="true", **back)
    assert (response.status_code, response.headers["location"]) == (SEE_OTHER, "/inbox?urgency=digest")
    assert "单条" in (await web.client.get("/starred")).text
    await _post(web, f"/items/{item_id}/star", is_starred="false", **back)
    assert "单条" not in (await web.client.get("/starred")).text

    await _post(web, f"/items/{item_id}/read", is_read="true", **back)
    assert (await _get(web, item_id)).read_at is not None
    assert _unread_count((await web.client.get("/inbox")).text) == 0

    response = await _post(web, f"/items/{item_id}/snooze", preset="tomorrow", **back)
    assert (response.status_code, response.headers["location"]) == (SEE_OTHER, "/inbox?urgency=digest")
    assert "单条" not in (await web.client.get("/inbox")).text
    assert "单条" in (await web.client.get("/snoozed")).text
    # 自己选时间：换到另一个时间，再取消
    at = now_millis() + 2 * MILLIS_PER_DAY
    await _post(web, f"/items/{item_id}/snooze", preset="custom", until=_until(web, at), **back)
    snoozed = await _get(web, item_id)
    assert snoozed.snoozed_until is not None and 0 <= at - snoozed.snoozed_until < MILLIS_PER_HOUR
    await _post(web, f"/items/{item_id}/snooze", preset="none", **back)
    assert "单条" in (await web.client.get("/inbox")).text
    item = await _get(web, item_id)
    assert (item.snoozed_until, item.gmt_modified) == (None, modified)


async def test_state_routes_reject_foreign_forged_and_invalid(web: WebEnv, make_user) -> None:
    foreign = await _add(web, "别人的", user_id=(await make_user()).id)
    own = await _add(web, "自己的")
    archived = await _add(web, "已忽略", status=ItemStatus.IGNORED)
    for action, form in STATE_FORMS.items():
        for item_id in (foreign, MISSING_ID):
            assert (await _post(web, f"/items/{item_id}/{action}", **form)).status_code == NOT_FOUND, action
        forged = await web.client.post(f"/items/{own}/{action}", data={"csrf_token": "forged", **form})
        assert forged.status_code == FORBIDDEN, action
        assert (await _post(web, f"/items/{own}/{action}")).status_code == UNPROCESSABLE, action
        # 去向只认枚举值，不合法时什么都不改
        for bad in ({"return_to": "//evil.example"}, {"return_to": "items", "return_sort": "id;drop"}):
            assert (await _post(web, f"/items/{own}/{action}", **form, **bad)).status_code == UNPROCESSABLE, action
    now = now_millis()
    too_far = _until(web, now + (MAX_SNOOZE_DAYS + 2) * MILLIS_PER_DAY)
    for bad in (
        {"preset": "someday"},
        {"preset": "custom"},
        {"preset": "custom", "until": "not-a-date"},
        {"preset": "custom", "until": _until(web, now - MILLIS_PER_HOUR)},
        {"preset": "custom", "until": too_far},
        {"preset": "custom", "until": too_far + ":00.000"},
    ):
        assert (await _post(web, f"/items/{own}/snooze", **bad)).status_code == UNPROCESSABLE, bad
    assert (await _post(web, f"/items/{archived}/snooze", preset="tomorrow")).status_code == UNPROCESSABLE
    for item_id in (own, foreign, archived):
        item = await _get(web, item_id)
        assert (item.read_at, item.is_starred, item.snoozed_until) == (None, False, None)


# ---------------------------------------------------------------- 打开即已读


async def test_opening_detail_marks_read_and_unread_leaves_it(web: WebEnv) -> None:
    item_id = await _add(web, "看详情")
    assert _unread_count((await web.client.get("/inbox")).text) == 1
    page = await web.client.get(f"/items/{item_id}?from=items&status=pending&sort=start&page=1")
    # 这一页上的计数已经是标记之后的
    assert page.status_code == OK and _unread_count(page.text) == 0
    assert (await _get(web, item_id)).read_at is not None
    # 在详情页标为未读后回到来源列表：留在详情页会马上又变成已读
    detail = {"return_to": "detail", "is_read": "false"}
    response = await _post(web, f"/items/{item_id}/read", **detail, return_from="items", return_status="pending")
    assert response.headers["location"] == "/items?status=pending"
    assert (await _get(web, item_id)).read_at is None
    assert (await _post(web, f"/items/{item_id}/read", **detail)).headers["location"] == "/inbox"
    # 其余操作留在详情页，并带着来源与筛选
    response = await _post(
        web, f"/items/{item_id}/star", is_starred="true", return_to="detail", return_from="items", return_sort="start"
    )
    assert response.headers["location"] == f"/items/{item_id}?from=items&sort=start"


async def test_right_pane_opens_and_marks_read(web: WebEnv) -> None:
    first, second = await _add(web, "甲事务"), await _add(web, "乙事务")
    # 不分屏：列表里没有显示详情，不算读过
    await web.client.get(f"/inbox?item={first}")
    assert (await _get(web, first)).read_at is None
    await _set_pane(web, ReadingPane.RIGHT)
    page = (await web.client.get("/inbox")).text
    assert PANE_ITEM_PATTERN.findall(page) == [] and set(UNREAD_ROW_PATTERN.findall(page)) == {str(first), str(second)}
    page = (await web.client.get(f"/inbox?item={first}")).text
    # 同一页上的行、计数都已经是标记之后的
    assert PANE_ITEM_PATTERN.findall(page) == [str(first)]
    assert UNREAD_ROW_PATTERN.findall(page) == [str(second)] and _unread_count(page) == 1
    # 标为未读后回列表不再打开它
    response = await _post(web, f"/items/{first}/read", is_read="false", return_to="inbox", return_item=str(first))
    assert response.headers["location"] == "/inbox"
    # 不在这一页的不打开，也不标已读
    archived = await _add(web, "归档了", status=ItemStatus.IGNORED)
    await web.client.get(f"/inbox?item={archived}")
    assert (await _get(web, archived)).read_at is None


# ---------------------------------------------------------------- 上一条 / 下一条


async def test_detail_neighbors_follow_the_origin_list(web: WebEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    now = now_millis()
    first = await _add(web, "第二天", start_at=now + 2 * MILLIS_PER_DAY)
    middle = await _add(web, "第三天", start_at=now + 3 * MILLIS_PER_DAY, status=ItemStatus.CONFIRMED)
    last = await _add(web, "第四天", start_at=now + 4 * MILLIS_PER_DAY)
    rendered: list[dict[str, object]] = []

    async def record(request, name, values, *args, **kwargs):
        rendered.append(values)
        return await render_page(request, name, values, *args, **kwargs)

    monkeypatch.setattr(item_routes, "render_page", record)

    async def neighbors(item_id: int, query: str) -> tuple[object, object]:
        assert (await web.client.get(f"/items/{item_id}{query}")).status_code == OK
        return rendered[-1]["previous_href"], rendered[-1]["next_href"]

    assert await neighbors(first, "?from=inbox") == (None, f"/items/{last}?from=inbox")
    today = "?from=today"
    assert await neighbors(middle, today) == (f"/items/{first}{today}", f"/items/{last}{today}")
    filtered = "?from=items&status=pending&sort=start"
    assert await neighbors(first, filtered) == (None, f"/items/{last}{filtered}")
    assert rendered[-1]["back_href"] == "/items?status=pending&sort=start"
    # 不合法的筛选值丢掉，不报错
    assert await neighbors(last, "?from=inbox&urgency=bogus&page=-1") == (f"/items/{first}?from=inbox", None)
    # 没有来源、来源不合法或是日历时没有上一条 / 下一条
    for query in ("", "?from=nowhere", "?from=calendar"):
        assert await neighbors(middle, query) == (None, None), query


# ---------------------------------------------------------------- 批量、阅读窗格


async def test_bulk_state_actions(web: WebEnv) -> None:
    active, archived = await _add(web, "活跃"), await _add(web, "已忽略", status=ItemStatus.IGNORED)
    both = [str(active), str(archived)]
    for form, notice in (
        ({"action": "star"}, "starred"),
        ({"action": "unstar"}, "unstarred"),
        ({"action": "read"}, "marked_read"),
        ({"action": "unread"}, "marked_unread"),
        ({"action": "snooze", "preset": "tomorrow"}, "snoozed"),
        ({"action": "snooze", "preset": "none"}, "unsnoozed"),
    ):
        response = await _post(web, "/items/bulk", scope="items", item_ids=both, return_status="pending", **form)
        assert response.headers["location"] == f"/items?status=pending&bulk_notice={notice}", form
        assert (await web.client.get(response.headers["location"])).status_code == OK
    response = await _post(web, "/items/bulk", scope="archive", item_ids=both[1:], action="snooze", preset="tomorrow")
    assert response.headers["location"] == "/archive?bulk_notice=not_snoozable"
    assert (await _get(web, archived)).snoozed_until is None
    for bad in ({}, {"until": "x"}, {"preset": "someday"}):
        response = await _post(web, "/items/bulk", scope="items", item_ids=both, action="snooze", **bad)
        assert response.status_code == UNPROCESSABLE, bad


async def test_select_modes_by_state(web: WebEnv) -> None:
    unread = await _add(web, "没读过")
    starred = await _add(web, "读过且加星", read_at=now_millis(), is_starred=True)
    for mode, expected in (("unread", unread), ("read", starred), ("starred", starred)):
        page = (await web.client.get(f"/inbox?select={mode}")).text
        assert re.findall(r'class="bulk-check[^>]*value="(\d+)"[^>]*\bchecked>', page) == [str(expected)], mode


async def test_reading_pane_quick_setting(web: WebEnv) -> None:
    await web.context.user_settings.update_ui_preferences(
        web.owner.id, UiPreferences(ReadingPane.NONE, HomePage.INBOX, True)
    )
    response = await _post(web, "/settings/reading-pane", reading_pane="right", return_to="starred")
    assert (response.status_code, response.headers["location"]) == (SEE_OTHER, "/starred")
    preferences = await web.context.user_settings.get_ui_preferences(web.owner.id)
    # 只改阅读窗格，其余外观设置不动
    assert preferences == UiPreferences(ReadingPane.RIGHT, HomePage.INBOX, True)
    assert (await _post(web, "/settings/reading-pane", reading_pane="bottom")).status_code == UNPROCESSABLE
    forged = {"csrf_token": "forged", "reading_pane": "none"}
    assert (await web.client.post("/settings/reading-pane", data=forged)).status_code == FORBIDDEN
    assert await web.context.user_settings.get_ui_preferences(web.owner.id) == preferences


@pytest.mark.parametrize("path", ["/starred", "/snoozed"])
async def test_new_lists_page_like_the_others(web: WebEnv, path: str) -> None:
    until = now_millis() + MILLIS_PER_DAY
    for index in range(3):
        await _add(web, f"分页{index}", is_starred=True, snoozed_until=until + index)
    page = (await web.client.get(f"{path}?page_size=2")).text
    assert "1–2 / 共 3" in page
    response = await web.client.get(f"{path}?page=9&page_size=2")
    assert (response.status_code, response.headers["location"]) == (SEE_OTHER, f"{path}?page_size=2&page=2")
    assert (await web.client.get(f"{path}?page_size=100000")).status_code == UNPROCESSABLE
