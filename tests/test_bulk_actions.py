"""事务列表的批量处理：服务端勾选渲染、批量确认 / 忽略、选择全部按条件重算、撤销、few-shot 隔离、跳转参数、CSP。"""

import re
import secrets
from collections.abc import Callable
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from sqlalchemy import select

from note_cue.api import item_routes
from note_cue.api.app import create_app
from note_cue.api.render import HTTP_TOO_MANY_REQUESTS, MAX_ITEM_ID
from note_cue.api.security import WindowRateLimiter
from note_cue.app_context import build_context
from note_cue.clock import now_millis
from note_cue.consts.bulk_consts import BULK_UNDO_WINDOW_SECONDS, MAX_BULK_ITEMS, FeedbackSource
from note_cue.consts.item_consts import ItemStatus, Urgency
from note_cue.consts.time_consts import MILLIS_PER_DAY, MILLIS_PER_SECOND
from note_cue.consts.web_consts import HomePage, ListScope, ReadingPane
from note_cue.dao import feedback_dao
from note_cue.model.orm import BulkBatch, Feedback, NoticeItem
from note_cue.service import bulk_service
from note_cue.service.user_settings_service import UiPreferences
from tests.fakes import create_user, login_as
from tests.test_web import EXTERNAL_RESOURCE_PATTERN, INLINE_SCRIPT_PATTERN, INLINE_STYLE_PATTERN, _login, _settings

GROUP_ID = 900000051
FINGERPRINT_BYTES = 8
FUTURE_DAYS = 3
CSRF_PATTERN = re.compile(r'name="csrf_token" value="([^"]+)"')
CHECKED_PATTERN = re.compile(r'<input type="checkbox" class="bulk-check[^>]*value="(\d+)"[^>]*\bchecked>')
CHECK_PATTERN = re.compile(r'<input type="checkbox" class="bulk-check[^>]*value="(\d+)"[^>]*form="bulk-form"')
SEE_OTHER = 303
NOT_FOUND = 404
FORBIDDEN = 403
UNPROCESSABLE = 422
FEW_SHOT_WINDOW = 50
SMALL_LIMIT = 2


def _item(title: str, now: int, **fields) -> NoticeItem:
    values = dict(
        category="meeting",
        urgency=Urgency.DIGEST,
        status=ItemStatus.PENDING,
        fingerprint=secrets.token_hex(FINGERPRINT_BYTES),
        group_id=GROUP_ID,
        start_at=now + FUTURE_DAYS * MILLIS_PER_DAY,
        source_text=f"{title} 的原文",
        gmt_create=now,
        gmt_modified=now,
    )
    return NoticeItem(title=title, **{**values, **fields})


@pytest.fixture
async def web(tmp_path: Path, database_url: str, session_factory):
    context = build_context(_settings(tmp_path, database_url=database_url), completer=None, notifiers=[])
    transport = httpx.ASGITransport(app=create_app(context))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)
        yield client, context
    await context.close()


async def _add(context, *items: NoticeItem, user_id: int | None = None) -> list[int]:
    """插入事务；不指定用户时归已登录的 owner。"""
    async with context.session_factory() as session:
        for item in items:
            item.user_id = user_id if user_id is not None else context.operator_id
        session.add_all(items)
        await session.commit()
        return [item.id for item in items]


async def _states(context, ids: list[int]) -> dict[int, str]:
    async with context.session_factory() as session:
        rows = await session.execute(select(NoticeItem.id, NoticeItem.status).where(NoticeItem.id.in_(ids)))
        return {row.id: row.status for row in rows}


async def _feedbacks(context) -> list[Feedback]:
    async with context.session_factory() as session:
        return list(await session.scalars(select(Feedback).order_by(Feedback.id)))


async def _csrf(client: httpx.AsyncClient, path: str = "/today") -> str:
    return CSRF_PATTERN.search((await client.get(path)).text).group(1)


async def _bulk(client: httpx.AsyncClient, action: str, scope: str, ids: list[int], **extra) -> httpx.Response:
    data = {"csrf_token": await _csrf(client), "action": action, "scope": scope, "item_ids": [str(i) for i in ids]}
    return await client.post("/items/bulk", data={**data, **extra})


def _query(response: httpx.Response) -> dict[str, list[str]]:
    return parse_qs(urlsplit(response.headers["location"]).query)


async def _seed_mixed(context) -> dict[str, int]:
    now = now_millis()
    ids = await _add(
        context,
        _item("待确认一", now),
        _item("待确认二", now, urgency=Urgency.IMMEDIATE),
        _item("已确认一", now, status=ItemStatus.CONFIRMED),
    )
    return dict(zip(("pending_a", "pending_b", "confirmed"), ids, strict=True))


# ---- 频控 ----


async def test_rate_limit_is_per_user_and_shared_with_undo(
    web, make_user: Callable, login_as: Callable, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, context = web
    monkeypatch.setattr(item_routes, "bulk_limiter", WindowRateLimiter(1))
    ids = await _seed_mixed(context)
    # 校验没通过的提交不占次数
    assert (
        await _bulk(client, "snooze", "today", [ids["pending_a"]], preset="custom", until="bogus")
    ).status_code == 422
    done = await _bulk(client, "irrelevant", "today", [ids["pending_a"]])
    batch_id = _query(done)["bulk"][0]
    limited = await _bulk(client, "irrelevant", "today", [ids["pending_b"]])
    undo = {"csrf_token": await _csrf(client), "batch_id": batch_id, "scope": "today"}
    limited_undo = await client.post("/items/bulk/undo", data=undo)
    for response in (limited, limited_undo):
        assert response.status_code == HTTP_TOO_MANY_REQUESTS
        # js/live.js 从 .error-message 取说明
        assert re.search(r'error-message">批量操作太频繁了[^<]*没有执行', response.text)
    states = await _states(context, list(ids.values()))
    assert (states[ids["pending_a"]], states[ids["pending_b"]]) == (ItemStatus.IGNORED, ItemStatus.PENDING)
    other = await make_user()
    [others_item] = await _add(context, _item("别人的", now_millis()), user_id=other.id)
    csrf = await login_as(client, other)
    form = {"csrf_token": csrf, "action": "read", "scope": "today", "item_ids": str(others_item)}
    assert (await client.post("/items/bulk", data=form)).status_code == 303


# ---- 服务端勾选渲染（?select=） ----


@pytest.mark.parametrize("pane", list(ReadingPane))
async def test_select_param_renders_checked_boxes(web, pane) -> None:
    client, context = web
    await context.user_settings.update_ui_preferences(context.operator_id, UiPreferences(pane, HomePage.TODAY, False))
    ids = await _seed_mixed(context)
    page = (await client.get("/today")).text
    assert set(CHECK_PATTERN.findall(page)) == {str(i) for i in ids.values()}
    assert CHECKED_PATTERN.findall(page) == [] and 'id="bulk-form"' in page and "已选 <span" in page
    page = (await client.get("/today?select=pending")).text
    assert set(CHECKED_PATTERN.findall(page)) == {str(ids["pending_a"]), str(ids["pending_b"])}
    page = (await client.get("/today?select=confirmed")).text
    assert set(CHECKED_PATTERN.findall(page)) == {str(ids["confirmed"])}
    page = (await client.get("/today?select=all")).text
    assert len(CHECKED_PATTERN.findall(page)) == len(ids)
    # 非法、超长的勾选模式按没选处理，不报错
    for value in ("bogus", "x" * 100):
        response = await client.get(f"/today?select={value}")
        assert response.status_code == 200 and CHECKED_PATTERN.findall(response.text) == []


async def test_select_all_banner_offers_matching_when_more_pages(web) -> None:
    client, context = web
    await _seed_mixed(context)
    page = (await client.get("/items?page_size=2&select=all")).text
    assert "已选择本页 <span" in page and "选择全部 <span" in page and "select=matching" in page
    assert "data-bulk-select-all disabled" in page
    page = (await client.get("/items?page_size=2&select=matching")).text
    assert "已选择全部 <span" in page and 'name="select_all" value="true" data-bulk-select-all>' in page
    # 只有一页时不出现横幅
    assert "data-bulk-banner" not in (await client.get("/items?select=all")).text


# ---- 批量确认 / 忽略 ----


async def test_bulk_ignore_and_confirm_change_states_and_show_undo(web) -> None:
    client, context = web
    ids = await _seed_mixed(context)
    response = await _bulk(client, "irrelevant", "today", [ids["pending_a"], ids["pending_b"], ids["pending_a"]])
    assert response.status_code == SEE_OTHER and response.headers["location"].startswith("/today?bulk=")
    states = await _states(context, list(ids.values()))
    assert states[ids["pending_a"]] == states[ids["pending_b"]] == ItemStatus.IGNORED
    page = (await client.get(response.headers["location"])).text
    assert (
        "已忽略 <span" in page and '<span class="numeric">2</span> 条' in page and 'action="/items/bulk/undo"' in page
    )
    # 与单条反馈同口径：状态已是目标值且已有反馈的不算改动，重复提交同一批为 0 条
    response = await _bulk(client, "relevant", "today", [ids["confirmed"], ids["pending_a"]])
    page = (await client.get(response.headers["location"])).text
    assert "已确认 <span" in page and '<span class="numeric">2</span> 条' in page
    response = await _bulk(client, "relevant", "today", [ids["confirmed"], ids["pending_a"]])
    page = (await client.get(response.headers["location"])).text
    assert '<span class="numeric">0</span> 条' in page and 'action="/items/bulk/undo"' not in page
    assert (await _states(context, [ids["pending_a"]]))[ids["pending_a"]] == ItemStatus.CONFIRMED


async def test_archive_restore_reuses_confirm(web) -> None:
    client, context = web
    (ignored,) = await _add(context, _item("已忽略", now_millis(), status=ItemStatus.IGNORED, is_relevant=False))
    page = (await client.get("/archive")).text
    assert re.search(r'data-bulk-action="relevant"[^>]*aria-label="恢复"', page)
    response = await _bulk(client, "relevant", "archive", [ignored])
    assert response.headers["location"].startswith("/archive?bulk=")
    assert (await _states(context, [ignored]))[ignored] == ItemStatus.CONFIRMED


async def test_empty_selection_and_missing_ids_change_nothing(web) -> None:
    client, context = web
    ids = await _seed_mixed(context)
    response = await _bulk(client, "irrelevant", "inbox", [])
    assert response.status_code == SEE_OTHER and _query(response) == {"bulk_notice": ["empty"]}
    page = (await client.get(response.headers["location"])).text
    assert "没有勾选任何事务" in page
    # 含不存在的 id 时整批不执行，返回 404
    response = await _bulk(client, "irrelevant", "inbox", [ids["pending_a"], MAX_ITEM_ID])
    assert response.status_code == NOT_FOUND
    assert set((await _states(context, list(ids.values()))).values()) == {ItemStatus.PENDING, ItemStatus.CONFIRMED}


async def test_too_many_ids_rejected_with_notice(web) -> None:
    client, context = web
    ids = await _seed_mixed(context)
    response = await _bulk(client, "irrelevant", "items", list(range(1, MAX_BULK_ITEMS + 2)))
    assert _query(response) == {"bulk_notice": ["too_many"]}
    assert "一次最多处理" in (await client.get(response.headers["location"])).text
    assert ItemStatus.IGNORED not in (await _states(context, list(ids.values()))).values()


@pytest.mark.parametrize("bad_id", ["0", "-1", "abc", str(MAX_ITEM_ID + 1), "1.5"])
async def test_invalid_ids_rejected(web, bad_id) -> None:
    client, context = web
    ids = await _seed_mixed(context)
    data = {"csrf_token": await _csrf(client), "action": "irrelevant", "scope": "today"}
    response = await client.post("/items/bulk", data={**data, "item_ids": [str(ids["pending_a"]), bad_id]})
    assert response.status_code == UNPROCESSABLE
    assert (await _states(context, [ids["pending_a"]]))[ids["pending_a"]] == ItemStatus.PENDING


async def test_invalid_action_scope_and_csrf_rejected(web) -> None:
    client, context = web
    ids = await _seed_mixed(context)
    target = [ids["pending_a"]]
    assert (await _bulk(client, "corrected", "today", target)).status_code == UNPROCESSABLE
    assert (await _bulk(client, "irrelevant", "calendar", target)).status_code == UNPROCESSABLE
    data = {"csrf_token": "forged", "action": "irrelevant", "scope": "today", "item_ids": [str(target[0])]}
    assert (await client.post("/items/bulk", data=data)).status_code == FORBIDDEN
    undo = {"csrf_token": "forged", "batch_id": "1", "scope": "today"}
    assert (await client.post("/items/bulk/undo", data=undo)).status_code == FORBIDDEN
    assert (await _states(context, target))[target[0]] == ItemStatus.PENDING


# ---- 选择全部：按筛选条件在服务端重算 ----


async def test_select_all_recomputes_by_filter(web) -> None:
    client, context = web
    now = now_millis()
    immediate, digest, confirmed = await _add(
        context,
        _item("即时一", now, urgency=Urgency.IMMEDIATE),
        _item("摘要一", now),
        _item("即时已确认", now, urgency=Urgency.IMMEDIATE, status=ItemStatus.CONFIRMED),
    )
    # 页面载入之后又进来一条符合筛选的
    (late,) = await _add(context, _item("即时二", now, urgency=Urgency.IMMEDIATE))
    # 提交的 item_ids 是过期页面上的（含一条不符合筛选的），select_all 时一概不看
    response = await _bulk(
        client, "irrelevant", "inbox", [digest], select_all="true", return_urgency="immediate", return_sort="deadline"
    )
    assert _query(response)["urgency"] == ["immediate"] and _query(response)["sort"] == ["deadline"]
    states = await _states(context, [immediate, digest, confirmed, late])
    assert states == {
        immediate: ItemStatus.IGNORED,
        late: ItemStatus.IGNORED,
        digest: ItemStatus.PENDING,
        confirmed: ItemStatus.CONFIRMED,
    }


async def test_select_all_over_limit_processes_in_batches(web, monkeypatch) -> None:
    client, context = web
    monkeypatch.setattr(bulk_service, "MAX_BULK_ITEMS", SMALL_LIMIT)
    now = now_millis()
    ids = await _add(context, *(_item(f"待确认{n}", now) for n in range(SMALL_LIMIT + 1)))
    response = await _bulk(client, "irrelevant", "items", [], select_all="true", return_status="pending")
    page = (await client.get(response.headers["location"])).text
    assert "还有 <span" in page and '<span class="numeric">1</span> 条符合条件未处理' in page
    assert list((await _states(context, ids)).values()).count(ItemStatus.IGNORED) == SMALL_LIMIT
    await _bulk(client, "irrelevant", "items", [], select_all="true", return_status="pending")
    assert set((await _states(context, ids)).values()) == {ItemStatus.IGNORED}


# ---- 撤销 ----


async def _undo(client: httpx.AsyncClient, batch_id: str, scope: str = "today") -> httpx.Response:
    data = {"csrf_token": await _csrf(client), "batch_id": batch_id, "scope": scope}
    return await client.post("/items/bulk/undo", data=data)


async def test_undo_restores_untouched_items_only(web) -> None:
    client, context = web
    ids = await _seed_mixed(context)
    targets = [ids["pending_a"], ids["pending_b"], ids["confirmed"]]
    response = await _bulk(client, "irrelevant", "today", targets)
    batch_id = _query(response)["bulk"][0]
    # 批量之后又单独把其中一条确认了：撤销时它保持人工后来的选择
    feedback = {"csrf_token": await _csrf(client), "verdict": "relevant", "return_to": "today"}
    await client.post(f"/items/{ids['pending_b']}/feedback", data=feedback)
    response = await _undo(client, batch_id)
    assert _query(response) == {"bulk": [batch_id]}
    states = await _states(context, targets)
    assert states == {
        ids["pending_a"]: ItemStatus.PENDING,
        ids["pending_b"]: ItemStatus.CONFIRMED,
        ids["confirmed"]: ItemStatus.CONFIRMED,
    }
    page = (await client.get(response.headers["location"])).text
    assert "已撤销：恢复了 <span" in page and "之后又被改过" in page
    # 恢复了的那两条，批量记下的反馈也删掉了；没恢复的那条与单条反馈保留
    remaining = [(f.item_id, f.source) for f in await _feedbacks(context)]
    assert remaining == [(ids["pending_b"], FeedbackSource.BULK), (ids["pending_b"], FeedbackSource.SINGLE)]
    # 同一批次不能撤销两次
    assert _query(await _undo(client, batch_id)) == {"bulk_notice": ["undo_expired"]}


async def test_undo_expires(web, monkeypatch) -> None:
    client, context = web
    ids = await _seed_mixed(context)
    response = await _bulk(client, "irrelevant", "today", [ids["pending_a"]])
    batch_id = _query(response)["bulk"][0]
    later = now_millis() + BULK_UNDO_WINDOW_SECONDS * MILLIS_PER_SECOND + 1
    monkeypatch.setattr(bulk_service, "now_millis", lambda: later)
    assert 'action="/items/bulk/undo"' not in (await client.get(response.headers["location"])).text
    response = await _undo(client, batch_id)
    assert _query(response) == {"bulk_notice": ["undo_expired"]}
    assert "无法撤销" in (await client.get(response.headers["location"])).text
    assert (await _states(context, [ids["pending_a"]]))[ids["pending_a"]] == ItemStatus.IGNORED
    assert (await _undo(client, str(MAX_ITEM_ID))).status_code == NOT_FOUND


# ---- few-shot 只取单条人工反馈 ----


async def test_bulk_feedback_excluded_from_few_shots(web) -> None:
    client, context = web
    now = now_millis()
    (single,) = await _add(context, _item("单条纠正", now))
    feedback = {"csrf_token": await _csrf(client), "verdict": "irrelevant", "return_to": "today"}
    await client.post(f"/items/{single}/feedback", data=feedback)
    bulk_ids = await _add(context, *(_item(f"批量{n}", now) for n in range(FEW_SHOT_WINDOW)))
    await _bulk(client, "irrelevant", "today", bulk_ids)
    assert len(await _feedbacks(context)) == FEW_SHOT_WINDOW + 1
    async with context.session_factory() as session:
        recent = await feedback_dao.list_recent(session, context.operator_id, FEW_SHOT_WINDOW)
        exported = await feedback_dao.list_for_export(session, context.operator_id, FEW_SHOT_WINDOW + 1)
    assert [(f.item_id, f.source) for f in recent] == [(single, FeedbackSource.SINGLE)]
    # 数据导出不受 few-shot 的筛选影响
    assert len(exported) == FEW_SHOT_WINDOW + 1


# ---- 跳转保留参数（白名单） ----


async def test_redirect_keeps_whitelisted_list_params(web) -> None:
    client, context = web
    ids = await _seed_mixed(context)
    response = await _bulk(
        client,
        "relevant",
        "items",
        [ids["pending_a"]],
        return_status="pending",
        return_sort="deadline",
        return_page="1",
        return_urgency="immediate",
        return_item=str(ids["pending_b"]),
    )
    query = _query(response)
    assert urlsplit(response.headers["location"]).path == "/items"
    assert query["status"] == ["pending"] and query["sort"] == ["deadline"] and query["page"] == ["1"]
    assert query["item"] == [str(ids["pending_b"])] and "urgency" not in query and "bulk" in query
    # 排序不在去向的白名单里 → 422，不执行
    response = await _bulk(client, "irrelevant", "items", [ids["pending_b"]], return_sort="urgency")
    assert response.status_code == UNPROCESSABLE
    assert (await _states(context, [ids["pending_b"]]))[ids["pending_b"]] == ItemStatus.PENDING
    # 页面上的批量表单带着当前列表的筛选参数
    page = (await client.get("/items?status=pending&sort=deadline")).text
    form = page[page.index('id="bulk-form"') :]
    assert 'name="return_status" value="pending"' in form and 'name="return_sort" value="deadline"' in form


async def test_page_overflow_redirect_keeps_bulk_notice(web) -> None:
    client, context = web
    ids = await _seed_mixed(context)
    response = await _bulk(client, "irrelevant", "items", [ids["pending_a"]])
    batch_id = _query(response)["bulk"][0]
    response = await client.get(f"/items?page=9&bulk={batch_id}")
    assert response.status_code == SEE_OTHER and _query(response)["bulk"] == [batch_id]


# ---- 两种阅读窗格、CSP ----


@pytest.mark.parametrize("pane", list(ReadingPane))
async def test_bulk_widgets_follow_strict_csp(web, pane) -> None:
    client, context = web
    await context.user_settings.update_ui_preferences(context.operator_id, UiPreferences(pane, HomePage.TODAY, False))
    ids = await _seed_mixed(context)
    response = await _bulk(client, "irrelevant", "inbox", [ids["pending_a"]])
    paths = [
        response.headers["location"] + "&select=all",
        "/today?select=matching",
        "/items?page_size=1&select=all",
        "/archive?select=all",
        "/inbox?bulk_notice=empty",
    ]
    for path in paths:
        page = (await client.get(path)).text
        assert 'id="bulk-form"' in page and "/static/js/bulk.js" in page and "/static/css/list.css" in page, path
        assert INLINE_SCRIPT_PATTERN.search(page) is None, path
        assert INLINE_STYLE_PATTERN.search(page) is None, path
        assert EXTERNAL_RESOURCE_PATTERN.search(page) is None, path
    for asset in ("js/bulk.js", "css/list.css"):
        assert (await client.get(f"/static/{asset}")).status_code == 200
    # 搜索页复用列表的行，但不带批量勾选
    assert "bulk-check" not in (await client.get("/search?q=待确认")).text


# ---- 多用户隔离 ----


@pytest.fixture
async def other_items(web) -> tuple[int, list[int]]:
    """另一个用户的两条待确认事务：(用户 id, 事务 id)。"""
    _, context = web
    other = await create_user(context.session_factory)
    now = now_millis()
    return other.id, await _add(context, _item("别人的一", now), _item("别人的二", now), user_id=other.id)


async def _batch_count(context) -> int:
    async with context.session_factory() as session:
        return len(list(await session.scalars(select(BulkBatch.id))))


async def test_bulk_with_foreign_item_is_404_and_writes_nothing(web, other_items) -> None:
    client, context = web
    _, foreign = other_items
    ids = await _seed_mixed(context)
    response = await _bulk(client, "irrelevant", "today", [ids["pending_a"], foreign[0]])
    missing = await _bulk(client, "irrelevant", "today", [ids["pending_a"], MAX_ITEM_ID])
    # 别人的与不存在的一样
    assert response.status_code == missing.status_code == NOT_FOUND
    assert "事务不存在" in response.text and "事务不存在" in missing.text
    states = await _states(context, [ids["pending_a"], *foreign])
    assert set(states.values()) == {ItemStatus.PENDING}
    assert await _feedbacks(context) == [] and await _batch_count(context) == 0


@pytest.mark.parametrize("scope", [scope.value for scope in ListScope])
async def test_select_all_only_touches_own_items(web, other_items, scope) -> None:
    client, context = web
    other_id, foreign = other_items
    now = now_millis()
    foreign += await _add(
        context,
        _item("别人的已过期", now, status=ItemStatus.EXPIRED, start_at=now - MILLIS_PER_DAY),
        _item("别人的已忽略", now, status=ItemStatus.IGNORED, is_relevant=False),
        user_id=other_id,
    )
    before = await _states(context, foreign)
    await _seed_mixed(context)
    for verdict in ("irrelevant", "relevant"):
        response = await _bulk(client, verdict, scope, [], select_all="true")
        assert response.status_code == SEE_OTHER
    assert await _states(context, foreign) == before
    assert {f.user_id for f in await _feedbacks(context)} <= {context.operator_id}


async def test_undo_and_summary_of_foreign_batch(web, other_items) -> None:
    client, context = web
    other_id, foreign = other_items
    summary = await context.bulk.apply_to_ids(other_id, bulk_service.FeedbackVerdict.IRRELEVANT, foreign)
    response = await _undo(client, str(summary.batch_id))
    assert response.status_code == NOT_FOUND
    assert set((await _states(context, foreign)).values()) == {ItemStatus.IGNORED}
    assert len(await _feedbacks(context)) == len(foreign)
    # 地址里带别人的批次 id：不显示结果提示，也不给撤销按钮
    page = (await client.get(f"/today?bulk={summary.batch_id}")).text
    assert "data-bulk-notice" not in page and 'action="/items/bulk/undo"' not in page
    # 本人的批量操作只清理自己的过期批次
    ids = await _seed_mixed(context)
    await _bulk(client, "irrelevant", "today", [ids["pending_a"]])
    assert await context.bulk.batch_summary(other_id, summary.batch_id) is not None
    # 批次的主人仍然能撤销
    undone = await context.bulk.undo(other_id, summary.batch_id)
    assert undone.restored_count == len(foreign)


async def test_expired_batch_cleanup_is_per_user(web, other_items, monkeypatch) -> None:
    client, context = web
    other_id, foreign = other_items
    summary = await context.bulk.apply_to_ids(other_id, bulk_service.FeedbackVerdict.IRRELEVANT, foreign)
    ids = await _seed_mixed(context)
    later = now_millis() + BULK_UNDO_WINDOW_SECONDS * MILLIS_PER_SECOND + MILLIS_PER_SECOND
    monkeypatch.setattr(bulk_service, "now_millis", lambda: later)
    await _bulk(client, "irrelevant", "today", [ids["pending_a"]])
    assert await context.bulk.batch_summary(other_id, summary.batch_id) is not None


async def test_other_user_uses_bulk_on_own_items(web, other_items) -> None:
    client, context = web
    own = await _seed_mixed(context)
    other = await create_user(context.session_factory)
    (mine,) = await _add(context, _item("普通用户自己的", now_millis()), user_id=other.id)
    await login_as(client, other)
    response = await _bulk(client, "relevant", "today", [], select_all="true")
    assert response.status_code == SEE_OTHER
    assert (await _states(context, [mine]))[mine] == ItemStatus.CONFIRMED
    assert (await _states(context, list(own.values())))[own["pending_a"]] == ItemStatus.PENDING
    undone = await _undo(client, _query(response)["bulk"][0])
    assert undone.status_code == SEE_OTHER
    assert (await _states(context, [mine]))[mine] == ItemStatus.PENDING
