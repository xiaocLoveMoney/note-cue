"""节点页面（``/setup`` 与 ``/admin/update``）共用：不可用时统一 404。"""

from fastapi import Request
from fastapi.responses import HTMLResponse

from note_cue.api.render import HTTP_NOT_FOUND, render_page
from note_cue.api.web_common import PAGE_NOT_FOUND_MESSAGE


class NodePageNotFoundError(Exception):
    """页面现在不可用，或当前用户无权使用：两者不区分 → 404。"""


async def on_node_page_not_found(request: Request, _exc: Exception) -> HTMLResponse:
    """``NodePageNotFoundError`` 的处理器，由 ``app.create_app`` 登记。"""
    return await render_page(request, "error.html", {"message": PAGE_NOT_FOUND_MESSAGE}, HTTP_NOT_FOUND)
