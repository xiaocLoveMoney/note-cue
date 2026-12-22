"""管理后台各路由共用的页面：查不到时的 404，以及相应的说明。"""

from fastapi import Request
from fastapi.responses import HTMLResponse

from note_cue.api.web_common import HTTP_NOT_FOUND, render_page

NODE_NOT_FOUND_MESSAGE = "服务器不存在"
"""用户端与管理端的服务器页面共用；别人的与不存在的也用同一句。"""


async def not_found_page(request: Request, message: str) -> HTMLResponse:
    """404 友好错误页。

    Args:
        request: 当前请求。
        message: 显示给用户的说明，由代码写定。

    Raises:
        DAOError: 读取当前用户失败。
    """
    return await render_page(request, "error.html", {"message": message}, HTTP_NOT_FOUND)
