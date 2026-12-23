"""群分级页的筛选、排序与批量设置：白名单、勾选批量、按筛选批量（确认页 + 重新计算）、重定向保留筛选、CSP。"""

import re
import secrets
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from note_cue.api import group_routes
from note_cue.api.app import create_app
from note_cue.app_context import build_context
from note_cue.clock import now_millis
from note_cue.consts.group_consts import MAX_BULK_FORM_IDS, MAX_GROUP_SEARCH_LENGTH, GroupTier
from note_cue.consts.time_consts import MILLIS_PER_HOUR
from note_cue.model.orm import GroupInfo, RawMessage
from note_cue.model.schemas import MAX_GROUP_ID, MIN_GROUP_ID
from note_cue.service import dashboard_service
from tests.fakes import ScriptedCompleter, create_user, login_as
from tests.test_web import (
    EXTERNAL_RESOURCE_PATTERN,
    INLINE_SCRIPT_PATTERN,
    INLINE_STYLE_PATTERN,
    _settings,
    make_owner,
)

FIRST_ID = 900000101
FOREIGN_ID = 900000198
"""只属于另一个用户的群号。"""
MISSING_ID = 900000199
"""范围合法但库里没有的群号。"""
ROW_PATTERN = re.compile(r'name="group_ids" value="(\d+)"')
HTTP_SEE_OTHER = 303
HTTP_BAD_REQUEST = 400
HTTP_FORBIDDEN = 403
HTTP_NOT_FOUND = 404
HTTP_UNPROCESSABLE_ENTITY = 422


class Seed:
    """合成群：(群号, 群名, 备注, 分级, 近几天消息数)。"""

    ROWS = (
        (FIRST_ID, "虚构班级群", "班级通知", GroupTier.FULL, 1),
        (FIRST_ID + 1, "虚构社团群 Alpha", "", GroupTier.NOTICE_ONLY, 5),
        (FIRST_ID + 2, "虚构社团群 beta", "", GroupTier.NOTICE_ONLY, 3),
        (FIRST_ID + 3, "虚构二手群", "", GroupTier.IGNORE, 0),
        (FIRST_ID + 4, "虚构百分号群 100%", "", GroupTier.IGNORE, 2),
        (FIRST_ID + 5, "", "", GroupTier.NOTICE_ONLY, 0),
    )


def _ids(html: str) -> list[int]:
    return [int(value) for value in ROW_PATTERN.findall(html)]


def _query(response: httpx.Response) -> dict[str, list[str]]:
    location = response.headers["location"]
    assert urlsplit(location).path == "/groups"
    return parse_qs(urlsplit(location).query)


async def _tiers(context, user_id: int | None = None) -> dict[int, str]:
    owner_id = user_id if user_id is not None else context.operator_id
    async with context.session_factory() as session:
        return {group_id: (await session.get(GroupInfo, (owner_id, group_id))).tier for group_id, *_ in Seed.ROWS}


async def _seed(context, user_id: int) -> None:
    now = now_millis()
    async with context.session_factory() as session:
        for group_id, name, note, tier, messages in Seed.ROWS:
            session.add(
                GroupInfo(
                    user_id=user_id,
                    group_id=group_id,
                    name=name,
                    note=note,
                    tier=tier,
                    gmt_create=now,
                    gmt_modified=now,
                )
            )
            session.add_all(
                RawMessage(
                    user_id=user_id,
                    group_id=group_id,
                    message_id=f"{group_id}-{index}",
                    sender_id=800000001,
                    sender_name="",
                    sent_at=now - index * MILLIS_PER_HOUR,
                    segments=[],
                    plain_text="",
                    is_announcement=False,
                    prefilter_result="dropped",
                    gmt_create=now,
                    gmt_modified=now,
                )
                for index in range(messages)
            )
        await session.commit()


@pytest.fixture
async def groups_web(tmp_path: Path, database_url: str, session_factory):
    settings = _settings(tmp_path, database_url=database_url)
    owner = await make_owner(session_factory, settings)
    context = build_context(settings, completer=ScriptedCompleter(["{}"]), notifiers=[], operator_id=owner.id)
    await _seed(context, owner.id)
    transport = httpx.ASGITransport(app=create_app(context))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client, context, await login_as(client, owner)
    await context.close()


async def test_filter_and_sort_follow_whitelist(groups_web) -> None:
    client, _, _ = groups_web
    by_activity = _ids((await client.get("/groups")).text)
    assert by_activity == [FIRST_ID + 1, FIRST_ID + 2, FIRST_ID + 4, FIRST_ID, FIRST_ID + 3, FIRST_ID + 5]
    # 按名称：显示名（备注优先）排序，没有名字的排最后
    by_name = _ids((await client.get("/groups", params={"sort": "name"})).text)
    assert by_name[-1] == FIRST_ID + 5 and set(by_name) == set(by_activity) and by_name != by_activity
    # 名称与备注都能搜，不区分大小写
    assert _ids((await client.get("/groups", params={"q": "ALPHA"})).text) == [FIRST_ID + 1]
    assert _ids((await client.get("/groups", params={"q": "班级通知"})).text) == [FIRST_ID]
    # 通配符按字面匹配
    assert _ids((await client.get("/groups", params={"q": "%"})).text) == [FIRST_ID + 4]
    assert _ids((await client.get("/groups", params={"q": "_"})).text) == []
    html = (await client.get("/groups", params={"tier": "ignore", "q": "虚构"})).text
    assert _ids(html) == [FIRST_ID + 4, FIRST_ID + 3] and "筛选出" in html
    # 白名单外的分级与排序当作未指定，不回显
    html = (await client.get("/groups", params={"tier": "<b>x", "sort": "gmt_create desc"})).text
    assert _ids(html) == by_activity and "&lt;b&gt;x" not in html and "gmt_create" not in html
    too_long = "群" * (MAX_GROUP_SEARCH_LENGTH + 1)
    assert (await client.get("/groups", params={"q": too_long})).status_code == HTTP_UNPROCESSABLE_ENTITY
    assert (await client.get("/groups", params={"done": "-1"})).status_code == HTTP_UNPROCESSABLE_ENTITY
    # 多用户版只在首次启动导入 groups.yaml，不再有「配置文件」标记
    assert "config/groups.yaml" not in html and "配置文件" not in html


async def test_bulk_selected_updates_in_one_go(groups_web) -> None:
    client, context, csrf = groups_web
    data = {
        "csrf_token": csrf,
        "group_ids": [str(FIRST_ID), str(FIRST_ID + 1)],
        "target_tier": GroupTier.IGNORE.value,
        "q": "虚构",
        "filter_tier": "",
        "sort": "name",
    }
    response = await client.post("/groups/bulk", data=data)
    assert response.status_code == HTTP_SEE_OTHER
    query = _query(response)
    # 筛选参数原样带回
    assert query["done"] == ["2"] and query["done_tier"] == ["ignore"]
    assert query["q"] == ["虚构"] and query["sort"] == ["name"] and "tier" not in query
    tiers = await _tiers(context)
    assert tiers[FIRST_ID] == tiers[FIRST_ID + 1] == GroupTier.IGNORE
    assert tiers[FIRST_ID + 2] == GroupTier.NOTICE_ONLY
    html = (await client.get(response.headers["location"])).text
    assert "已将 2 个群设为「忽略」" in html


async def test_bulk_selected_rejects_bad_input(groups_web, monkeypatch: pytest.MonkeyPatch) -> None:
    client, context, csrf = groups_web
    before = await _tiers(context)
    base = {"csrf_token": csrf, "target_tier": GroupTier.FULL.value, "filter_tier": "notice_only"}
    # 空选择：提示，不报错，筛选保留
    query = _query(await client.post("/groups/bulk", data=base))
    assert query["notice"] == ["empty_selection"] and query["tier"] == ["notice_only"]
    assert "没有勾选任何群" in (await client.get("/groups?notice=empty_selection")).text
    # 没选目标分级 / 分级不在白名单
    for target in ("", "admin"):
        response = await client.post("/groups/bulk", data={**base, "target_tier": target, "group_ids": [str(FIRST_ID)]})
        assert _query(response)["notice"] == ["no_tier"]
    # 群号越界、非数字、数量超过表单粗上限：直接拒绝
    for bad in (str(MIN_GROUP_ID - 1), str(MAX_GROUP_ID + 1), "1 OR 1=1"):
        response = await client.post("/groups/bulk", data={**base, "group_ids": [str(FIRST_ID), bad]})
        assert response.status_code == HTTP_UNPROCESSABLE_ENTITY, bad
    flood = [str(MIN_GROUP_ID + offset) for offset in range(MAX_BULK_FORM_IDS + 1)]
    # Starlette 自己的表单字段数上限（1000）可能先于 FastAPI 校验生效，两种拒绝都算
    flooded = await client.post("/groups/bulk", data={**base, "group_ids": flood})
    assert flooded.status_code in (HTTP_BAD_REQUEST, HTTP_UNPROCESSABLE_ENTITY)
    # 超过单次上限：提示缩小范围
    monkeypatch.setattr(dashboard_service, "MAX_BULK_GROUPS", 2)
    response = await client.post("/groups/bulk", data={**base, "group_ids": [str(FIRST_ID + n) for n in range(3)]})
    assert _query(response)["notice"] == ["too_many"]
    # CSRF：缺失或不匹配都拒绝
    for token in ("", secrets.token_urlsafe(16)):
        response = await client.post("/groups/bulk", data={**base, "csrf_token": token, "group_ids": [str(FIRST_ID)]})
        assert response.status_code in (HTTP_FORBIDDEN, HTTP_UNPROCESSABLE_ENTITY), token
    assert await _tiers(context) == before


async def test_bulk_by_filter_confirms_then_recomputes(groups_web) -> None:
    client, context, csrf = groups_web
    data = {"csrf_token": csrf, "target_tier": GroupTier.FULL.value, "q": "社团", "filter_tier": "notice_only"}
    # 无 JS 时也要先到确认页：列出数量与群名，不改库
    preview = await client.post("/groups/bulk/preview", data=data)
    assert preview.status_code == 200
    page = preview.text
    assert (
        '全部 <span class="numeric">2</span> 个群' in page and "虚构社团群 Alpha" in page and "虚构社团群 beta" in page
    )
    assert 'action="/groups/bulk/filtered"' in page and 'name="group_ids"' not in page
    assert INLINE_SCRIPT_PATTERN.search(page) is None and INLINE_STYLE_PATTERN.search(page) is None
    assert EXTERNAL_RESOURCE_PATTERN.search(page) is None and "confirm(" not in page
    assert (await _tiers(context))[FIRST_ID + 1] == GroupTier.NOTICE_ONLY
    # 确认前页面已经过期：一个群改名不再匹配、另一个群改成匹配，执行时按条件重新算
    async with context.session_factory() as session:
        (await session.get(GroupInfo, (context.operator_id, FIRST_ID + 2))).name = "虚构兴趣群"
        (await session.get(GroupInfo, (context.operator_id, FIRST_ID + 5))).note = "社团联络"
        await session.commit()
    response = await client.post("/groups/bulk/filtered", data={**data, "sort": "name"})
    query = _query(response)
    assert query["done"] == ["2"]
    assert query["q"] == ["社团"] and query["tier"] == ["notice_only"] and query["sort"] == ["name"]
    tiers = await _tiers(context)
    assert tiers[FIRST_ID + 1] == tiers[FIRST_ID + 5] == GroupTier.FULL
    assert tiers[FIRST_ID + 2] == GroupTier.NOTICE_ONLY
    # 再执行一次：条件下已经没有群了
    again = await client.post("/groups/bulk/filtered", data=data)
    assert _query(again)["notice"] == ["empty_filter"]
    assert _query(await client.post("/groups/bulk/preview", data=data))["notice"] == ["empty_filter"]


async def test_bulk_by_filter_guards(groups_web, monkeypatch: pytest.MonkeyPatch) -> None:
    client, context, csrf = groups_web
    before = await _tiers(context)
    data = {"csrf_token": csrf, "target_tier": GroupTier.IGNORE.value}
    assert _query(await client.post("/groups/bulk/preview", data={**data, "target_tier": ""}))["notice"] == ["no_tier"]
    monkeypatch.setattr(group_routes, "MAX_BULK_GROUPS", 2)
    monkeypatch.setattr(dashboard_service, "MAX_BULK_GROUPS", 2)
    assert _query(await client.post("/groups/bulk/preview", data=data))["notice"] == ["too_many"]
    assert _query(await client.post("/groups/bulk/filtered", data=data))["notice"] == ["too_many"]
    for path in ("/groups/bulk/preview", "/groups/bulk/filtered"):
        response = await client.post(path, data={**data, "csrf_token": secrets.token_urlsafe(16)})
        assert response.status_code == HTTP_FORBIDDEN, path
    assert await _tiers(context) == before


async def test_single_switch_keeps_filter_in_redirect(groups_web) -> None:
    client, context, csrf = groups_web
    data = {"csrf_token": csrf, "tier": "full", "q": "a&b=c", "filter_tier": "ignore", "sort": "name"}
    response = await client.post(f"/groups/{FIRST_ID + 3}/tier", data=data)
    assert _query(response) == {"q": ["a&b=c"], "tier": ["ignore"], "sort": ["name"]}
    assert (await _tiers(context))[FIRST_ID + 3] == GroupTier.FULL
    # 白名单外的筛选值不拼进地址；默认排序不带
    response = await client.post(
        f"/groups/{FIRST_ID + 3}/tier", data={**data, "q": "", "filter_tier": "//evil", "sort": "activity"}
    )
    assert response.headers["location"] == "/groups"


async def test_groups_page_follows_strict_csp(groups_web) -> None:
    client, _, _ = groups_web
    for params in ({}, {"q": "虚构", "tier": "ignore", "sort": "name"}, {"notice": "too_many"}):
        page = (await client.get("/groups", params=params)).text
        assert INLINE_SCRIPT_PATTERN.search(page) is None, params
        assert INLINE_STYLE_PATTERN.search(page) is None, params
        assert EXTERNAL_RESOURCE_PATTERN.search(page) is None, params
        assert '<script src="/static/js/groups.js" defer></script>' in page
    # 复选框挂在批量表单上（表单不能嵌套），全选框无 JS 时隐藏
    page = (await client.get("/groups")).text
    assert page.count('form="bulk-form"') == len(Seed.ROWS) and 'id="bulk-form"' in page
    assert re.search(r"<input[^>]*data-bulk-select-all[^>]*hidden>", page)
    script = await client.get("/static/js/groups.js")
    assert script.status_code == 200 and "data-bulk-select-all" in script.text


async def test_tier_switch_has_what_the_transition_needs(groups_web) -> None:
    """分级切换的过渡：脚本靠行上的 data-tier 与按钮的 value 认出从哪一档换到哪一档，加的类样式里都要有。"""
    client, _, _ = groups_web
    page = (await client.get("/groups")).text
    rows = page.split('<div class="group-row" ')[1:]
    assert len(rows) == len(Seed.ROWS)
    for row in rows:
        tier = re.search(r'data-tier="(\w+)"', row).group(1)
        options = dict(re.findall(r'value="(\w+)" class="tier-option" aria-pressed="(\w+)"', row))
        assert options == {str(option): str(option == tier).lower() for option in GroupTier}
    script = (await client.get("/static/js/groups.js")).text
    css = (await client.get("/static/css/groups.css")).text
    for name in ("is-arriving", "is-leaving"):
        assert f'"{name}"' in script and f".{name}" in css, name
    # 工具栏换按钮时的淡入与列表页共用
    shared = (await client.get("/static/css/list.css")).text
    assert '"data-bulk-switched"' in script and "[data-bulk-switched]" in css and "[data-bulk-switched]" in shared
    assert "animation: bar-in" in css and "@keyframes bar-in " in shared


# ---- 多用户隔离 ----


async def test_bulk_never_touches_other_users_groups(groups_web) -> None:
    """两个用户在同样的群里：owner 的批量设置只改自己的分级。"""
    client, context, csrf = groups_web
    other = await create_user(context.session_factory)
    await _seed(context, other.id)
    before = await _tiers(context, other.id)
    base = {"csrf_token": csrf, "target_tier": GroupTier.FULL.value}
    selected = await client.post("/groups/bulk", data={**base, "group_ids": [str(FIRST_ID + 1), str(FIRST_ID + 3)]})
    assert _query(selected)["done"] == ["2"]
    assert await _tiers(context, other.id) == before
    everything = await client.post("/groups/bulk/filtered", data=base)
    assert _query(everything)["done"] == [str(len(Seed.ROWS))]
    assert set((await _tiers(context)).values()) == {GroupTier.FULL}
    assert await _tiers(context, other.id) == before


async def test_bulk_with_foreign_group_is_404_and_writes_nothing(groups_web) -> None:
    client, context, csrf = groups_web
    other = await create_user(context.session_factory)
    now = now_millis()
    async with context.session_factory() as session:
        session.add(
            GroupInfo(
                user_id=other.id,
                group_id=FOREIGN_ID,
                name="别人的群",
                note="",
                tier=GroupTier.IGNORE,
                gmt_create=now,
                gmt_modified=now,
            )
        )
        await session.commit()
    before = await _tiers(context)
    base = {"csrf_token": csrf, "target_tier": GroupTier.FULL.value}
    for group_id in (FOREIGN_ID, MISSING_ID):
        response = await client.post("/groups/bulk", data={**base, "group_ids": [str(FIRST_ID + 1), str(group_id)]})
        assert response.status_code == HTTP_NOT_FOUND and "群不存在" in response.text
    assert await _tiers(context) == before
    async with context.session_factory() as session:
        assert (await session.get(GroupInfo, (other.id, FOREIGN_ID))).tier == GroupTier.IGNORE
    # 搜索与确认页也看不到别人的群
    assert "别人的群" not in (await client.get("/groups", params={"q": "别人"})).text
    preview = await client.post("/groups/bulk/preview", data={**base, "q": "别人"})
    assert _query(preview)["notice"] == ["empty_filter"]
