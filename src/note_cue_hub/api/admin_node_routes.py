"""管理端：全部服务器（``/admin/nodes*``），只读骨架。

只显示登记时写入的字段与主人账号；运行状态、更新结果与吊销在第二段加。
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, Request
from fastapi.responses import HTMLResponse

from note_cue.api.security import CurrentUser, PermissionDeniedError
from note_cue.api.web_common import render_page
from note_cue.consts.auth_consts import ADMIN_PAGE_SIZE
from note_cue.consts.web_consts import MAX_PAGE_NUMBER
from note_cue.dao import user_dao
from note_cue.service.user_admin_service import AdminForbiddenError
from note_cue_hub.api.admin_user_routes import not_found_page
from note_cue_hub.api.deps import get_context
from note_cue_hub.api.hub_security import load_hub_actor, require_hub_permission
from note_cue_hub.consts.auth_consts import HubPermission
from note_cue_hub.consts.node_consts import NODE_PUBLIC_ID_LENGTH
from note_cue_hub.consts.web_consts import ADMIN_NODES_PATH, HubNavKey
from note_cue_hub.dao import node_dao

router = APIRouter()

NODE_NOT_FOUND_MESSAGE = "服务器不存在"

NodeViewer = Annotated[CurrentUser, Depends(require_hub_permission(HubPermission.NODE_VIEW_ALL))]


async def _recheck_viewer(request: Request, user: CurrentUser) -> None:
    """第二层权限校验：按库里现在的角色再判断一次。"""
    try:
        await load_hub_actor(get_context(request).session_factory, user.id, HubPermission.NODE_VIEW_ALL)
    except AdminForbiddenError as e:
        raise PermissionDeniedError(str(e)) from e


@router.get(ADMIN_NODES_PATH, response_class=HTMLResponse)
async def nodes_page(
    request: Request, user: NodeViewer, page: Annotated[int, Query(ge=1, le=MAX_PAGE_NUMBER)] = 1
) -> HTMLResponse:
    """全部用户的服务器，新建的在前。"""
    await _recheck_viewer(request, user)
    async with get_context(request).session_factory() as session:
        listing = await node_dao.list_page(session, page=page, size=ADMIN_PAGE_SIZE)
        owners = await user_dao.list_by_ids(session, {node.user_id for node in listing.rows})
    values = {
        "nav": HubNavKey.ADMIN_NODES.value,
        "listing": listing,
        "owner_names": {owner.id: owner.username for owner in owners},
    }
    return await render_page(request, "admin/nodes.html", values)


@router.get(ADMIN_NODES_PATH + "/{public_id}", response_class=HTMLResponse)
async def node_detail_page(
    request: Request, user: NodeViewer, public_id: Annotated[str, Path(max_length=NODE_PUBLIC_ID_LENGTH)]
) -> HTMLResponse:
    """一台服务器的登记信息与主人；查不到返回 404。"""
    await _recheck_viewer(request, user)
    async with get_context(request).session_factory() as session:
        node = await node_dao.get_by_public_id(session, public_id)
        owner = await user_dao.get_user(session, node.user_id) if node is not None else None
    if node is None or owner is None:
        return await not_found_page(request, NODE_NOT_FOUND_MESSAGE)
    values = {"nav": HubNavKey.ADMIN_NODES.value, "node": node, "owner": owner}
    return await render_page(request, "admin/node_detail.html", values)
