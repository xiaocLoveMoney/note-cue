"""管理后台的外壳：两种外壳各给谁看、侧栏分组与待审核数、登录去处、样式引用，以及共用的页面部件。"""

import re
from html import unescape
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse

from note_cue.api.deps import STATIC_DIR
from note_cue.consts.auth_consts import Permission, Role, UserStatus
from note_cue_hub.api.confirm_page import ConfirmFact, ConfirmPage, Crumb, render_confirm_page
from note_cue_hub.api.render import (
    CONSOLE_NAV,
    HUB_STATIC_DIR,
    HUB_TEMPLATE_DIR,
    NavEntry,
    NavGroup,
    build_templates,
    page_window,
    visible_nav,
)
from note_cue_hub.app_context import HubContext
from note_cue_hub.consts.auth_consts import HubPermission
from note_cue_hub.consts.web_consts import ADMIN_OVERVIEW_PATH, NODES_PATH, HubNavKey
from tests.hub.conftest import HubWebEnv, MakeHubUser, hub_login

MANAGEMENT = (Role.STAFF, Role.ADMIN, Role.OWNER)
CONSOLE_WORD = "管理后台"
CONSOLE_CSS = ("hub-tokens.css", "hub-shell.css", "hub-ui.css")
STAFF_GROUPS = [("", ["概览"]), ("账号与访问", ["用户", "邀请码"])]
ADMIN_GROUPS = [
    *STAFF_GROUPS,
    ("服务器与版本", ["服务器", "版本"]),
    ("系统", ["审计日志", "系统设置"]),
]
GROUPS_BY_ROLE = {Role.STAFF: STAFF_GROUPS, Role.ADMIN: ADMIN_GROUPS, Role.OWNER: ADMIN_GROUPS}
ADMIN_PAGES = (
    "/admin",
    "/admin/users",
    "/admin/invites",
    "/admin/nodes",
    "/admin/releases",
    "/admin/audit",
    "/admin/system",
)
APP_JS_HOOKS = (
    'id="main"',
    'class="topbar"',
    'id="quick-settings"',
    "data-quick-settings ",
    "data-quick-settings-close",
    '<details class="account-menu" data-menu>',
    'class="menu-item"',
    'class="top-progress-bar"',
)
"""共用的 ``app.js`` 靠这些标记找元素，两种外壳都要有。"""
SIDEBAR_HOOKS = ('id="sidebar"', "data-nav-toggle", "data-drawer-close")
CONFIRM_PATH = "/test-only/confirm"
TAG_PATTERN = re.compile(r"<[^>]+>")
STYLESHEET_PATTERN = re.compile(r'<link rel="stylesheet" href="/static/css/([^"]+)">')
GROUP_PATTERN = re.compile(r'<section class="nav-group".*?</section>', re.S)
FORBIDDEN_MARKUP = re.compile(r"<style|\sstyle=|\son[a-z]+=|<script(?![^>]*\ssrc=)|https?://(?!www\.w3\.org)")
"""CSP 会拦下的写法：内联样式与脚本、外站资源。"""
PLACEHOLDER_PATTERN = re.compile(r' placeholder="[^"]*"')
"""占位文字只是显示，不会加载；「发布地址」的输入框用它显示默认网址。"""


def text_of(html: str) -> str:
    """去掉标签后的文字，空白合成一个空格。"""
    return " ".join(unescape(TAG_PATTERN.sub(" ", html)).split())


def sidebar_groups(page: str) -> list[tuple[str, list[str]]]:
    """侧栏的（分组标题, 各入口的文字）。"""
    groups = []
    for block in GROUP_PATTERN.findall(page):
        title = re.search(r'<h2 class="nav-group-title"[^>]*>([^<]*)</h2>', block)
        groups.append((title[1] if title else "", re.findall(r'<span class="nav-text">([^<]*)</span>', block)))
    return groups


async def login_client(env: HubWebEnv, make_hub_user: MakeHubUser, role: Role) -> httpx.AsyncClient:
    client = env.open_client()
    await hub_login(client, await make_hub_user(role=role, username="shell_user"))
    return client


# ---------- 两种外壳 ----------


@pytest.mark.parametrize("role", MANAGEMENT)
async def test_console_shell_groups_the_sidebar(hub_web: HubWebEnv, make_hub_user: MakeHubUser, role: Role) -> None:
    client = await login_client(hub_web, make_hub_user, role)
    page = (await client.get("/admin/users")).text
    assert sidebar_groups(page) == GROUPS_BY_ROLE[role]
    assert [hook for hook in (*APP_JS_HOOKS, *SIDEBAR_HOOKS) if hook not in page] == []
    current = re.findall(r'<a class="nav-item" href="([^"]+)" aria-current="page"', page)
    assert current == ["/admin/users"]
    assert "<title>用户 · notice·cue 管理后台</title>" in page


AUTH_BRAND_MARKUP = '<svg class="brand-word"'
BROKEN_BRAND_MARKUP = "<管理后台"


async def test_regular_user_shell_has_no_sidebar_and_no_console_wording(
    hub_web: HubWebEnv, make_hub_user: MakeHubUser
) -> None:
    client = await login_client(hub_web, make_hub_user, Role.USER)
    paths = (
        "/nodes",
        "/nodes/new",
        "/account",
        "/account/password",
        "/account/totp",
        "/account?tab=data",
        "/nodes/none",
    )
    for path in paths:
        page = (await client.get(path)).text
        assert CONSOLE_WORD not in page, path
        assert 'id="sidebar"' not in page and "nav-item" not in page and "data-nav-toggle" not in page, path
        assert [hook for hook in APP_JS_HOOKS if hook not in page] == [], path
        assert re.search(r'<a class="brand" href="/nodes">.*?我的服务器</span></a>', page, re.S), path


async def test_own_servers_and_account_live_in_the_avatar_menu(hub_web: HubWebEnv, make_hub_user: MakeHubUser) -> None:
    regular = await login_client(hub_web, make_hub_user, Role.USER)
    for client, path, items in (
        (hub_web.client, "/admin/users", ["我接入的服务器", "我的账号", "退出登录"]),
        (regular, "/nodes", ["我的服务器", "我的账号", "退出登录"]),
    ):
        page = (await client.get(path)).text
        menu = re.search(r'<details class="account-menu" data-menu>.*?</details>', page, re.S)
        assert menu
        assert [
            text_of(item)
            for item in re.findall(r'<(?:a|button)[^>]*class="menu-item".*?</(?:a|button)>', menu[0], re.S)
        ] == items
        assert 'href="/nodes"' in menu[0] and 'href="/account"' in menu[0]
        assert '<form method="post" action="/logout">' in menu[0] and 'name="csrf_token"' in menu[0]
    owner_page = (await hub_web.client.get("/admin/users")).text
    summary = re.search(r'<summary class="account-btn".*?</summary>', owner_page, re.S)
    assert summary and "所有者" in summary[0]


async def test_appearance_panel_offers_two_densities(hub_web: HubWebEnv) -> None:
    page = (await hub_web.client.get("/admin/users")).text
    assert re.findall(r'data-density-choice="(\w+)"', page) == ["default", "compact"]
    assert re.findall(r'data-theme-choice="(\w+)"', page) == ["light", "dark", "system"]


# ---------- 样式引用与 CSP ----------


async def test_only_signed_out_pages_use_the_front_shell(hub_web: HubWebEnv, make_hub_user: MakeHubUser) -> None:
    regular = await login_client(hub_web, make_hub_user, Role.USER)
    signed_in = [await hub_web.client.get(path) for path in (*ADMIN_PAGES, "/nodes", "/nodes/new", "/account", "/none")]
    signed_in += [await regular.get(path) for path in ("/nodes", "/account")]
    for response in signed_in:
        styles = STYLESHEET_PATTERN.findall(response.text)
        assert "shell.css" not in styles, response.url
        assert [name for name in CONSOLE_CSS if name not in styles] == [], response.url
        assert styles.index("app-tokens.css") < styles.index("hub-tokens.css") < styles.index("hub-shell.css")
        assert styles.index("components.css") < styles.index("hub-ui.css")
        assert FORBIDDEN_MARKUP.search(PLACEHOLDER_PATTERN.sub("", response.text)) is None, response.url
    visitor = hub_web.open_client()
    for path in ("/login", "/register", "/forgot-password"):
        page = (await visitor.get(path)).text
        styles = STYLESHEET_PATTERN.findall(page)
        assert "shell.css" in styles and "auth.css" in styles, path
        # 入口页的字标来自 _brand.html；外壳里同名的宏盖掉它时，这里会变成一个以「管理后台」为名的标签
        assert AUTH_BRAND_MARKUP in page and BROKEN_BRAND_MARKUP not in page, path
        assert [name for name in CONSOLE_CSS if name in styles] == [], path


def test_front_templates_do_not_use_hub_styles() -> None:
    for path in STATIC_DIR.parent.joinpath("templates").rglob("*.html"):
        assert "/static/css/hub" not in path.read_text(encoding="utf-8"), path


def test_hub_tokens_change_sizes_only() -> None:
    """覆盖只管尺寸：颜色一改，明暗两套对比度就要重新核对。触屏行高要跟着默认档重写，否则会被盖掉。"""
    css = re.sub(r"/\*.*?\*/", "", (HUB_STATIC_DIR / "css" / "hub-tokens.css").read_text(encoding="utf-8"), flags=re.S)
    assert re.search(r"#[0-9a-fA-F]{3,8}\b|rgb\(|oklch\(|color-mix", css) is None
    coarse = re.search(r"@media \(pointer: coarse\) \{(.*?)\n\}", css, re.S)
    assert coarse and "--row-height: 44px" in coarse[1] and '[data-density="default"]' in coarse[1]
    root = re.search(r":root \{(.*?)\}", css, re.S)
    assert root and "--row-" not in root[1]


# ---------- 待审核数 ----------


async def test_pending_count_shows_only_real_work(hub_web: HubWebEnv, make_hub_user: MakeHubUser) -> None:
    assert "nav-count" not in (await hub_web.client.get("/admin/audit")).text
    for _ in range(2):
        await make_hub_user(status=UserStatus.PENDING)
    staff = await login_client(hub_web, make_hub_user, Role.STAFF)
    for client in (hub_web.client, staff):
        page = (await client.get("/admin/users")).text
        counts = re.findall(
            r'<a class="nav-item" href="([^"]+)"[^>]*>(?:(?!</a>).)*?<span class="nav-count.*?</a>', page, re.S
        )
        assert counts == ["/admin/users"]
        assert re.search(
            r'<span class="nav-count numeric">2<span class="visually-hidden"> 个待审核</span></span>', page
        )


async def test_pending_count_is_hidden_until_the_account_is_usable(
    hub_web: HubWebEnv, make_hub_user: MakeHubUser
) -> None:
    await make_hub_user(status=UserStatus.PENDING)
    client = hub_web.open_client()
    await hub_login(client, await make_hub_user(role=Role.STAFF, username="new_staff", must_change_password=True))
    page = (await client.get("/account/password")).text
    assert "nav-count" not in page


# ---------- 去处与概览 ----------


@pytest.mark.parametrize("role", list(Role))
async def test_home_depends_on_permissions(hub_web: HubWebEnv, make_hub_user: MakeHubUser, role: Role) -> None:
    client = await login_client(hub_web, make_hub_user, role)
    response = await client.get("/")
    expected = NODES_PATH if role == Role.USER else ADMIN_OVERVIEW_PATH
    assert (response.status_code, response.headers["location"]) == (303, expected)
    assert (await client.get(expected)).status_code == 200


async def test_overview_is_for_management_roles(hub_web: HubWebEnv, make_hub_user: MakeHubUser) -> None:
    regular = await login_client(hub_web, make_hub_user, Role.USER)
    assert (await regular.get("/admin")).status_code == 403
    visitor = hub_web.open_client()
    assert (await visitor.get("/admin")).headers["location"] == "/login"


@pytest.mark.parametrize(
    ("role", "titles"),
    [
        (Role.STAFF, ["待处理"]),
        (Role.ADMIN, ["待处理", "版本推荐", "系统状态", "最近操作"]),
        (Role.OWNER, ["待处理", "版本推荐", "系统状态", "最近操作"]),
    ],
)
async def test_overview_skeleton_shows_what_the_role_may_see(
    hub_web: HubWebEnv, make_hub_user: MakeHubUser, role: Role, titles: list[str]
) -> None:
    page = (await (await login_client(hub_web, make_hub_user, role)).get("/admin")).text
    assert '<h1 class="page-title">概览</h1>' in page
    assert re.findall(r'<h2 class="hub-panel-title"[^>]*>([^<]*)</h2>', page) == titles
    assert re.findall(r'<a class="nav-item" href="([^"]+)" aria-current="page"', page) == ["/admin"]


def test_sidebar_takes_another_entry_without_template_changes() -> None:
    """以后加「监控」只需要在分组里加一行；整组都没有权限时连标题一起不显示。"""
    servers = next(group for group in CONSOLE_NAV if group.title == "服务器与版本")
    extra = NavEntry(HubNavKey.ADMIN_OVERVIEW, "/admin/extra", "timer", "多出来的", HubPermission.NODE_VIEW_ALL)
    groups = (NavGroup(servers.title, (*servers.entries, extra)),)
    assert [entry.text for entry in visible_nav(groups, Role.ADMIN)[0].entries] == ["服务器", "版本", "多出来的"]
    assert visible_nav(groups, Role.STAFF) == []
    assert {entry.permission for group in CONSOLE_NAV for entry in group.entries} >= {Permission.USER_VIEW_META}


# ---------- 共用部件 ----------


@pytest.fixture
def render_macro(hub_context: HubContext):
    """渲染一段用到 ``_ui.html`` 的模板。"""
    environment = build_templates(hub_context).env
    request = SimpleNamespace(
        url=SimpleNamespace(path="/admin/users"), query_params={"q": "li", "page": "3", "notice": "saved"}, session={}
    )

    def render(source: str, **values: object) -> str:
        template = environment.from_string('{% import "_ui.html" as hub with context %}' + source)
        return template.render(request=request, **values)

    return render


def test_status_carries_icon_text_and_colour(render_macro) -> None:
    for tone, icon, variant in (
        ("ok", "check", "success"),
        ("waiting", "clock", "warning"),
        ("running", "refresh", "default"),
        ("attention", "timer", "warning"),
        ("partial", "alert", "warning"),
        ("problem", "alert", "destructive"),
        ("stopped", "block", "secondary"),
        ("ended", "x", "secondary"),
        ("incomplete", "more", "outline"),
    ):
        html = render_macro("{{ hub.status(tone, '说明<b>') }}", tone=tone)
        assert f'data-variant="{variant}"' in html and f"icon-{icon}" in html and "说明&lt;b&gt;" in html, tone


def test_page_header_and_breadcrumb(render_macro) -> None:
    html = render_macro(
        "{% call hub.page_header('书房', '一句说明', [('服务器', '/admin/nodes')], hub.status('ok', '正常')) %}"
        "<button>断开</button>{% endcall %}"
    )
    assert '<nav class="hub-crumbs" aria-label="面包屑">' in html
    assert '<a data-back href="/admin/nodes">服务器</a>' in html
    assert '<li aria-current="page">书房</li>' in html
    assert '<h1 class="page-title">书房</h1>' in html and "正常" in html and "<button>断开</button>" in html
    plain = render_macro("{{ hub.page_header('用户') }}")
    assert "hub-crumbs" not in plain and "page-actions" not in plain


def test_view_tabs_and_filter_bar(render_macro) -> None:
    tabs = render_macro(
        "{{ hub.view_tabs('按状态查看', [('全部', '/u', false, 12), "
        "('待审核', '/u?status=pending', true, 2)], '全部账号中的数量') }}"
    )
    assert tabs.count("aria-current") == 1 and 'href="/u?status=pending" aria-current="page"' in tabs
    assert 'title="全部账号中的数量"' in tabs
    bar = render_macro(
        "{% call hub.filter_bar('/admin/users', 2, '/admin/users', {'status': 'pending', 'role': ''}) %}"
        "<input name='q'>{% endcall %}"
    )
    assert re.search(r'<details class="hub-filter" data-filter open>\s*<summary>筛选（2）', bar)
    assert '<form class="hub-filter-form" method="get" action="/admin/users" role="search" data-list>' in bar
    assert '<input type="hidden" name="status" value="pending">' in bar and 'name="role"' not in bar
    assert ">筛选</button>" in bar and ">清除</a>" in bar
    idle = render_macro("{% call hub.filter_bar('/x', 0, '/x') %}{% endcall %}")
    assert "清除" not in idle and "<summary>筛选" in idle and "（" not in idle


def test_sort_header_flips_direction_and_goes_back_to_page_one(render_macro) -> None:
    source = "{{ hub.sort_header('注册时间', 'created', sort, '-') }}"
    newest = render_macro(source, sort="-created")
    assert 'aria-sort="descending"' in newest and 'href="/admin/users?q=li&amp;sort=created"' in newest
    assert "icon-arrow-down" in newest
    oldest = render_macro(source, sort="created")
    assert 'aria-sort="ascending"' in oldest and "sort=-created" in oldest and "icon-arrow-up" in oldest
    other = render_macro(source, sort="username")
    assert "aria-sort" not in other and "sort=-created" in other and "icon-arrow" not in other
    assert '<th scope="col">' in other
    wide = render_macro("{{ hub.sort_header('注册时间', 'created', sort, '-', 'hub-col-wide') }}", sort="created")
    assert '<th scope="col" class="hub-col-wide" aria-sort="ascending">' in wide


def test_panel_count_is_outside_the_heading_and_readable(render_macro) -> None:
    html = render_macro(
        "{% call hub.panel('待处理', 'todo', ('查看全部', '/admin/audit'), count=4) %}<p>内容</p>{% endcall %}"
    )
    assert '<h2 class="hub-panel-title" id="todo-title">待处理</h2>' in html
    assert '<span class="hub-panel-count numeric">4<span class="visually-hidden"> 条</span></span>' in html
    assert 'href="/admin/audit">查看全部</a>' in html and "<p>内容</p>" in html
    for source in ("hub.panel('待处理', 'todo')", "hub.panel('待处理', 'todo', count=0)"):
        assert "hub-panel-count" not in render_macro("{% call " + source + " %}{% endcall %}")


def test_table_empty_row_and_pagination(render_macro) -> None:
    table = render_macro(
        "{% call hub.data_table('用户列表') %}"
        "<tbody>{{ hub.empty_row(3, '没有符合条件的账号', '/admin/users', '清除筛选') }}</tbody>{% endcall %}"
    )
    assert '<caption class="visually-hidden">用户列表</caption>' in table and 'tabindex="0"' in table
    assert '<td class="hub-empty" colspan="3">' in table and 'href="/admin/users">清除筛选</a>' in table

    def pages(page: int, page_count: int, total: int) -> str:
        listing = SimpleNamespace(page=page, size=20, page_size=20, page_count=page_count, total=total)
        return render_macro("{{ hub.pagination(listing) }}", listing=listing)

    single = pages(1, 1, 12)
    assert "1–12 / 共 12" in text_of(single) and "<a" not in single
    middle = pages(3, 9, 170)
    assert "41–60 / 共 170" in text_of(middle)
    assert re.search(r'<a [^>]*aria-current="page"[^>]*>3</a>', middle)
    assert "notice" not in middle and "q=li" in middle and 'rel="prev"' in middle and 'rel="next"' in middle
    assert pages(1, 1, 0).strip() == ""


@pytest.mark.parametrize(
    ("page", "page_count", "expected"),
    [
        (1, 1, [1]),
        (2, 5, [1, 2, 3, 4, 5]),
        (1, 9, [1, 2, None, 9]),
        (5, 9, [1, None, 4, 5, 6, None, 9]),
        (3, 9, [1, 2, 3, 4, None, 9]),
        (9, 9, [1, None, 8, 9]),
        (40, 9, [1, None, 9]),
    ],
)
def test_page_window_keeps_ends_and_neighbours(page: int, page_count: int, expected: list[int | None]) -> None:
    assert page_window(page, page_count) == expected


# ---------- 确认页 ----------


def confirm_page(**changes: object) -> ConfirmPage:
    values = {
        "nav": HubNavKey.ADMIN_USERS,
        "title": "删除 zhang<wei？",
        "crumbs": (Crumb("用户", "/admin/users"), Crumb("zhang<wei", "/admin/users/4")),
        "current": "删除账号",
        "facts": (ConfirmFact("会发生什么", "账号资料立即删除"), ConfirmFact("能否撤销", "不能")),
        "action": "/admin/users/4/delete",
        "submit_text": "永久删除",
        "cancel_href": "/admin/users/4",
    }
    return ConfirmPage(**{**values, **changes})


@pytest.mark.parametrize("needs_reauth", [True, False])
async def test_confirm_page_only_submits_on_the_last_step(hub_web: HubWebEnv, needs_reauth: bool) -> None:
    """本期没有页面用它：用只在测试里注册的地址渲染，证明模板本身可用。"""
    app: FastAPI = hub_web.client._transport.app

    async def show(request: Request) -> HTMLResponse:
        page = confirm_page(needs_reauth=needs_reauth, error="口令不正确", hidden_fields={"return_to": "all"})
        return await render_confirm_page(request, page)

    app.add_api_route(CONFIRM_PATH, show, methods=["GET"])
    page = (await hub_web.client.get(CONFIRM_PATH)).text
    assert "删除 zhang&lt;wei？" in page and "<wei" not in page
    assert text_of(re.search(r'<nav class="hub-crumbs".*?</nav>', page, re.S)[0]) == "用户 zhang<wei 删除账号"
    form = re.search(
        r'<form class="hub-confirm-form" method="post" action="/admin/users/4/delete".*?</form>', page, re.S
    )
    assert form
    assert 'name="csrf_token"' in form[0] and '<input type="hidden" name="return_to" value="all">' in form[0]
    assert ('name="current_password"' in form[0]) is needs_reauth
    assert '<button type="submit" class="pk-btn" data-variant="destructive">永久删除</button>' in form[0]
    assert re.search(r'<a class="pk-btn" data-variant="ghost" href="/admin/users/4">取消</a>', form[0])
    assert 'role="alert"' in page and "口令不正确" in page
    assert page.count('data-variant="destructive"') == 2
    assert FORBIDDEN_MARKUP.search(page) is None


def test_no_template_marks_user_content_as_safe() -> None:
    sources = {path: path.read_text(encoding="utf-8") for path in Path(HUB_TEMPLATE_DIR).rglob("*.html")}
    assert [path for path, source in sources.items() if re.search(r"\|\s*safe\b", source)] == []
