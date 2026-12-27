"""已读、星标、延后、阅读窗格的页面与接口：跳转、校验、越权、打开即已读、上一条 / 下一条、批量。"""

import html
import re
import secrets
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from note_cue.api import item_routes
from note_cue.api.render import render_page
from note_cue.clock import now_millis, to_local
from note_cue.consts.item_consts import ItemStatus, Urgency
from note_cue.consts.snooze_consts import MAX_SNOOZE_DAYS, MAX_UTC_OFFSET_MINUTES, MIN_UTC_OFFSET_MINUTES
from note_cue.consts.time_consts import MILLIS_PER_DAY, MILLIS_PER_HOUR, MILLIS_PER_MINUTE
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
NOTICE_PATTERN = re.compile(r"data-bulk-notice[^>]*><p>([^<]*)</p>")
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


async def test_custom_snooze_uses_the_device_offset(web: WebEnv) -> None:
    single, bulk = await _add(web, "单条延后"), await _add(web, "批量延后")
    at = (now_millis() // MILLIS_PER_MINUTE) * MILLIS_PER_MINUTE + 2 * MILLIS_PER_DAY
    for offset in (MIN_UTC_OFFSET_MINUTES, -300, 0, 330, MAX_UTC_OFFSET_MINUTES):
        device = timezone(timedelta(minutes=offset))
        until = datetime.fromtimestamp(at / 1000, device).strftime(DATETIME_INPUT_FORMAT)
        form = {"preset": "custom", "until": until, "utc_offset": str(offset)}
        assert (await _post(web, f"/items/{single}/snooze", **form)).status_code == SEE_OTHER
        response = await _post(web, "/items/bulk", scope="items", item_ids=[bulk], action="snooze", **form)
        assert response.status_code == SEE_OTHER
        assert [(await _get(web, item_id)).snoozed_until for item_id in (single, bulk)] == [at, at], offset
    # 没有脚本时按服务端时区，页面上写明是哪个
    zone = web.context.settings.timezone
    page = (await web.client.get("/snoozed")).text
    assert f'data-snooze-zone="{zone}">（{zone} 时间）' in page
    # js/snooze.js 按它限定可选的最晚时间
    assert f'data-max-days="{MAX_SNOOZE_DAYS}"' in page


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
    tomorrow = _until(web, now + MILLIS_PER_DAY)
    too_far = _until(web, now + (MAX_SNOOZE_DAYS + 2) * MILLIS_PER_DAY)
    for bad in (
        {"preset": "someday"},
        {"preset": "custom"},
        {"preset": "custom", "until": "not-a-date"},
        {"preset": "custom", "until": _until(web, now - MILLIS_PER_HOUR)},
        {"preset": "custom", "until": too_far},
        {"preset": "custom", "until": too_far + ":00.000"},
        {"preset": "custom", "until": tomorrow, "utc_offset": str(MIN_UTC_OFFSET_MINUTES - 1)},
        {"preset": "custom", "until": tomorrow, "utc_offset": str(MAX_UTC_OFFSET_MINUTES + 1)},
        {"preset": "custom", "until": tomorrow, "utc_offset": "Asia/Tokyo"},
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


async def _detail_page(web: WebEnv, url: str) -> tuple[dict[str, str], str | None, str | None]:
    """打开详情页，返回（反馈表单的去向字段, 上一条地址, 下一条地址）。"""
    response = await web.client.get(url)
    assert response.status_code == OK, url
    form = next(form for form in re.findall(r"<form.*?</form>", response.text, re.S) if "/feedback" in form)
    fields = dict(re.findall(r'name="(return_\w+)" value="([^"]*)"', form))
    steps = {
        key: re.search(rf'<a [^>]*href="([^"]+)"[^>]*aria-label="{key}"|<a [^>]*aria-label="{key}"[^>]*href="([^"]+)"',
                       response.text)
        for key in ("上一条", "下一条")
    }  # fmt: skip
    previous, following = (html.unescape(m.group(1) or m.group(2)) if m else None for m in steps.values())
    return fields, previous, following


@pytest.mark.parametrize(
    ("query", "kept"),
    [
        ("from=bogus", ""),
        ("from=detail", ""),
        ("from=items&page=0", "?from=items"),
        ("from=items&status=bogus&sort=start", "?from=items&sort=start"),
        ("from=inbox&sort=bogus", "?from=inbox"),
        ("from=inbox&sort=start&urgency=digest", "?from=inbox&urgency=digest"),
        ("from=items&status=pending&page=2", "?from=items&status=pending&page=2"),
        ("from=inbox&prev=0&next=bogus", "?from=inbox"),
    ],
)
async def test_detail_forms_work_with_any_origin_query(web: WebEnv, query: str, kept: str) -> None:
    """详情页能打开，页面上的表单就能提交：不合法的来源参数在渲染时就丢掉。"""
    item_id = await _add(web, "来源参数")
    fields, _, _ = await _detail_page(web, f"/items/{item_id}?{query}")
    fields.pop("return_notice")  # 提示另有用例
    response = await _post(web, f"/items/{item_id}/feedback", verdict="relevant", **fields)
    assert (response.status_code, response.headers["location"]) == (SEE_OTHER, f"/items/{item_id}{kept}")
    assert (await _post(web, f"/items/{item_id}/read", is_read="false", **fields)).status_code == SEE_OTHER


async def test_detail_keeps_neighbors_after_item_leaves_the_origin_list(web: WebEnv, make_user) -> None:
    now = now_millis()
    first, middle, last = [await _add(web, f"第 {day} 天", start_at=now + day * MILLIS_PER_DAY) for day in range(2, 5)]
    foreign = await _add(web, "别人的", user_id=(await make_user()).id)
    around = (f"/items/{first}?from=inbox", f"/items/{last}?from=inbox")
    fields, *steps = await _detail_page(web, f"/items/{middle}?from=inbox")
    assert tuple(steps) == around

    response = await _post(web, f"/items/{middle}/feedback", verdict="irrelevant", **fields)
    assert response.status_code == SEE_OTHER
    fields, *steps = await _detail_page(web, response.headers["location"])
    assert tuple(steps) == around
    # 接着再操作一次，仍然记得
    response = await _post(web, f"/items/{middle}/star", is_starred="true", **fields)
    _, *steps = await _detail_page(web, response.headers["location"])
    assert tuple(steps) == around
    # 还在列表里的按现在的位置算，不看地址里记的；相邻的是别人的或不存在的不显示
    _, *steps = await _detail_page(web, f"/items/{first}?from=inbox&prev={middle}&next={middle}")
    assert steps == [None, f"/items/{last}?from=inbox"]
    _, *steps = await _detail_page(web, f"/items/{middle}?from=inbox&prev={foreign}&next={MISSING_ID}")
    assert steps == [None, None]
    # 提交伪造的越界 id 直接拒绝
    forged = {**fields, "return_prev": "0"}
    assert (await _post(web, f"/items/{middle}/star", is_starred="true", **forged)).status_code == UNPROCESSABLE


@pytest.mark.parametrize("origin", ["from=inbox", "from=items&status=pending", "from=search&q=%E5%94%AF%E4%B8%80"])
async def test_detail_drops_remembered_neighbors_when_alone_in_the_list(web: WebEnv, origin: str) -> None:
    """列表里只剩这一条时没有上一条 / 下一条，不能拿地址里记着的旧值充数。"""
    alone = await _add(web, "唯一一条")
    handled = [await _add(web, f"处理过{index}", status=ItemStatus.IGNORED) for index in range(2)]
    remembered = f"&prev={handled[0]}&next={handled[1]}"
    _, *steps = await _detail_page(web, f"/items/{alone}?{origin}{remembered}")
    assert steps == [None, None]
    # 它自己离开列表之后算不出位置，才用记着的
    async with web.context.session_factory() as session:
        (await session.get(NoticeItem, alone)).status = ItemStatus.IGNORED
        await session.commit()
    _, *steps = await _detail_page(web, f"/items/{alone}?{origin}{remembered}")
    is_search = origin.startswith("from=search")
    assert [step is None for step in steps] == [is_search, is_search]


# ---------------------------------------------------------------- 没有脚本时的结果提示


@pytest.mark.parametrize(
    ("action", "form", "text"),
    [
        ("feedback", {"verdict": "relevant"}, "已确认"),
        ("feedback", {"verdict": "irrelevant"}, "已忽略"),
        ("feedback", {"verdict": "corrected", "title": "改过的标题"}, "已保存修改"),
        ("star", {"is_starred": "true"}, "已加星标"),
        ("star", {"is_starred": "false"}, "已取消星标"),
        ("read", {"is_read": "true"}, "已标为已读"),
        ("read", {"is_read": "false"}, "已标为未读"),
        ("snooze", {"preset": "tomorrow"}, "已延后"),
        ("snooze", {"preset": "none"}, "已取消延后"),
        ("snooze", {"preset": "dismiss"}, "已移出「延后到点」"),
    ],
)
async def test_single_action_shows_result_without_js(web: WebEnv, action: str, form: dict[str, str], text: str) -> None:
    item_id = await _add(web, "提示用的事务")
    for return_to in ("inbox", "detail", "search", "calendar"):
        target = {"return_to": return_to, **({"return_q": "提示"} if return_to == "search" else {})}
        response = await _post(web, f"/items/{item_id}/{action}", return_notice="true", **target, **form)
        assert response.status_code == SEE_OTHER
        page = (await web.client.get(response.headers["location"])).text
        notices = NOTICE_PATTERN.findall(page)
        assert len(notices) == 1 and notices[0].startswith(text), return_to
        # 页面里的链接不带着提示走，免得翻页、换周之后又显示一次；有脚本时不带这个字段，地址里就没有提示
        assert "bulk_notice=" not in page, return_to
        response = await _post(web, f"/items/{item_id}/{action}", **target, **form)
        assert "bulk_notice" not in response.headers["location"], return_to


async def test_unknown_notice_is_not_shown(web: WebEnv) -> None:
    item_id = await _add(web, "不认识的提示")
    for path in (f"/items/{item_id}", "/search", "/calendar", "/inbox"):
        response = await web.client.get(f"{path}?bulk_notice=<b>x</b>")
        assert response.status_code == OK and NOTICE_PATTERN.findall(response.text) == [], path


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
