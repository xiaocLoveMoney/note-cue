"""Web 层公共件：页面渲染（带当前用户、公告、导航计数与外观偏好）、重定向、表单字段类型、HTTP 状态码。"""

from typing import Annotated, Any

from fastapi import Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from note_cue.api.deps import get_context
from note_cue.api.security import current_user
from note_cue.consts.web_consts import (
    CSRF_FORM_FIELD,
    MAX_CSRF_FIELD_LENGTH,
    RETURN_PATHS,
    RETURN_QUERY_KEYS,
    ReturnTo,
)
from note_cue.service.dashboard_service import BoardSnapshot
from note_cue.service.user_settings_service import UiPreferences

HTTP_SEE_OTHER = 303
HTTP_BAD_REQUEST = 400
HTTP_UNAUTHORIZED = 401
HTTP_FORBIDDEN = 403
HTTP_NOT_FOUND = 404
HTTP_CONFLICT = 409
HTTP_UNPROCESSABLE_ENTITY = 422
HTTP_TOO_MANY_REQUESTS = 429
MAX_ITEM_ID = 2**31 - 1
CsrfField = Annotated[str, Form(alias=CSRF_FORM_FIELD, max_length=MAX_CSRF_FIELD_LENGTH)]


def return_query(request: Request, return_to: str) -> dict[str, str]:
    """反馈表单要带回列表页的查询参数：只在当前页面就是 ``return_to`` 指向的列表页时，取白名单内的那几个。

    这里只是把当前地址里的值原样放进隐藏字段，提交时服务端还会逐个校验再拼接。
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
) -> HTMLResponse:
    """渲染页面，并注入外壳要用的变量。

    每个页面都有：``current_user``（未登录为 None）、``announcements``（生效中的公告；只给已登录用户，未登录的
    登录、注册、找回口令等页面为空列表，公告可能含站内信息）、``onebot_connected``
    （第一期只对初始 owner 为真）、``return_query``。已登录时另有外观偏好 ``ui`` 与导航计数 ``nav_counts``。

    Args:
        name: 模板名。
        context: 页面自己的模板变量。
        status_code: HTTP 状态码。
        ui: 调用方已经读过的外观偏好，传入可省一次查询。
        snapshot: 调用方已经载入的看板快照，导航计数直接取它的，省掉计数查询。

    Raises:
        DAOError: 读取当前用户、公告、外观偏好或导航计数失败。
    """
    app_context = get_context(request)
    user = await current_user(request)
    values: dict[str, Any] = {
        "current_user": user,
        "announcements": await app_context.announcements.list_active() if user is not None else [],
        "onebot_connected": user is not None and user.id == app_context.operator_id and app_context.sync.is_connected,
        "return_query": lambda return_to: return_query(request, return_to),
    }
    if user is not None:
        values["ui"] = ui or await app_context.user_settings.get_ui_preferences(user.id)
        # 有快照时直接用它带的计数；没有时只跑几条 COUNT，不为侧栏两个数字载入事务列表
        values["nav_counts"] = snapshot.nav_counts() if snapshot else await app_context.dashboard.nav_counts(user.id)
    values.update(context or {})
    return request.app.state.templates.TemplateResponse(request, name, values, status_code=status_code)


def redirect(url: str) -> RedirectResponse:
    """303 重定向到站内地址。``url`` 必须是代码里写定的相对路径，不能来自用户输入。"""
    return RedirectResponse(url, status_code=HTTP_SEE_OTHER)
