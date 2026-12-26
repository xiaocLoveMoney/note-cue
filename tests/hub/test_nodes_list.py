"""服务器列表：状态在 SQL 与 Python 两边的判断一致，筛选、排序、分页、越权与页面内容。"""

import html
import re
import secrets
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import select

from note_cue.clock import now_millis
from note_cue.consts.auth_consts import ADMIN_PAGE_SIZE, MAX_ADMIN_SEARCH_LENGTH, Role
from note_cue.consts.time_consts import MILLIS_PER_MINUTE
from note_cue_hub.consts.node_consts import (
    MAX_NODES_PER_USER,
    MAX_VERSION_OPTIONS,
    NODE_STALE_MINUTES,
    NodeStatus,
    UpdatePolicy,
    UpdateResult,
)
from note_cue_hub.dao import node_dao
from note_cue_hub.dao.node_dao import NodeQuery, NodeSort
from note_cue_hub.model.orm import Node
from note_cue_hub.service import node_state
from note_cue_hub.service.node_state import node_status
from tests.hub.conftest import HubWebEnv, MakeHubUser, MakeNode, hub_login

HTTP_OK = 200
HTTP_FORBIDDEN = 403
HTTP_UNPROCESSABLE = 422
LIST_PATH = "/admin/nodes"
XSS_TEXT = "<script>x</script>"
NOW = 1_800_000_000_000
VERSION = "v1.3.0"
STALE_EDGE = NOW - NODE_STALE_MINUTES * MILLIS_PER_MINUTE
"""恰好到界，还不算很久没有消息。"""
RUNNING = {"last_seen_at": NOW, "version": VERSION, "is_healthy": True}
STATUS_SAMPLES: list[tuple[str, dict[str, Any], NodeStatus]] = [
    ("empty", {}, NodeStatus.NOT_READY),
    ("seen-no-version", {"last_seen_at": NOW}, NodeStatus.NOT_READY),
    ("version-never-seen", {"version": VERSION, "is_healthy": True}, NodeStatus.NOT_READY),
    ("old-no-version", {"last_seen_at": STALE_EDGE - 1}, NodeStatus.NOT_READY),
    ("healthy", RUNNING, NodeStatus.HEALTHY),
    ("healthy-edge", {**RUNNING, "last_seen_at": STALE_EDGE}, NodeStatus.HEALTHY),
    ("healthy-future", {**RUNNING, "last_seen_at": NOW + MILLIS_PER_MINUTE}, NodeStatus.HEALTHY),
    ("unhealthy", {**RUNNING, "is_healthy": False}, NodeStatus.UNHEALTHY),
    ("unhealthy-edge", {**RUNNING, "last_seen_at": STALE_EDGE, "is_healthy": False}, NodeStatus.UNHEALTHY),
    ("stale-edge", {**RUNNING, "last_seen_at": STALE_EDGE - 1}, NodeStatus.STALE),
    ("stale-unhealthy", {**RUNNING, "last_seen_at": STALE_EDGE - 1, "is_healthy": False}, NodeStatus.STALE),
    ("revoked", {**RUNNING, "revoked_at": NOW}, NodeStatus.REVOKED),
    ("revoked-stale", {**RUNNING, "last_seen_at": STALE_EDGE - 1, "revoked_at": NOW}, NodeStatus.REVOKED),
    ("revoked-empty", {"revoked_at": NOW}, NodeStatus.REVOKED),
]
"""（名字, 字段, 应有的状态），SQL 与 ``node_status()`` 用同一组核对。"""


@pytest.fixture
async def sample_nodes(make_hub_user: MakeHubUser, make_node: MakeNode) -> None:
    """把 ``STATUS_SAMPLES`` 写进库。"""
    owner = await make_hub_user()
    for name, values, _status in STATUS_SAMPLES:
        await make_node(owner, name=name, **values)


# ---------------------------------------------------------------- 状态


def test_status_import_path_is_kept() -> None:
    assert node_state.NodeStatus is NodeStatus


@pytest.mark.usefixtures("sample_nodes")
async def test_count_by_status_agrees_with_node_status(hub_sessions) -> None:
    async with hub_sessions() as session:
        counts = await node_dao.count_by_status(session, NOW)
        nodes = list(await session.scalars(select(Node)))
    assert {node.name: node_status(node, NOW) for node in nodes} == {n: s for n, _v, s in STATUS_SAMPLES}
    expected = dict.fromkeys(NodeStatus, 0)
    for _name, _values, status in STATUS_SAMPLES:
        expected[status] += 1
    assert counts == expected


async def test_count_by_status_has_every_key_when_empty(hub_sessions) -> None:
    async with hub_sessions() as session:
        counts = await node_dao.count_by_status(session, NOW)
    assert counts == dict.fromkeys(NodeStatus, 0)
    assert all(isinstance(status, NodeStatus) for status in counts)


# ---------------------------------------------------------------- 查询


async def names(hub_sessions, **conditions: Any) -> list[str]:
    """按条件查第一页，返回服务器名字。"""
    query = NodeQuery(**{"page": 1, "size": ADMIN_PAGE_SIZE, **conditions})
    async with hub_sessions() as session:
        return [node.name for node in (await node_dao.list_page(session, query, NOW)).rows]


@pytest.mark.usefixtures("sample_nodes")
@pytest.mark.parametrize("status", list(NodeStatus))
async def test_status_filter_agrees_with_node_status(hub_sessions, status: NodeStatus) -> None:
    expected = {name for name, _values, sample_status in STATUS_SAMPLES if sample_status == status}
    assert expected
    assert set(await names(hub_sessions, status=status)) == expected


@pytest.fixture
async def catalog(make_hub_user: MakeHubUser, make_node: MakeNode) -> None:
    """两位主人、四台服务器。"""
    alice, bob = await make_hub_user(username="alice_w"), await make_hub_user(username="bob")
    auto, manual = {"update_policy": UpdatePolicy.AUTO}, {"update_policy": UpdatePolicy.MANUAL}
    await make_node(alice, name="delta", gmt_create=1, last_seen_at=30, version="v1.10.0", sequence=10, **auto)
    await make_node(alice, name="Bravo", gmt_create=2, last_seen_at=None, **manual)
    await make_node(bob, name="charlie 50%", gmt_create=3, last_seen_at=10, version="v1.9.0", sequence=9, **manual)
    await make_node(bob, name="alpha", gmt_create=4, last_seen_at=20, version="v1.9.0", sequence=9, **auto)


@pytest.mark.usefixtures("catalog")
@pytest.mark.parametrize(
    ("sort", "expected"),
    [
        (NodeSort.CREATED_DESC, ["alpha", "charlie 50%", "Bravo", "delta"]),
        (NodeSort.CREATED, ["delta", "Bravo", "charlie 50%", "alpha"]),
        (NodeSort.NAME, ["alpha", "Bravo", "charlie 50%", "delta"]),
        (NodeSort.NAME_DESC, ["delta", "charlie 50%", "Bravo", "alpha"]),
        # 没有消息的两个方向都排在最后
        (NodeSort.LAST_SEEN, ["charlie 50%", "alpha", "delta", "Bravo"]),
        (NodeSort.LAST_SEEN_DESC, ["delta", "alpha", "charlie 50%", "Bravo"]),
    ],
)
async def test_sorting(hub_sessions, sort: NodeSort, expected: list[str]) -> None:
    assert await names(hub_sessions, sort=sort) == expected


@pytest.mark.usefixtures("catalog")
@pytest.mark.parametrize(
    ("conditions", "expected"),
    [
        ({}, {"alpha", "Bravo", "charlie 50%", "delta"}),
        ({"version": "v1.9.0"}, {"alpha", "charlie 50%"}),
        ({"policy": UpdatePolicy.AUTO}, {"alpha", "delta"}),
        ({"keyword": "bra"}, {"Bravo"}),
        ({"keyword": "ALICE"}, {"Bravo", "delta"}),
        ({"keyword": "%"}, {"charlie 50%"}),
        ({"keyword": "_"}, {"Bravo", "delta"}),
        ({"keyword": "' OR 1=1 --"}, set()),
        ({"keyword": "bob", "policy": UpdatePolicy.AUTO, "version": "v1.9.0"}, {"alpha"}),
    ],
)
async def test_filters(hub_sessions, conditions: dict[str, Any], expected: set[str]) -> None:
    assert set(await names(hub_sessions, **conditions)) == expected


@pytest.mark.parametrize("sort", list(NodeSort))
async def test_paging_is_stable_when_values_tie(
    hub_sessions, make_hub_user: MakeHubUser, make_node: MakeNode, sort: NodeSort
) -> None:
    user = await make_hub_user()
    ids = {(await make_node(user, name="same", gmt_create=1, last_seen_at=1)).id for _ in range(5)}
    async with hub_sessions() as session:
        pages = [await node_dao.list_page(session, NodeQuery(page, 2, sort=sort), NOW) for page in (1, 2, 3)]
    assert [len(page.rows) for page in pages] == [2, 2, 1]
    assert {node.id for page in pages for node in page.rows} == ids
    assert {(page.total, page.page_count) for page in pages} == {(5, 3)}


@pytest.mark.usefixtures("catalog")
async def test_versions_are_listed_newest_first(hub_sessions) -> None:
    async with hub_sessions() as session:
        assert await node_dao.list_versions(session, MAX_VERSION_OPTIONS) == ["v1.10.0", "v1.9.0"]
        assert await node_dao.list_versions(session, 1) == ["v1.10.0"]


# ---------------------------------------------------------------- 管理端页面


async def get_page(env: HubWebEnv, **params: Any) -> str:
    response = await env.client.get(LIST_PATH, params=params)
    assert response.status_code == HTTP_OK
    return response.text


def table_body(page: str) -> str:
    """表体的 HTML：状态视图、下拉里也有同样的文字，断言行内容时要避开。"""
    return page.split("<tbody>")[1].split("</tbody>")[0]


def row_names(page: str) -> list[str]:
    return [html.unescape(text) for text in re.findall(r"data-row-link>([^<]*)</a>", table_body(page))]


def query_of(page: str, pattern: str) -> dict[str, list[str]]:
    """``pattern`` 的第一个分组是链接地址，返回它的查询参数。"""
    found = re.search(pattern, page, re.S)
    assert found is not None, pattern
    return parse_qs(urlsplit(html.unescape(found[1])).query)


async def seed_statuses(env: HubWebEnv, make_node: MakeNode) -> None:
    """五种状态各一台，另多一台正常的。"""
    now = now_millis()
    running = {"last_seen_at": now, "version": VERSION, "sequence": 6, "is_healthy": True}
    await make_node(env.owner, name="ok-1", update_policy=UpdatePolicy.AUTO, **running)
    await make_node(env.owner, name="ok-2", **running)
    failed = {"last_update_result": UpdateResult.ROLLED_BACK, "last_update_at": now}
    await make_node(env.owner, name="sick", **{**running, "is_healthy": False, **failed})
    await make_node(env.owner, name="quiet", **{**running, "last_seen_at": 1})
    await make_node(env.owner, name="fresh")
    await make_node(env.owner, name="cut", **{**running, "revoked_at": now})


async def test_views_show_counts_and_filter(hub_web: HubWebEnv, make_node: MakeNode) -> None:
    await seed_statuses(hub_web, make_node)
    page = await get_page(hub_web, status="healthy", q="ok-1")
    views = re.findall(r'<a class="hub-view"[^>]*>(\S+) <span[^>]*>(\d+)</span>', page)
    # 数量不随搜索与状态变化
    assert views == [
        ("全部", "6"),
        ("正常", "2"),
        ("不正常", "1"),
        ("很久没有消息", "1"),
        ("还没装好", "1"),
        ("已断开", "1"),
    ]
    assert re.search(r'<a class="hub-view"[^>]*aria-current="page"[^>]*>正常 ', page)
    assert row_names(page) == ["ok-1"]
    for status, expected in (("unhealthy", ["sick"]), ("stale", ["quiet"]), ("not_ready", ["fresh"])):
        assert row_names(await get_page(hub_web, status=status)) == expected
    assert row_names(await get_page(hub_web, status="revoked")) == ["cut"]


async def test_rows_show_what_the_server_reported(hub_web: HubWebEnv, make_node: MakeNode) -> None:
    await seed_statuses(hub_web, make_node)
    sick = table_body(await get_page(hub_web, status="unhealthy"))
    for text in ("不正常", hub_web.owner.username, VERSION, "手动", "失败，已恢复原版本"):
        assert text in sick
    fresh = table_body(await get_page(hub_web, status="not_ready"))
    assert "还没装好" in fresh and "—" in fresh


async def test_narrow_screen_drops_the_same_header_and_cells(hub_web: HubWebEnv, make_node: MakeNode) -> None:
    await make_node(hub_web.owner)
    page = (await hub_web.client.get(LIST_PATH)).text
    headers = re.findall(r'<th scope="col"([^>]*)>(.*?)</th>', page, re.S)
    kept = [re.sub(r"<[^>]+>", "", text).strip() for attrs, text in headers if "hub-col-wide" not in attrs]
    assert kept == ["名字", "状态", "最近消息"]
    row = re.search(r"<tr data-row>.*?</tr>", page, re.S)
    assert row and len(re.findall(r'<td class="[^"]*hub-col-wide', row[0])) == len(headers) - len(kept)


async def test_filters_are_combined_and_kept_in_links(hub_web: HubWebEnv, make_node: MakeNode) -> None:
    for _ in range(ADMIN_PAGE_SIZE + 1):
        await make_node(hub_web.owner, name="room", version=VERSION, update_policy=UpdatePolicy.AUTO)
    filters = {"status": "not_ready", "version": VERSION, "policy": "auto", "q": "room", "sort": "name"}
    page = await get_page(hub_web, **filters)
    assert f"1–{ADMIN_PAGE_SIZE} / 共 {ADMIN_PAGE_SIZE + 1}" in page
    kept = {name: [value] for name, value in filters.items()}
    assert query_of(page, r'<a rel="next" href="([^"]+)"') == {**kept, "page": ["2"]}
    second = await get_page(hub_web, **filters, page=2)
    assert len(row_names(second)) == 1
    # 换排序、换状态、清除都回到第 1 页；清除保留状态与排序
    assert query_of(second, r'aria-sort="ascending"><a class="hub-sort" href="([^"]+)"') == {**kept, "sort": ["-name"]}
    assert query_of(second, r'<a class="hub-view" href="([^"]+)"[^>]*>正常 ') == {**kept, "status": ["healthy"]}
    reset = query_of(second, r'<a class="pk-btn" data-variant="ghost" href="([^"]+)">清除</a>')
    assert reset == {"status": ["not_ready"], "sort": ["name"]}
    form = second.split('class="hub-filter-form"')[1].split("</form>")[0]
    assert '<input type="hidden" name="status" value="not_ready">' in form
    assert '<input type="hidden" name="sort" value="name">' in form
    assert 'name="page"' not in form and "筛选（3）" in second


async def test_search_text_is_escaped_and_trimmed(hub_web: HubWebEnv, make_node: MakeNode) -> None:
    await make_node(hub_web.owner, name=XSS_TEXT)
    page = await get_page(hub_web, q=f"  {XSS_TEXT} ")
    assert row_names(page) == [XSS_TEXT]
    assert XSS_TEXT not in page and f'value="{html.escape(XSS_TEXT)}"' in page


async def test_empty_states_say_why(hub_web: HubWebEnv, make_node: MakeNode) -> None:
    assert "还没有服务器接入" in table_body(await get_page(hub_web))
    await make_node(hub_web.owner, name="room")
    for params in ({"q": "nothing"}, {"status": "revoked"}, {"version": "v9.9.9"}):
        body = table_body(await get_page(hub_web, **params))
        assert "没有符合条件的服务器" in body and f'href="{LIST_PATH}"' in body, params
    beyond = await get_page(hub_web, page=9)
    assert "这一页没有内容" in table_body(beyond) and "hub-pagination" not in beyond


async def test_unknown_version_stays_selected(hub_web: HubWebEnv, make_node: MakeNode) -> None:
    await make_node(hub_web.owner, version=VERSION)
    page = await get_page(hub_web, version="v9.9.9")
    assert '<option value="v9.9.9" selected>' in page and f'<option value="{VERSION}">' in page


@pytest.mark.parametrize(
    "query",
    [
        "status=nope",
        "sort=nope",
        "sort=user_id",
        "sort=name;DROP TABLE node",
        "sort=--name",
        "policy=nope",
        "version=latest",
        "version=v1.0.0'",
        "page=0",
        "page=999999999",
        "q=%00",
        f"q={'x' * (MAX_ADMIN_SEARCH_LENGTH + 1)}",
    ],
)
async def test_invalid_parameters_are_rejected(hub_web: HubWebEnv, query: str) -> None:
    assert (await hub_web.client.get(f"{LIST_PATH}?{query}")).status_code == HTTP_UNPROCESSABLE


async def test_empty_filters_and_unknown_size_are_harmless(hub_web: HubWebEnv, make_node: MakeNode) -> None:
    for _ in range(ADMIN_PAGE_SIZE + 1):
        await make_node(hub_web.owner)
    page = await get_page(hub_web, status="", version="", policy="", q="", size=100_000)
    assert len(row_names(page)) == ADMIN_PAGE_SIZE


async def test_token_digest_is_never_shown(hub_web: HubWebEnv, make_node: MakeNode) -> None:
    node = await make_node(hub_web.owner)
    assert node.token_hash is not None and node.token_hash not in await get_page(hub_web)


@pytest.mark.parametrize(("role", "status_code"), [(Role.USER, 403), (Role.STAFF, 403), (Role.ADMIN, 200)])
async def test_only_managers_open_the_full_list(
    hub_web: HubWebEnv, make_hub_user: MakeHubUser, make_node: MakeNode, role: Role, status_code: int
) -> None:
    secret_name = f"room-{secrets.token_hex(4)}"
    await make_node(hub_web.owner, name=secret_name)
    client = hub_web.open_client()
    await hub_login(client, await make_hub_user(role=role))
    response = await client.get(LIST_PATH, params={"q": secret_name})
    assert response.status_code == status_code
    assert (f">{secret_name}</a>" in response.text) == (status_code == HTTP_OK)


# ---------------------------------------------------------------- 自己的服务器


async def test_own_list_shows_only_own_servers(
    hub_web: HubWebEnv, make_hub_user: MakeHubUser, make_node: MakeNode
) -> None:
    user = await make_hub_user()
    client = hub_web.open_client()
    await hub_login(client, user)
    empty = (await client.get("/nodes")).text
    assert "还没有接入服务器" in empty and 'href="/nodes/new"' in empty and "<table" not in empty
    await make_node(hub_web.owner, name="foreign")
    fresh = await make_node(user, name="fresh")
    ready = await make_node(user, name="ready", version=VERSION, last_seen_at=now_millis(), is_healthy=True)
    page = (await client.get("/nodes", params={"q": "foreign", "status": "healthy"})).text
    assert row_names(page) == ["fresh", "ready"]
    body = table_body(page)
    assert "还没装好" in body and f'href="/nodes/{fresh.public_id}/setup"' in body
    assert "正常" in body and VERSION in body and f'href="/nodes/{ready.public_id}"' in body
    assert f"/nodes/{ready.public_id}/setup" not in body
    assert "主人" not in page and 'href="/nodes/new"' in page


async def test_own_list_explains_the_limit(hub_web: HubWebEnv, make_node: MakeNode) -> None:
    for _ in range(MAX_NODES_PER_USER):
        await make_node(hub_web.owner)
    page = (await hub_web.client.get("/nodes")).text
    assert "/nodes/new" not in page and f"每人最多登记 {MAX_NODES_PER_USER} 台" in page


async def test_own_list_title_depends_on_the_shell(hub_web: HubWebEnv, make_hub_user: MakeHubUser) -> None:
    client = hub_web.open_client()
    await hub_login(client, await make_hub_user())
    assert '<h1 class="page-title">我接入的服务器</h1>' in (await hub_web.client.get("/nodes")).text
    assert '<h1 class="page-title">我的服务器</h1>' in (await client.get("/nodes")).text
