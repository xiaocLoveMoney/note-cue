"""Web 层公共件：HTTP 状态码、CSRF 表单字段、重定向、页面渲染入口、分页链接与输入框长度，事务前台与管理后台共用。"""

from collections.abc import Awaitable, Callable
from typing import Annotated, Any
from urllib.parse import urlencode

from fastapi import Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from note_cue.consts.auth_consts import (
    MAX_ADMIN_SEARCH_LENGTH,
    MAX_EMAIL_LENGTH,
    MAX_IDENTIFIER_LENGTH,
    MAX_INVITE_NOTE_LENGTH,
    MAX_NICKNAME_LENGTH,
    MAX_PASSWORD_LENGTH,
    MAX_TOTP_CODE_LENGTH,
    MAX_USERNAME_LENGTH,
)
from note_cue.consts.web_consts import (
    CSRF_FORM_FIELD,
    INVITE_FRAGMENT_KEY,
    MAX_CSRF_FIELD_LENGTH,
    REGISTER_PATH,
)

HTTP_NO_CONTENT = 204
HTTP_SEE_OTHER = 303
HTTP_BAD_REQUEST = 400
HTTP_UNAUTHORIZED = 401
HTTP_FORBIDDEN = 403
HTTP_NOT_FOUND = 404
HTTP_METHOD_NOT_ALLOWED = 405
HTTP_CONFLICT = 409
HTTP_UNPROCESSABLE_ENTITY = 422
HTTP_TOO_MANY_REQUESTS = 429
HTTP_INTERNAL_SERVER_ERROR = 500
CsrfField = Annotated[str, Form(alias=CSRF_FORM_FIELD, max_length=MAX_CSRF_FIELD_LENGTH)]
ReauthPasswordField = Annotated[str, Form(alias="current_password", max_length=MAX_PASSWORD_LENGTH)]
"""敏感动作的二次验证：操作者的当前口令。"""
TotpField = Annotated[str, Form(max_length=MAX_TOTP_CODE_LENGTH)]
"""敏感动作的二次验证：验证码或恢复码；没开二步验证时为空串。"""

PAGE_NOT_FOUND_MESSAGE = "页面不存在"
"""网址不存在，或不告诉对方存在时的说明；两种情况必须是同一句。"""

ACCOUNT_FORM_LIMITS: dict[str, int] = {
    "password": MAX_PASSWORD_LENGTH,
    "identifier": MAX_IDENTIFIER_LENGTH,
    "username": MAX_USERNAME_LENGTH,
    "email": MAX_EMAIL_LENGTH,
    "nickname": MAX_NICKNAME_LENGTH,
    "totp_code": MAX_TOTP_CODE_LENGTH,
    "invite_note": MAX_INVITE_NOTE_LENGTH,
    "admin_search": MAX_ADMIN_SEARCH_LENGTH,
}
"""账号与用户管理页面输入框的 ``maxlength``，与服务端校验用同一组常量（模板全局变量 ``form_limits``）。"""

PageRenderer = Callable[[Request, str, dict[str, Any] | None, int], Awaitable[HTMLResponse]]
"""应用自己的页面渲染函数：参数依次为请求、模板名、模板变量、状态码。由 ``configure_web_app`` 登记。"""


async def render_page(
    request: Request, name: str, context: dict[str, Any] | None = None, status_code: int = 200
) -> HTMLResponse:
    """渲染页面：交给当前应用登记的渲染函数，由它注入外壳要用的变量。

    Args:
        request: 当前请求。
        name: 模板名。
        context: 页面自己的模板变量。
        status_code: HTTP 状态码。

    Raises:
        DAOError: 渲染函数读库失败。
    """
    return await request.app.state.page_renderer(request, name, context, status_code)


def redirect(url: str) -> RedirectResponse:
    """303 重定向到站内地址。``url`` 必须是代码里写定的相对路径，不能来自用户输入。"""
    return RedirectResponse(url, status_code=HTTP_SEE_OTHER)


def invite_register_link(public_base_url: str, code: str) -> str:
    """带邀请码的注册链接，打开后注册页的脚本会把邀请码填好。

    邀请码放在片段（``#``）里：浏览器不把片段发给服务器，明文不会进访问日志，也不会出现在 Referer 里。

    Args:
        public_base_url: 站点对外地址，末尾不带 ``/``；没配时传空串，得到相对地址。
        code: 邀请码明文。
    """
    return f"{public_base_url}{REGISTER_PATH}#{urlencode({INVITE_FRAGMENT_KEY: code})}"


def page_url(request: Request, **changes: object) -> str:
    """当前页面的地址，替换或去掉部分查询参数（值为 None 表示去掉）。

    只拼当前路径与查询串，结果一定是站内相对地址；参数值经过 URL 编码。
    """
    params = dict(request.query_params)
    for key, value in changes.items():
        if value is None:
            params.pop(key, None)
        else:
            params[key] = str(value)
    query = urlencode(params)
    return f"{request.url.path}?{query}" if query else request.url.path
