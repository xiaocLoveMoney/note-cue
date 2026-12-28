"""手动新建事务：表单校验、频控、归属隔离，以及没有来源群的事务在推送、日历、few-shot、导出里的表现。"""

import html
import json
from collections.abc import Callable
from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import httpx
import pytest
from sqlalchemy import select

from note_cue.api import compose_routes
from note_cue.api.app import create_app
from note_cue.api.forms import MANUAL_ITEM_FIELD_MESSAGES
from note_cue.api.security import WindowRateLimiter
from note_cue.clock import from_local, now_millis, to_local
from note_cue.consts.compose_consts import COMPOSE_MAX_PER_HOUR
from note_cue.consts.item_consts import (
    MAX_ACTION_LENGTH,
    MAX_LOCATION_LENGTH,
    MAX_SUMMARY_LENGTH,
    MAX_TITLE_LENGTH,
    FeedbackVerdict,
    ItemCategory,
    ItemOrigin,
    ItemStatus,
    Urgency,
)
from note_cue.consts.notify_consts import NotifyChannel, NotifyKind
from note_cue.consts.time_consts import MILLIS_PER_DAY, MILLIS_PER_HOUR
from note_cue.consts.web_consts import DATETIME_INPUT_FORMAT
from note_cue.dao import feedback_dao, user_qq_dao
from note_cue.labels import SOURCE_LABELS
from note_cue.manager.notifier import NotifyMessage
from note_cue.model.orm import Feedback, NoticeItem, NotificationLog
from note_cue.service.feedback_service import ItemCorrection
from note_cue.service.manual_item_service import ManualItemDraft
from note_cue.service.notify_service import NotifyService
from tests.conftest import TEST_BASE_URL, WebEnv

COMPOSE = "/items/new"
TITLE = "交实验报告"
XSS = '"><script>alert(1)</script>'
FEW_SHOT_WINDOW = 5
GROUP_ID = 900000001
SELF_ID = 800000011
HTTP_FOUND = 303
HTTP_NO_CONTENT = 204
MANUAL_SOURCE_LABEL = SOURCE_LABELS[ItemOrigin.MANUAL]


@pytest.fixture(autouse=True)
def fresh_limiter(monkeypatch: pytest.MonkeyPatch) -> None:
    """频控器是模块级单例，每个测试的用户 id 又都从 1 开始：各用各的。"""
    monkeypatch.setattr(compose_routes, "compose_limiter", WindowRateLimiter(COMPOSE_MAX_PER_HOUR))


class RecordingNotifier:
    """记录收到的推送。"""

    channel = NotifyChannel.EMAIL

    def __init__(self) -> None:
        self.messages: list[NotifyMessage] = []

    async def send(self, message: NotifyMessage) -> bool:
        self.messages.append(message)
        return True


async def _post(web: WebEnv, **fields: str) -> httpx.Response:
    return await web.client.post(COMPOSE, data={"csrf_token": web.csrf, "title": TITLE, **fields})


async def _items(web: WebEnv) -> list[NoticeItem]:
    async with web.context.session_factory() as session:
        return list(await session.scalars(select(NoticeItem).order_by(NoticeItem.id)))


def _draft(**overrides: object) -> ManualItemDraft:
    values: dict[str, object] = {
        "title": TITLE,
        "category": ItemCategory.OTHER,
        "urgency": Urgency.BOARD_ONLY,
        "start_at": None,
        "deadline_at": None,
        "location": None,
        "action_required": None,
        "summary": "",
    }
    return ManualItemDraft(**{**values, **overrides})


def _input(millis: int, tz: ZoneInfo) -> str:
    return to_local(millis, tz).strftime(DATETIME_INPUT_FORMAT)


# ---------------- 页面与提交 ----------------


async def test_form_page_is_not_taken_for_an_item_id(web: WebEnv) -> None:
    page = await web.client.get(COMPOSE)
    assert page.status_code == 200
    for name in ("title", "category", "urgency", "start_time", "deadline", "location", "action_required", "summary"):
        assert f'name="{name}"' in page.text
    assert 'action="/items/new"' in page.text and "aria-invalid" not in page.text


async def test_create_saves_every_field_and_opens_detail(web: WebEnv) -> None:
    before = now_millis()
    response = await _post(
        web,
        title=f"  {TITLE}  ",
        category=ItemCategory.DEADLINE,
        urgency=Urgency.DIGEST,
        start_time="2030-05-06T09:30",
        deadline="2030-05-08T18:00",
        location="A301",
        action_required="带纸质版",
        summary="第一行\r\n第二行",
        return_to="inbox",
    )
    assert response.status_code == HTTP_FOUND
    (item,) = await _items(web)
    assert response.headers["location"] == f"/items/{item.id}?from=inbox"
    tz = web.context.settings.tz
    assert (item.user_id, item.title, item.category, item.urgency) == (
        web.owner.id,
        TITLE,
        ItemCategory.DEADLINE,
        Urgency.DIGEST,
    )
    assert item.start_at == from_local(datetime(2030, 5, 6, 9, 30), tz)
    assert item.deadline_at == from_local(datetime(2030, 5, 8, 18, 0), tz)
    assert (item.location, item.action_required, item.summary) == ("A301", "带纸质版", "第一行\n第二行")
    assert (item.status, item.is_relevant, item.confidence) == (ItemStatus.CONFIRMED, True, 1.0)
    assert item.group_id is None and item.origin == ItemOrigin.MANUAL
    assert item.read_at is not None and item.read_at >= before
    assert item.snoozed_until is None and not item.is_starred
    detail = await web.client.get(response.headers["location"])
    assert detail.status_code == 200 and TITLE in detail.text


async def test_window_submit_creates_without_rendering_detail(web: WebEnv) -> None:
    """小窗（``in_place``）新建成功只回 204：不跳转，浏览器就不会为看不到的详情页再请求一次。"""
    response = await _post(web, in_place="true", return_to="inbox")
    assert (response.status_code, response.content) == (HTTP_NO_CONTENT, b"")
    assert "location" not in response.headers
    (item,) = await _items(web)
    assert (item.title, item.user_id) == (TITLE, web.owner.id)


async def test_window_submit_failures_still_return_the_form(web: WebEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    """校验失败、超过频控、CSRF 不对时与整页提交一样，小窗靠返回的表单保留已填内容。"""
    invalid = await _post(web, in_place="true", title="", location="A301")
    assert invalid.status_code == 422
    assert "data-compose-form" in invalid.text and 'value="A301"' in invalid.text
    monkeypatch.setattr(compose_routes, "compose_limiter", WindowRateLimiter(0))
    limited = await _post(web, in_place="true")
    assert limited.status_code == 429 and "data-compose-form" in limited.text
    forged = await web.client.post(COMPOSE, data={"csrf_token": "forged", "title": TITLE, "in_place": "true"})
    assert forged.status_code == 403
    assert await _items(web) == []


async def test_only_title_is_required(web: WebEnv) -> None:
    response = await _post(web)
    (item,) = await _items(web)
    assert response.headers["location"] == f"/items/{item.id}"
    assert (item.start_at, item.deadline_at, item.location, item.action_required) == (None,) * 4
    assert (item.category, item.urgency, item.summary) == (ItemCategory.OTHER, Urgency.BOARD_ONLY, "")


async def test_deadline_before_start_is_allowed_like_correction(web: WebEnv) -> None:
    response = await _post(web, start_time="2030-05-08T09:00", deadline="2030-05-01T09:00")
    assert response.status_code == HTTP_FOUND


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("title", ""),
        ("title", "   "),
        ("title", "长" * (MAX_TITLE_LENGTH + 1)),
        ("location", "长" * (MAX_LOCATION_LENGTH + 1)),
        ("action_required", "长" * (MAX_ACTION_LENGTH + 1)),
        ("summary", "长" * (MAX_SUMMARY_LENGTH + 1)),
        ("start_time", "2030-02-30T10:00"),
        ("start_time", "0001-01-01T00:00"),
        ("deadline", "明天"),
        ("deadline", "2030-05-06T09:30:00"),
        ("category", "party"),
        ("urgency", "即时"),
    ],
)
async def test_invalid_field_is_explained_and_input_kept(web: WebEnv, field: str, value: str) -> None:
    kept = {"title": TITLE, "location": XSS, "summary": "\n首行空着", "return_to": "today"}
    response = await _post(web, **{**kept, field: value})
    assert response.status_code == 422
    assert await _items(web) == []
    message = MANUAL_ITEM_FIELD_MESSAGES[field][1]
    assert f'id="{field}-error" role="alert">{message}' in response.text
    assert response.text.count('aria-invalid="true"') == 1
    assert "<script>alert" not in response.text
    text = html.unescape(response.text)
    for name, content in kept.items():
        if name != field:
            assert content in text
    if field not in ("category", "urgency"):
        assert value in text
    assert 'name="return_to" value="today"' in response.text


async def test_all_invalid_fields_are_reported_together(web: WebEnv) -> None:
    response = await _post(web, title="", start_time="x", location="长" * (MAX_LOCATION_LENGTH + 1))
    assert response.text.count('aria-invalid="true"') == 3


async def test_summary_counts_line_break_as_one_character(web: WebEnv) -> None:
    half = MAX_SUMMARY_LENGTH // 2
    summary = "\r\n".join("字" for _ in range(half)) + "尾"
    assert len(summary.replace("\r\n", "\n")) == MAX_SUMMARY_LENGTH
    assert (await _post(web, summary=summary)).status_code == HTTP_FOUND


async def test_origin_decides_cancel_link_and_is_whitelisted(web: WebEnv) -> None:
    page = await web.client.get(COMPOSE, params={"from": "calendar"})
    assert 'name="return_to" value="calendar"' in page.text and 'href="/calendar"' in page.text
    for raw in ("https://evil.example", "detail", "x" * 500):
        page = await web.client.get(COMPOSE, params={"from": raw})
        assert page.status_code == 200 and 'name="return_to" value="detail"' in page.text
        assert "evil.example" not in page.text
    assert (await _post(web, return_to="https://evil.example")).status_code == 422
    assert await _items(web) == []


async def test_csrf_and_login_are_required(web: WebEnv) -> None:
    assert (await web.client.post(COMPOSE, data={"title": TITLE, "csrf_token": "wrong"})).status_code == 403
    # 缺 token 时在参数校验那一步就被挡下
    assert (await web.client.post(COMPOSE, data={"title": TITLE})).status_code == 422
    web.client.cookies.clear()
    for response in (await web.client.get(COMPOSE), await _post(web)):
        assert response.status_code == HTTP_FOUND and response.headers["location"].startswith("/login")
    assert await _items(web) == []


async def test_rate_limit_is_per_user_and_keeps_input(
    web: WebEnv, make_user: Callable, login_as: Callable, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(compose_routes, "compose_limiter", WindowRateLimiter(1))
    # 填错的提交不占次数
    assert (await _post(web, title="")).status_code == 422
    assert (await _post(web)).status_code == HTTP_FOUND
    limited = await _post(web, title="第二条", location="B202")
    assert limited.status_code == 429
    assert "第二条" in limited.text and "B202" in limited.text and 'class="form-error" role="alert"' in limited.text
    assert len(await _items(web)) == 1
    other = await make_user()
    csrf = await login_as(web.client, other)
    response = await web.client.post(COMPOSE, data={"csrf_token": csrf, "title": TITLE})
    assert response.status_code == HTTP_FOUND


# ---------------- 隔离 ----------------


async def test_item_belongs_to_creator_only(web: WebEnv, make_user: Callable, login_as: Callable) -> None:
    location = (await _post(web, start_time="2030-05-06T09:30")).headers["location"]
    other = await make_user()
    transport = httpx.ASGITransport(app=create_app(web.context))
    async with httpx.AsyncClient(transport=transport, base_url=TEST_BASE_URL) as client:
        await login_as(client, other)
        assert (await client.get(location)).status_code == 404
        assert TITLE not in (await client.get("/items")).text
    assert TITLE not in (await web.context.calendar.build_ics(other.id)).decode()
    exported = await web.context.account_data.export(other)
    assert exported["items"] == []


async def test_other_users_qq_is_rejected_and_own_qq_is_carried(web: WebEnv) -> None:
    async with web.context.session_factory() as session:
        account = await user_qq_dao.ensure_account(session, web.owner.id, SELF_ID, now_millis())
        seq = str(account.seq)
        await session.commit()
    page = await web.client.get(COMPOSE, params={"qq": seq, "from": "items"})
    assert f'name="return_qq" value="{seq}"' in page.text and f'href="/items?qq={seq}"' in page.text
    location = (await _post(web, return_qq=seq, return_to="items")).headers["location"]
    assert parse_qs(urlsplit(location).query) == {"qq": [seq], "from": ["items"]}
    missing = str(int(seq) + 1)
    assert (await _post(web, return_qq=missing)).status_code == 404
    assert len(await _items(web)) == 1
    # 手动事务不来自任何 QQ
    assert TITLE not in (await web.client.get("/items", params={"qq": seq})).text


# ---------------- 推送、日历、few-shot、导出 ----------------


async def test_creation_queues_no_push(web: WebEnv) -> None:
    soon = now_millis() + 2 * MILLIS_PER_HOUR
    await _post(web, urgency=Urgency.IMMEDIATE, start_time=_input(soon, web.context.settings.tz))
    async with web.context.session_factory() as session:
        assert list(await session.scalars(select(NotificationLog))) == []


async def test_reminder_is_sent_and_names_manual_source(web: WebEnv) -> None:
    owner_id = web.owner.id
    await web.context.manual_items.create(owner_id, _draft(start_at=now_millis() + 2 * MILLIS_PER_HOUR))
    notifier = RecordingNotifier()
    service = NotifyService(web.context.session_factory, [notifier], web.context.settings.tz)
    assert await service.retry_failed(owner_id) == 0
    assert await service.send_reminders(owner_id) == 1
    (message,) = notifier.messages
    assert message.kind == NotifyKind.REMINDER
    assert message.body.endswith(f"来源：{MANUAL_SOURCE_LABEL}")
    assert message.mail_body.endswith(f"来源: {MANUAL_SOURCE_LABEL}")
    assert MANUAL_SOURCE_LABEL in message.mail_html and "None" not in message.mail_html
    preview = await service.preview_context(owner_id)
    assert preview["items"][0]["fields"][-1] == ("来源", MANUAL_SOURCE_LABEL)


async def test_shown_in_calendar_page_and_ics(web: WebEnv) -> None:
    tz = web.context.settings.tz
    start = now_millis() + 3 * MILLIS_PER_DAY
    await web.context.manual_items.create(web.owner.id, _draft(start_at=start))
    await web.context.manual_items.create(web.owner.id, _draft(title="只有截止", deadline_at=start))
    ics = (await web.context.calendar.build_ics(web.owner.id)).decode()
    assert ics.count("BEGIN:VEVENT") == 2 and TITLE in ics
    page = await web.client.get("/calendar", params={"date": to_local(start, tz).date().isoformat()})
    assert page.status_code == 200 and TITLE in page.text and "只有截止" in page.text


async def test_list_pages_render_manual_item(web: WebEnv) -> None:
    await web.context.manual_items.create(web.owner.id, _draft(start_at=now_millis() + MILLIS_PER_HOUR))
    for path in ("/today", "/items"):
        page = await web.client.get(path)
        assert page.status_code == 200 and TITLE in page.text


async def test_feedback_on_manual_item_is_not_a_few_shot_example(web: WebEnv) -> None:
    owner_id, now = web.owner.id, now_millis()
    async with web.context.session_factory() as session:
        item = NoticeItem(
            user_id=owner_id,
            title="群里来的",
            category=ItemCategory.MEETING,
            urgency=Urgency.DIGEST,
            fingerprint="f",
            group_id=GROUP_ID,
            gmt_create=now,
            gmt_modified=now,
        )
        session.add(item)
        await session.commit()
        group_item_id = item.id
    await web.context.feedback.submit(owner_id, group_item_id, FeedbackVerdict.RELEVANT)
    correction = ItemCorrection("改过的标题", None, None, None, None)
    # 手动事务的反馈比窗口还多，也不能把群消息的样例挤出去
    for _ in range(FEW_SHOT_WINDOW):
        manual_id = await web.context.manual_items.create(owner_id, _draft())
        await web.context.feedback.submit(owner_id, manual_id, FeedbackVerdict.CORRECTED, correction)
    async with web.context.session_factory() as session:
        recent = await feedback_dao.list_recent(session, owner_id, FEW_SHOT_WINDOW)
        total = len(list(await session.scalars(select(Feedback))))
    assert [feedback.item_id for feedback in recent] == [group_item_id]
    assert total == FEW_SHOT_WINDOW + 1


async def test_export_includes_manual_item(web: WebEnv) -> None:
    tomorrow = now_millis() + int(timedelta(days=1).total_seconds() * 1000)
    await web.context.manual_items.create(web.owner.id, _draft(deadline_at=tomorrow, summary="备注"))
    payload = json.loads(json.dumps(await web.context.account_data.export(web.owner), ensure_ascii=False))
    (item,) = payload["items"]
    assert (item["title"], item["summary"], item["deadline_at"]) == (TITLE, "备注", tomorrow)
    assert item["group_id"] is None and item["qq_seqs"] == []


@pytest.mark.parametrize("character", ["\x00", "\x07", "\x1b", "\x7f", "\x9f"])
@pytest.mark.parametrize("field", ["title", "location", "action_required", "summary"])
async def test_control_characters_are_rejected(web: WebEnv, field: str, character: str) -> None:
    """NUL 写不进 PostgreSQL 的文本列，其他控制字符也不该出现在这些栏里：新建返回 422，纠正返回 400，都不落库。"""
    text = f"前{character}后"
    form = {"csrf_token": web.csrf, "title": TITLE}
    created = await web.client.post(COMPOSE, data={**form, field: text})
    assert created.status_code == 422
    async with web.context.session_factory() as session:
        assert await session.scalar(select(NoticeItem.id)) is None
    if field == "summary":
        return
    location = (await web.client.post(COMPOSE, data=form)).headers["location"]
    corrected = await web.client.post(f"{location}/feedback", data={**form, "verdict": "corrected", field: text})
    assert corrected.status_code == 400
    async with web.context.session_factory() as session:
        assert await session.scalar(select(Feedback.id)) is None


async def test_multiline_summary_keeps_line_breaks_and_tabs(web: WebEnv) -> None:
    form = {"csrf_token": web.csrf, "title": TITLE, "summary": "第一行\r\n\t第二行"}
    assert (await web.client.post(COMPOSE, data=form)).status_code == HTTP_FOUND
    async with web.context.session_factory() as session:
        assert await session.scalar(select(NoticeItem.summary)) == "第一行\n\t第二行"


async def test_search_rejects_nul(web: WebEnv) -> None:
    assert (await web.client.get("/search", params={"q": "a\x00b"})).status_code == 422
    assert (await web.client.get("/search", params={"q": "a b"})).status_code == 200
    location = (await web.client.post(COMPOSE, data={"csrf_token": web.csrf, "title": TITLE})).headers["location"]
    assert (await web.client.get(f"{location}?from=search&q=a%00b")).status_code == 200
