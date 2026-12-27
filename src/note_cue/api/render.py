"""事务前台的页面渲染（带当前用户、公告、导航计数与外观偏好）。

``render_page`` 同时由 ``app.create_app`` 登记为应用的渲染函数，共用的账号页面经 ``web_common.render_page`` 走到这里。
状态码、``CsrfField``、``redirect`` 在 ``web_common``，这里转出，原有的导入路径不变。
"""

from typing import Any

from fastapi import Request
from fastapi.responses import HTMLResponse

from note_cue.api.deps import get_context
from note_cue.api.qq_board import BOARD_PATHS, board_page_url, current_selection, load_qq_board
from note_cue.api.security import current_user
from note_cue.api.web_common import HTTP_BAD_REQUEST as HTTP_BAD_REQUEST
from note_cue.api.web_common import HTTP_CONFLICT as HTTP_CONFLICT
from note_cue.api.web_common import HTTP_FORBIDDEN as HTTP_FORBIDDEN
from note_cue.api.web_common import HTTP_NO_CONTENT as HTTP_NO_CONTENT
from note_cue.api.web_common import HTTP_NOT_FOUND as HTTP_NOT_FOUND
from note_cue.api.web_common import HTTP_SEE_OTHER as HTTP_SEE_OTHER
from note_cue.api.web_common import HTTP_TOO_MANY_REQUESTS as HTTP_TOO_MANY_REQUESTS
from note_cue.api.web_common import HTTP_UNAUTHORIZED as HTTP_UNAUTHORIZED
from note_cue.api.web_common import HTTP_UNPROCESSABLE_ENTITY as HTTP_UNPROCESSABLE_ENTITY
from note_cue.api.web_common import CsrfField as CsrfField
from note_cue.api.web_common import redirect as redirect
from note_cue.clock import now_millis
from note_cue.consts.snooze_consts import MAX_SNOOZE_DAYS
from note_cue.consts.web_consts import (
    RETURN_PATHS,
    RETURN_QUERY_KEYS,
    ReturnTo,
)
from note_cue.service.dashboard_service import BoardSnapshot
from note_cue.service.item_state_service import snooze_options
from note_cue.service.user_settings_service import UiPreferences

MAX_ITEM_ID = 2**31 - 1


def return_query(request: Request, return_to: str) -> dict[str, str]:
    """表单要带回去的查询参数：只在当前页面就是 ``return_to`` 指向的列表页时，取白名单内的那几个。

    列表页的参数不合法时页面本身就打不开，所以把当前地址里的值原样放进隐藏字段；提交时服务端还会逐个校验再拼接。
    详情页宽松解析自己的参数，隐藏字段由它另外给出（见 ``item_routes.item_detail``）。
    """
    if return_to not in ReturnTo:
        return {}
    target = ReturnTo(return_to)
    keys = RETURN_QUERY_KEYS.get(target, ())
    if not keys or request.url.path != RETURN_PATHS[target]:
        return {}
    params = request.query_params
    return {key: params[key] for key in keys if params.get(key)}


async def render_page(
    request: Request,
    name: str,
    context: dict[str, Any] | None = None,
    status_code: int = 200,
    *,
    ui: UiPreferences | None = None,
    snapshot: BoardSnapshot | None = None,
    qq_switch_path: str | None = None,
) -> HTMLResponse:
    """渲染页面，并注入外壳要用的变量。

    每个页面都有：``current_user``（未登录为 None）、``announcements``（生效中的公告；只给已登录用户，未登录的
    登录、注册、找回口令等页面为空列表，公告可能含站内信息）、``onebot_connected``
    （当前用户自己的 QQ 运行时是否在线）、``return_query``。已登录时另有外观偏好 ``ui``、导航计数 ``nav_counts``、
    延后菜单的预设 ``snooze_options``、自选时间最多多少天之后 ``max_snooze_days`` 与解释它的时区 ``server_timezone``、
    QQ 切换和来源标注用的 ``qq_board``、内容上方是否有 QQ 标签 ``has_qq_tabs``，
    并把 ``page_url`` 换成认得多个 ``qq`` 值的版本。

    Args:
        name: 模板名。
        context: 页面自己的模板变量。
        status_code: HTTP 状态码。
        ui: 调用方已经读过的外观偏好，传入可省一次查询。
        snapshot: 调用方已经载入的看板快照，导航计数直接取它的，省掉计数查询。
            必须按本次请求的 QQ 筛选载入。
        qq_switch_path: 切换 QQ 后去的列表页；缺省留在当前页（见 ``qq_board.load_qq_board``）。

    Raises:
        DAOError: 读取当前用户、公告、外观偏好、导航计数或 QQ 列表失败。
    """
    app_context = get_context(request)
    user = await current_user(request)
    values: dict[str, Any] = {
        "current_user": user,
        "announcements": await app_context.announcements.list_active() if user is not None else [],
        "onebot_connected": user is not None and app_context.tenants.is_online(user.id),
        "return_query": lambda return_to: return_query(request, return_to),
    }
    if user is not None:
        values["ui"] = ui or await app_context.user_settings.get_ui_preferences(user.id)
        # 有快照时直接用它带的计数；没有时只跑几条 COUNT，不为侧栏两个数字载入事务列表
        selection = current_selection(request)
        values["nav_counts"] = (
            snapshot.counts if snapshot else await app_context.dashboard.nav_counts(user.id, selection.filter)
        )
        values["snooze_options"] = snooze_options(now_millis(), app_context.settings.tz)
        values["max_snooze_days"] = MAX_SNOOZE_DAYS
        values["server_timezone"] = app_context.settings.timezone
        values["qq_board"] = await load_qq_board(request, user.id, qq_switch_path)
        # 列表类页面的内容上方有一排 QQ 标签，侧栏就不再放切换器
        values["has_qq_tabs"] = qq_switch_path is None and request.url.path in BOARD_PATHS
        values["page_url"] = board_page_url(request, selection)
    values.update(context or {})
    return request.app.state.templates.TemplateResponse(request, name, values, status_code=status_code)
