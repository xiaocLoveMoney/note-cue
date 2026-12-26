"""模板引擎、静态文件、侧栏与页面渲染。

外壳、账号页、注册页是管理后台自己的；登录、找回口令等页面与样式直接用事务前台的，但只限
``SHARED_TEMPLATES`` 与 ``SHARED_STATIC_FILES`` 里列出的文件，名单外的一律当作不存在。
"""

import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from jinja2 import BaseLoader, ChoiceLoader, Environment, FileSystemLoader, TemplateNotFound, select_autoescape

import note_cue.api
from note_cue import PRODUCT_NAME
from note_cue.api.security import CurrentUser, current_user
from note_cue.api.web_app import CachedStaticFiles
from note_cue.api.web_common import ACCOUNT_FORM_LIMITS, page_url
from note_cue.clock import format_local
from note_cue.consts.auth_consts import Permission, Role, UserStatus
from note_cue.consts.web_consts import DATETIME_DISPLAY_FORMAT
from note_cue.dao import user_dao
from note_cue_hub.api.deps import get_context
from note_cue_hub.api.hub_security import granted_permissions, is_console_user
from note_cue_hub.app_context import HubContext
from note_cue_hub.consts.auth_consts import HubPermission, has_hub_permission
from note_cue_hub.consts.web_consts import (
    ADMIN_AUDIT_PATH,
    ADMIN_INVITES_PATH,
    ADMIN_NODES_PATH,
    ADMIN_OVERVIEW_PATH,
    ADMIN_RELEASES_PATH,
    ADMIN_SYSTEM_PATH,
    ADMIN_USERS_PATH,
    CONSOLE_TITLE,
    SHARED_STATIC_FILES,
    SHARED_TEMPLATES,
    HubNavKey,
)

FRONT_API_DIR = Path(note_cue.api.__file__).parent
FRONT_TEMPLATE_DIR = FRONT_API_DIR / "templates"
FRONT_STATIC_DIR = FRONT_API_DIR / "static"
HUB_DIR = Path(__file__).parent.parent
HUB_TEMPLATE_DIR = HUB_DIR / "templates"
HUB_STATIC_DIR = HUB_DIR / "static"
EMPTY_DISPLAY = "—"
DEFAULT_BADGE_VARIANT = "outline"

LABELS: dict[str, str] = {
    Role.USER: "普通用户",
    Role.STAFF: "协管",
    Role.ADMIN: "管理员",
    Role.OWNER: "所有者",
    UserStatus.PENDING: "待审核",
    UserStatus.ACTIVE: "正常",
    UserStatus.DISABLED: "已禁用",
    UserStatus.REJECTED: "已拒绝",
}
"""模板过滤器 ``label`` 的文案；没列出的值原样显示。"""
BADGE_VARIANTS: dict[str, str] = {
    UserStatus.PENDING: "warning",
    UserStatus.ACTIVE: "success",
    UserStatus.DISABLED: "secondary",
    UserStatus.REJECTED: "secondary",
}
"""枚举值对应的徽章样式（``.pk-badge`` 的 ``data-variant``）；没列出的用描边样式。

已禁用是有意为之的结果，不是故障，所以是灰的；红色只留给要处理的问题。
"""
PAGE_NEIGHBOURS = 1
"""分页条里当前页左右各显示几个页码。"""


@dataclass(frozen=True, slots=True)
class NavEntry:
    """侧栏的一个入口。"""

    key: HubNavKey
    href: str
    icon: str
    text: str
    permission: Permission | HubPermission


@dataclass(frozen=True, slots=True)
class NavGroup:
    """侧栏的一组入口。加一个入口只要在这里加一行，外壳模板不用改。"""

    title: str
    """分组标题；为空时不显示标题。"""
    entries: tuple[NavEntry, ...]


@dataclass(frozen=True, slots=True)
class NavCount:
    """入口右侧的数字，只给等着人处理的事用。"""

    value: int
    hint: str
    """跟在数字后面给读屏的说明。"""


CONSOLE_NAV = (
    NavGroup(
        "",
        (
            NavEntry(
                HubNavKey.ADMIN_OVERVIEW, ADMIN_OVERVIEW_PATH, "layout-dashboard", "概览", Permission.USER_VIEW_META
            ),
        ),
    ),
    NavGroup(
        "账号与访问",
        (
            NavEntry(HubNavKey.ADMIN_USERS, ADMIN_USERS_PATH, "users", "用户", Permission.USER_VIEW_META),
            NavEntry(HubNavKey.ADMIN_INVITES, ADMIN_INVITES_PATH, "ticket", "邀请码", Permission.INVITE_MANAGE),
        ),
    ),
    NavGroup(
        "服务器与版本",
        (
            NavEntry(HubNavKey.ADMIN_NODES, ADMIN_NODES_PATH, "server", "服务器", HubPermission.NODE_VIEW_ALL),
            NavEntry(HubNavKey.ADMIN_RELEASES, ADMIN_RELEASES_PATH, "package", "版本", HubPermission.RELEASE_VIEW),
        ),
    ),
    NavGroup(
        "系统",
        (
            NavEntry(HubNavKey.ADMIN_AUDIT, ADMIN_AUDIT_PATH, "history", "审计日志", Permission.AUDIT_VIEW),
            NavEntry(HubNavKey.ADMIN_SYSTEM, ADMIN_SYSTEM_PATH, "settings", "系统设置", Permission.SYSTEM_SETTINGS),
        ),
    ),
)
"""管理端侧栏，按权限显示。隐藏入口不是权限校验，每条管理路由自己还要校验。"""


class SharedTemplateLoader(BaseLoader):
    """只加载名单内的事务前台模板。"""

    def __init__(self, directory: Path, allowed: frozenset[str]) -> None:
        """
        Args:
            directory: 事务前台的模板目录。
            allowed: 允许加载的模板名。
        """
        self._loader = FileSystemLoader(directory)
        self._allowed = allowed

    def get_source(self, environment: Environment, template: str) -> tuple[str, str, Callable[[], bool]]:
        """读模板源码。

        Raises:
            TemplateNotFound: 不在名单内，或文件不存在。
        """
        if template not in self._allowed:
            raise TemplateNotFound(template)
        return self._loader.get_source(environment, template)


class HubStaticFiles(CachedStaticFiles):
    """静态文件：先找管理后台自己的目录，再找事务前台里名单内的文件。"""

    def __init__(self) -> None:
        super().__init__(directory=FRONT_STATIC_DIR)
        # 管理后台的目录可以不存在（还没有自己的样式文件时），查找时按没有这个文件处理
        self.all_directories.insert(0, HUB_STATIC_DIR)
        self._front_root = FRONT_STATIC_DIR.resolve()

    def lookup_path(self, path: str) -> tuple[str, os.stat_result | None]:
        """按相对路径找文件；落在事务前台目录、又不在名单内的当作不存在。"""
        full_path, stat_result = super().lookup_path(path)
        if stat_result is None:
            return full_path, None
        is_front_file = Path(full_path).is_relative_to(self._front_root)
        if is_front_file and Path(path).as_posix() not in SHARED_STATIC_FILES:
            return "", None
        return full_path, stat_result


def list_page_url(request: Request, **changes: object) -> str:
    """分页链接：同 ``page_url``，但不带 ``notice``，翻页后不再重复显示上一次操作的提示。"""
    return page_url(request, notice=None, **changes)


def visible_nav(groups: Sequence[NavGroup], role: Role) -> list[NavGroup]:
    """该角色能看到的分组与入口；一个入口都没有的分组整个去掉。"""
    visible = []
    for group in groups:
        entries = tuple(entry for entry in group.entries if has_hub_permission(role, entry.permission))
        if entries:
            visible.append(NavGroup(group.title, entries))
    return visible


async def _pending_counts(request: Request, user: CurrentUser) -> dict[HubNavKey, NavCount]:
    """侧栏的待审核数。没有审批权限、还没过改口令或二步验证这一关的人不查；没有待审核时不显示数字。

    Raises:
        DAOError: 读库失败。
    """
    if not user.can(Permission.USER_APPROVE) or user.must_change_password or not user.is_totp_enabled:
        return {}
    async with get_context(request).session_factory() as session:
        pending = (await user_dao.count_by_status(session)).get(UserStatus.PENDING, 0)
    return {HubNavKey.ADMIN_USERS: NavCount(pending, "个待审核")} if pending else {}


def page_window(page: int, page_count: int) -> list[int | None]:
    """分页条要列出的页码：首页、末页、当前页与它的左右邻居；``None`` 表示中间省略了不止一页。"""
    near = range(page - PAGE_NEIGHBOURS, page + PAGE_NEIGHBOURS + 1)
    shown = sorted({1, page_count} | {number for number in near if 1 <= number <= page_count})
    window: list[int | None] = []
    previous = 0
    for number in shown:
        skipped = number - previous - 1
        if skipped == 1:
            window.append(number - 1)
        elif skipped:
            window.append(None)
        window.append(number)
        previous = number
    return window


def label(value: str | None) -> str:
    """枚举值的中文文案；没有登记的原样返回，空值显示占位符。"""
    return LABELS.get(value, value) if value else EMPTY_DISPLAY


def badge_variant(value: str | None) -> str:
    """枚举值对应的徽章样式名。"""
    return BADGE_VARIANTS.get(value or "", DEFAULT_BADGE_VARIANT)


def build_templates(context: HubContext) -> Jinja2Templates:
    """创建模板引擎并注册过滤器。

    共用的 ``_macros.html`` 用到 ``label``、``moment``，``_icons.html`` 用到 ``badge_variant``：
    Jinja 编译模板时就要求过滤器存在，所以即使页面不显示这些内容也必须注册。
    """
    loader = ChoiceLoader(
        [FileSystemLoader(HUB_TEMPLATE_DIR), SharedTemplateLoader(FRONT_TEMPLATE_DIR, SHARED_TEMPLATES)]
    )
    templates = Jinja2Templates(env=Environment(loader=loader, autoescape=select_autoescape()))
    tz = context.settings.tz

    def display_time(millis: int | None) -> str:
        """完整本地时间，如 ``2026-12-18 14:00``；None 或时间异常显示占位符。"""
        return format_local(millis, tz, DATETIME_DISPLAY_FORMAT, EMPTY_DISPLAY)

    templates.env.globals["page_url"] = list_page_url
    templates.env.globals["page_window"] = page_window
    templates.env.globals["form_limits"] = ACCOUNT_FORM_LIMITS
    templates.env.filters["display_time"] = display_time
    templates.env.filters["moment"] = display_time
    templates.env.filters["label"] = label
    templates.env.filters["badge_variant"] = badge_variant
    return templates


async def render_page(
    request: Request, name: str, context: dict[str, Any] | None = None, status_code: int = 200
) -> HTMLResponse:
    """渲染页面，并注入外壳要用的变量。

    - ``current_user``：未登录为 None。
    - ``is_console``：用管理端外壳还是普通用户的外壳。
    - ``nav_groups``、``nav_counts``：侧栏的分组与数字，后者按 ``HubNavKey`` 取。
    - ``granted``：当前用户拥有的权限点的值，模板写 ``{% if 'node.view_all' in granted %}``。
    - ``site_title``：``<title>`` 的后缀。

    由 ``app.create_app`` 登记；路由里统一调用 ``note_cue.api.web_common.render_page``。

    Args:
        request: 当前请求。
        name: 模板名。
        context: 页面自己的模板变量；``nav`` 是当前页面的 ``HubNavKey``。
        status_code: HTTP 状态码。

    Raises:
        DAOError: 读取当前用户失败。
    """
    user = await current_user(request)
    is_console = user is not None and is_console_user(user)
    values: dict[str, Any] = {
        "current_user": user,
        "is_console": is_console,
        "granted": granted_permissions(user) if user is not None else frozenset(),
        "nav_groups": visible_nav(CONSOLE_NAV, user.role) if user is not None and is_console else [],
        "nav_counts": await _pending_counts(request, user) if user is not None else {},
        "site_title": CONSOLE_TITLE if is_console or user is None else PRODUCT_NAME,
    }
    values.update(context or {})
    return request.app.state.templates.TemplateResponse(request, name, values, status_code=status_code)
