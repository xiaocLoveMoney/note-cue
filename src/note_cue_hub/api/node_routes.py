"""用户自己的服务器：首页与列表。"""

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from note_cue.api.security import CurrentUserDep
from note_cue.api.web_common import redirect, render_page
from note_cue_hub.api.deps import get_context
from note_cue_hub.consts.web_consts import NODES_PATH, HubNavKey
from note_cue_hub.dao import node_dao

router = APIRouter()


@router.get("/")
async def home(_user: CurrentUserDep) -> RedirectResponse:
    """首页就是「我的服务器」。"""
    return redirect(NODES_PATH)


@router.get(NODES_PATH, response_class=HTMLResponse)
async def nodes_page(request: Request, user: CurrentUserDep) -> HTMLResponse:
    """自己的服务器列表；只查当前用户名下的。"""
    async with get_context(request).session_factory() as session:
        nodes = await node_dao.list_for_user(session, user.id)
    return await render_page(request, "nodes/index.html", {"nav": HubNavKey.NODES.value, "nodes": nodes})
