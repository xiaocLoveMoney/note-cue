"""管理后台的用户列表：状态视图、筛选栏、排序、分页、空状态、行内通过，以及不同角色看到的内容。"""

import html
import re

import httpx
import pytest
from sqlalchemy import update

from note_cue.consts.auth_consts import ADMIN_PAGE_SIZE, MAX_ADMIN_SEARCH_LENGTH, Role, UserStatus
from note_cue.dao import user_dao
from note_cue.dao.database import SessionFactory
from note_cue.dao.user_dao import UserQuery, UserSort
from note_cue.model.account_orm import AppUser
from tests.fakes import TestUser
from tests.hub.conftest import HubWebEnv, MakeHubUser, hub_login

HTTP_OK = 200
HTTP_FORBIDDEN = 403
HTTP_UNPROCESSABLE = 422
USERS_PATH = "/admin/users"
XSS_TEXT = "<script>alert(1)</script>"
EARLIER = 1_700_000_000_000
LATER = 1_700_000_100_000
SMALL_PAGE = 2
VIEW_PATTERN = re.compile(r'<a class="hub-view" href="([^"]*)"([^>]*)>(\S+) <span[^>]*>(\d+)</span></a>')
NAME_PATTERN = re.compile(r'<a class="link mono" href="/admin/users/\d+" data-row-link>([^<]+)</a>')
ROW_PATTERN = re.compile(r"<tr data-row>.*?</tr>", re.S)
HEADER_PATTERN = re.compile(r'<th scope="col"([^>]*)>(.*?)</th>', re.S)
EMPTY_PATTERN = re.compile(r'<td class="hub-empty"[^>]*>(.*?)</td>', re.S)


async def set_last_login(sessions: SessionFactory, user: TestUser, millis: int) -> None:
    async with sessions() as session:
        await session.execute(update(AppUser).where(AppUser.id == user.id).values(last_login_at=millis))
        await session.commit()


async def fetch(client: httpx.AsyncClient, **params: str | int) -> str:
    response = await client.get(USERS_PATH, params=params)
    assert response.status_code == HTTP_OK
    return response.text


def row_of(page: str, username: str) -> str:
    return next(row for row in ROW_PATTERN.findall(page) if f">{username}</a>" in row)


# ---------- 数据访问：排序 ----------


async def list_names(sessions: SessionFactory, sort: UserSort, page: int = 1, size: int = ADMIN_PAGE_SIZE) -> list[str]:
    async with sessions() as session:
        rows, _ = await user_dao.list_users_page(session, UserQuery(None, None, "", page, size, sort))
    return [row.username for row in rows]


async def test_sort_orders_and_nulls_last(hub_sessions: SessionFactory, make_hub_user: MakeHubUser) -> None:
    bob = await make_hub_user(username="bob")
    await make_hub_user(username="dave")
    alice = await make_hub_user(username="alice")
    await make_hub_user(username="carol")
    await set_last_login(hub_sessions, bob, LATER)
    await set_last_login(hub_sessions, alice, EARLIER)
    expected = {
        UserSort.CREATED_DESC: ["carol", "alice", "dave", "bob"],
        UserSort.CREATED: ["bob", "dave", "alice", "carol"],
        UserSort.USERNAME: ["alice", "bob", "carol", "dave"],
        UserSort.USERNAME_DESC: ["dave", "carol", "bob", "alice"],
        # 没登录过的不论升降序都在最后，彼此之间新注册的在前
        UserSort.LAST_LOGIN: ["alice", "bob", "carol", "dave"],
        UserSort.LAST_LOGIN_DESC: ["bob", "alice", "carol", "dave"],
    }
    assert set(expected) == set(UserSort)
    for sort, names in expected.items():
        assert await list_names(hub_sessions, sort) == names, sort


async def test_default_sort_is_newest_first(hub_sessions: SessionFactory, make_hub_user: MakeHubUser) -> None:
    users = [await make_hub_user() for _ in range(3)]
    async with hub_sessions() as session:
        rows, total = await user_dao.list_users_page(session, UserQuery(None, None, "", 1, ADMIN_PAGE_SIZE))
    assert total == len(users)
    assert [row.id for row in rows] == sorted((user.id for user in users), reverse=True)


async def test_ties_do_not_repeat_across_pages(hub_sessions: SessionFactory, make_hub_user: MakeHubUser) -> None:
    users = [await make_hub_user() for _ in range(5)]
    for user in users[:3]:
        await set_last_login(hub_sessions, user, LATER)
    seen: list[str] = []
    for page in (1, 2, 3):
        seen += await list_names(hub_sessions, UserSort.LAST_LOGIN_DESC, page, SMALL_PAGE)
    assert sorted(seen) == sorted(user.username for user in users)


# ---------- 页头与状态视图 ----------


async def test_header_links_to_invites(hub_web: HubWebEnv) -> None:
    page = await fetch(hub_web.client)
    assert re.search(r'<a class="pk-btn" href="/admin/invites">\s*生成邀请码</a>', page)
    assert "/static/css/admin.css" not in page and "admin-chips" not in page


async def test_views_count_all_accounts_and_keep_other_filters(hub_web: HubWebEnv, make_hub_user: MakeHubUser) -> None:
    for status in (UserStatus.PENDING, UserStatus.PENDING, UserStatus.DISABLED):
        await make_hub_user(status=status)
    page = await fetch(hub_web.client, status="pending", role="user", q="nobody", sort="username", page=1)
    views = VIEW_PATTERN.findall(page)
    # 数量是全部账号里的，不随搜索与角色变化；全部 = 各状态之和（含 owner）
    assert [(text, int(count)) for _, _, text, count in views] == [
        ("全部", 4),
        ("待审核", 2),
        ("正常", 1),
        ("已禁用", 1),
        ("已拒绝", 0),
    ]
    assert [text for _, attrs, text, _ in views if "aria-current" in attrs] == ["待审核"]
    assert all('title="全部账号中的数量"' in attrs for _, attrs, _, _ in views)
    for href, _, _, _ in views:
        assert "role=user" in href and "q=nobody" in href and "sort=username" in href and "page=" not in href
    assert "等待审核 <a" not in page


async def test_pending_view_lists_only_pending(hub_web: HubWebEnv, make_hub_user: MakeHubUser) -> None:
    await make_hub_user(username="waiting_one", status=UserStatus.PENDING)
    await make_hub_user(username="active_one")
    assert NAME_PATTERN.findall(await fetch(hub_web.client, status="pending")) == ["waiting_one"]


# ---------- 筛选栏 ----------


async def test_filter_bar_keeps_view_and_sort(hub_web: HubWebEnv, make_hub_user: MakeHubUser) -> None:
    await make_hub_user(username="staff_li", role=Role.STAFF)
    await make_hub_user(username="user_li")
    page = await fetch(hub_web.client, status="active", role="staff", q=" LI ", sort="username")
    assert NAME_PATTERN.findall(page) == ["staff_li"]
    bar = re.search(r'<form class="hub-filter-form".*?</form>', page, re.S)
    assert bar is not None
    assert '<input type="hidden" name="status" value="active">' in bar[0]
    assert '<input type="hidden" name="sort" value="username">' in bar[0]
    assert re.search(r'<input class="pk-input" type="search" name="q" value="LI" maxlength="64"', bar[0])
    assert re.search(r'<select class="pk-select" name="role" aria-label="角色" data-autosubmit>', bar[0])
    assert re.findall(r'<option value="(\w*)" selected>', bar[0]) == ["staff"]
    assert "筛选（2）" in page
    # 清除只去掉搜索与角色，状态视图与排序留着
    assert 'href="/admin/users?status=active&amp;sort=username">清除</a>' in bar[0]


async def test_filter_bar_is_quiet_by_default(hub_web: HubWebEnv) -> None:
    page = await fetch(hub_web.client)
    assert ">清除</a>" not in page and "筛选（" not in page
    assert 'name="sort"' not in page and 'name="status"' not in page


async def test_search_escapes_wildcards_and_output(hub_web: HubWebEnv, make_hub_user: MakeHubUser) -> None:
    await make_hub_user(username="plain", nickname=XSS_TEXT)
    assert NAME_PATTERN.findall(await fetch(hub_web.client, q="%")) == []
    page = await fetch(hub_web.client, q=XSS_TEXT)
    assert NAME_PATTERN.findall(page) == ["plain"]
    assert XSS_TEXT not in page and html.escape(XSS_TEXT) in page


@pytest.mark.parametrize(
    "query",
    [
        "sort=nope",
        "sort=",
        "sort=--created",
        "sort=password_hash",
        "sort=id;drop",
        "status=nope",
        "role=nope",
        "page=0",
        "q=" + "a" * (MAX_ADMIN_SEARCH_LENGTH + 1),
    ],
)
async def test_invalid_parameters_are_422(hub_web: HubWebEnv, query: str) -> None:
    assert (await hub_web.client.get(f"{USERS_PATH}?{query}")).status_code == HTTP_UNPROCESSABLE


async def test_page_size_cannot_be_raised(hub_web: HubWebEnv, make_hub_user: MakeHubUser) -> None:
    for _ in range(ADMIN_PAGE_SIZE):
        await make_hub_user()
    page = await fetch(hub_web.client, size=1000, page_size=1000)
    assert len(NAME_PATTERN.findall(page)) == ADMIN_PAGE_SIZE


# ---------- 数据表 ----------


async def test_columns_and_sort_headers(hub_web: HubWebEnv) -> None:
    headers = HEADER_PATTERN.findall(await fetch(hub_web.client, role="owner"))
    texts = [re.sub(r"<[^>]+>", "", body).strip() for _, body in headers]
    assert texts == ["用户", "角色", "状态", "邮箱", "二步验证", "注册时间", "最近登录", "操作"]
    linked = {text: body for text, (_, body) in zip(texts, headers, strict=True) if "hub-sort" in body}
    # 第一次点：时间从新到旧，用户名从 a 到 z；默认就是注册时间倒序，再点变升序
    assert 'href="/admin/users?role=owner&amp;sort=username"' in linked["用户"]
    assert 'href="/admin/users?role=owner&amp;sort=created"' in linked["注册时间"]
    assert 'href="/admin/users?role=owner&amp;sort=-last_login"' in linked["最近登录"]
    assert set(linked) == {"用户", "注册时间", "最近登录"}
    sorted_columns = [text for text, (attrs, _) in zip(texts, headers, strict=True) if "aria-sort" in attrs]
    assert sorted_columns == ["注册时间"]


async def test_narrow_screen_keeps_three_columns(hub_web: HubWebEnv) -> None:
    page = await fetch(hub_web.client)
    headers = HEADER_PATTERN.findall(page)
    kept = [re.sub(r"<[^>]+>", "", body).strip() for attrs, body in headers if "hub-col-wide" not in attrs]
    assert kept == ["用户", "状态", "操作"]
    hidden_cells = row_of(page, hub_web.owner.username).count('<td class="hub-col-wide">')
    assert hidden_cells == len(headers) - len(kept)


async def test_sort_parameter_orders_rows(hub_web: HubWebEnv, make_hub_user: MakeHubUser) -> None:
    for name in ("beta", "alpha", "gamma"):
        await make_hub_user(username=name)
    page = await fetch(hub_web.client, sort="-username", role="user")
    assert NAME_PATTERN.findall(page) == ["gamma", "beta", "alpha"]
    assert 'aria-sort="descending"' in page


async def test_row_shows_status_with_icon_and_masked_email(hub_web: HubWebEnv, make_hub_user: MakeHubUser) -> None:
    icons = {
        UserStatus.PENDING: ("待审核", "icon-clock"),
        UserStatus.ACTIVE: ("正常", "icon-check"),
        UserStatus.DISABLED: ("已禁用", "icon-block"),
        UserStatus.REJECTED: ("已拒绝", "icon-x"),
    }
    for status in icons:
        await make_hub_user(username=f"u_{status.value}", email=f"{status.value}@example.com", status=status)
    page = await fetch(hub_web.client, role="user")
    for status, (text, icon) in icons.items():
        row = row_of(page, f"u_{status.value}")
        assert text in row and icon in row and "hub-status" in row, status
        assert f"{status.value[0]}***@example.com" in row and f"{status.value}@example.com" not in row
        assert "未验证" in row and "未开启" in row and "普通用户" in row and "—" in row


async def test_pagination_keeps_filters_and_drops_notice(hub_web: HubWebEnv, make_hub_user: MakeHubUser) -> None:
    for _ in range(ADMIN_PAGE_SIZE + 1):
        await make_hub_user()
    page = await fetch(hub_web.client, role="user", sort="username", notice="approved")
    assert f"1–{ADMIN_PAGE_SIZE} / 共 {ADMIN_PAGE_SIZE + 1}<" in page
    assert 'href="/admin/users?role=user&amp;sort=username&amp;page=2"' in page
    second = await fetch(hub_web.client, role="user", sort="username", page=2)
    assert len(NAME_PATTERN.findall(second)) == 1
    # 换排序回到第 1 页
    assert 'href="/admin/users?role=user&amp;sort=-username"' in second


# ---------- 空状态 ----------


@pytest.mark.parametrize(
    ("params", "text", "href"),
    [
        ({"status": "pending"}, "没有等待审核的账号了", "/admin/users"),
        ({"status": "disabled"}, "没有已禁用的账号", "/admin/users"),
        ({"q": "nobody"}, "没有符合条件的账号", "/admin/users"),
        ({"status": "pending", "role": "staff"}, "没有符合条件的账号", "/admin/users?status=pending"),
        ({"page": 9}, "这一页没有账号", "/admin/users"),
    ],
)
async def test_empty_states_offer_next_step(
    hub_web: HubWebEnv, params: dict[str, str | int], text: str, href: str
) -> None:
    page = await fetch(hub_web.client, **params)
    cell = EMPTY_PATTERN.search(page)
    assert cell is not None and text in cell[1] and f'href="{href}"' in cell[1]
    assert "hub-pagination" not in page


# ---------- 行内操作与角色 ----------


@pytest.mark.parametrize("role", [Role.STAFF, Role.ADMIN])
async def test_console_roles_can_approve_from_list(hub_web: HubWebEnv, make_hub_user: MakeHubUser, role: Role) -> None:
    operator = await make_hub_user(role=role, username="operator")
    target = await make_hub_user(username="newcomer", status=UserStatus.PENDING)
    client = hub_web.open_client()
    csrf = await hub_login(client, operator)
    page = await fetch(client, status="pending")
    row = row_of(page, "newcomer")
    action = f"{USERS_PATH}/{target.id}/approve"
    assert f'action="{action}"' in row and 'name="csrf_token"' in row and 'value="pending"' in row
    assert "拒绝" not in row and f'href="{USERS_PATH}/{target.id}"' in row
    forged = await client.post(action, data={"csrf_token": "forged", "return_to": "pending"})
    assert forged.status_code == HTTP_FORBIDDEN
    response = await client.post(action, data={"csrf_token": csrf, "return_to": "pending"})
    assert response.headers["location"].startswith(f"{USERS_PATH}?status=pending&notice=approved")
    assert "newcomer" not in await fetch(client, status="pending")


async def test_only_pending_rows_have_approve(hub_web: HubWebEnv, make_hub_user: MakeHubUser) -> None:
    await make_hub_user(username="waiting", status=UserStatus.PENDING)
    await make_hub_user(username="settled")
    page = await fetch(hub_web.client)
    assert "/approve" in row_of(page, "waiting") and 'value="all"' in row_of(page, "waiting")
    assert "/approve" not in row_of(page, "settled") and "详情" in row_of(page, "settled")


async def test_ordinary_user_cannot_open_list(hub_web: HubWebEnv, make_hub_user: MakeHubUser) -> None:
    client = hub_web.open_client()
    await hub_login(client, await make_hub_user())
    assert (await client.get(USERS_PATH)).status_code == HTTP_FORBIDDEN
