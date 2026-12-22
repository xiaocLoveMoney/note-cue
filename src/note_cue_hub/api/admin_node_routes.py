"""管理端：全部服务器（``/admin/nodes*``）：登记信息、最近一次上报的状态，以及吊销。"""

from enum import StrEnum
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, Request
from fastapi.responses import HTMLResponse, Response

from note_cue.api.security import CurrentUser, PermissionDeniedError, verify_csrf
from note_cue.api.web_common import CsrfField, redirect, render_page
from note_cue.clock import now_millis
from note_cue.consts.auth_consts import ADMIN_PAGE_SIZE
from note_cue.consts.time_consts import MILLIS_PER_MINUTE
from note_cue.consts.web_consts import MAX_PAGE_NUMBER
from note_cue.dao import user_dao
from note_cue.service.user_admin_service import AdminForbiddenError
from note_cue_hub.api.admin_reauth import ActionResult, ReauthPasswordField, TotpField, run_sensitive_action
from note_cue_hub.api.admin_user_routes import not_found_page
from note_cue_hub.api.deps import get_context
from note_cue_hub.api.hub_security import load_hub_actor, require_hub_permission
from note_cue_hub.consts.auth_consts import HubPermission
from note_cue_hub.consts.node_consts import NODE_PUBLIC_ID_LENGTH, NODE_STALE_MINUTES
from note_cue_hub.consts.web_consts import ADMIN_NODES_PATH, HubNavKey
from note_cue_hub.dao import node_dao

router = APIRouter()

NODE_NOT_FOUND_MESSAGE = "服务器不存在"

NodeViewer = Annotated[CurrentUser, Depends(require_hub_permission(HubPermission.NODE_VIEW_ALL))]
NodeRevoker = Annotated[CurrentUser, Depends(require_hub_permission(HubPermission.NODE_REVOKE))]
PublicId = Annotated[str, Path(max_length=NODE_PUBLIC_ID_LENGTH)]


class NodeNotice(StrEnum):
    """服务器操作后的提示（经查询参数传递，取值走白名单）。"""

    REVOKED = "node_revoked"
    STATE_CONFLICT = "node_conflict"
    REAUTH_FAILED = "reauth_failed"
    REAUTH_LOCKED = "reauth_locked"


FAILURE_NOTICES = {
    ActionResult.STATE_CONFLICT: NodeNotice.STATE_CONFLICT,
    ActionResult.REAUTH_FAILED: NodeNotice.REAUTH_FAILED,
    ActionResult.REAUTH_LOCKED: NodeNotice.REAUTH_LOCKED,
}


def _stale_before() -> int:
    """最后一次上报早于这个时间，就算很久没有消息。"""
    return now_millis() - NODE_STALE_MINUTES * MILLIS_PER_MINUTE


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
        "stale_before": _stale_before(),
    }
    return await render_page(request, "admin/nodes.html", values)


@router.get(ADMIN_NODES_PATH + "/{public_id}", response_class=HTMLResponse)
async def node_detail_page(
    request: Request, user: NodeViewer, public_id: PublicId, notice: Annotated[NodeNotice | None, Query()] = None
) -> HTMLResponse:
    """一台服务器的登记信息、最近一次上报的状态与主人；查不到返回 404。"""
    await _recheck_viewer(request, user)
    async with get_context(request).session_factory() as session:
        node = await node_dao.get_by_public_id(session, public_id)
        owner = await user_dao.get_user(session, node.user_id) if node is not None else None
    if node is None or owner is None:
        return await not_found_page(request, NODE_NOT_FOUND_MESSAGE)
    values = {
        "nav": HubNavKey.ADMIN_NODES.value,
        "node": node,
        "owner": owner,
        "stale_before": _stale_before(),
        "stale_minutes": NODE_STALE_MINUTES,
        "can_revoke": await get_context(request).node_admin.can_revoke(user, owner),
        "notice": notice,
    }
    return await render_page(request, "admin/node_detail.html", values)


@router.post(ADMIN_NODES_PATH + "/{public_id}/revoke")
async def revoke_node(
    request: Request,
    user: NodeRevoker,
    public_id: PublicId,
    csrf: CsrfField,
    reauth_code: ReauthPasswordField = "",
    totp_code: TotpField = "",
) -> Response:
    """吊销一台服务器的登记（二次验证）；对别人的服务器要求等级严格高于主人。"""
    verify_csrf(request, csrf)
    service = get_context(request).node_admin
    result = await run_sensitive_action(
        request, user, reauth_code, totp_code, lambda reauth: service.revoke(user, public_id, reauth, request)
    )
    if result == ActionResult.NOT_FOUND:
        return await not_found_page(request, NODE_NOT_FOUND_MESSAGE)
    notice = FAILURE_NOTICES.get(result, NodeNotice.REVOKED)
    # 走到这里说明库里有这个标识，它只含十六进制字符，可以直接拼进地址
    return redirect(f"{ADMIN_NODES_PATH}/{public_id}?notice={notice.value}")
