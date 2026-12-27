"""管理端：全部服务器（``/admin/nodes*``）：筛选与排序、登记信息、最近一次上报的状态，以及吊销。"""

from enum import StrEnum
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Path, Query, Request
from fastapi.responses import HTMLResponse, Response

from note_cue.api.security import CurrentUser, PermissionDeniedError, verify_csrf
from note_cue.api.web_common import CsrfField, ReauthPasswordField, TotpField, redirect, render_page
from note_cue.clock import now_millis
from note_cue.consts.auth_consts import ADMIN_PAGE_SIZE, MAX_ADMIN_SEARCH_LENGTH
from note_cue.consts.web_consts import MAX_PAGE_NUMBER
from note_cue.dao import user_dao
from note_cue.service.user_admin_service import AdminForbiddenError
from note_cue_hub.api.admin_reauth import ActionResult, run_sensitive_action
from note_cue_hub.api.deps import get_context
from note_cue_hub.api.hub_security import load_hub_actor, require_hub_permission
from note_cue_hub.api.pages import NODE_NOT_FOUND_MESSAGE, not_found_page
from note_cue_hub.consts.auth_consts import HubPermission
from note_cue_hub.consts.node_consts import (
    MAX_VERSION_OPTIONS,
    NODE_PUBLIC_ID_LENGTH,
    NODE_STALE_MINUTES,
    NodeStatus,
    UpdatePolicy,
)
from note_cue_hub.consts.release_consts import RELEASE_VERSION_LENGTH
from note_cue_hub.consts.web_consts import ADMIN_NODES_PATH, HubNavKey
from note_cue_hub.dao import node_dao
from note_cue_hub.dao.node_dao import NodeQuery, NodeSort
from note_cue_hub.service.node_state import node_status
from note_cue_release.patterns import VERSION_REGEX

router = APIRouter()

NodeViewer = Annotated[CurrentUser, Depends(require_hub_permission(HubPermission.NODE_VIEW_ALL))]
NodeRevoker = Annotated[CurrentUser, Depends(require_hub_permission(HubPermission.NODE_REVOKE))]
EmptyFilter = Literal[""]
"""筛选表单里「全部」选项提交的空值；其余取值必须是枚举值，否则 422。"""
VersionFilter = Annotated[str, Query(max_length=RELEASE_VERSION_LENGTH, pattern=f"^({VERSION_REGEX})?$")]
SearchText = Annotated[str, Query(max_length=MAX_ADMIN_SEARCH_LENGTH, pattern=r"^[^\x00]*$")]
"""不收空字符：PostgreSQL 存不了它，拿去比较会报错。"""
STATUS_VIEWS = (
    NodeStatus.HEALTHY,
    NodeStatus.UNHEALTHY,
    NodeStatus.STALE,
    NodeStatus.NOT_READY,
    NodeStatus.REVOKED,
)
"""状态视图的先后顺序。"""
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


async def _recheck_viewer(request: Request, user: CurrentUser) -> None:
    """第二层权限校验：按库里现在的角色再判断一次。"""
    try:
        await load_hub_actor(get_context(request).session_factory, user.id, HubPermission.NODE_VIEW_ALL)
    except AdminForbiddenError as e:
        raise PermissionDeniedError(str(e)) from e


@router.get(ADMIN_NODES_PATH, response_class=HTMLResponse)
async def nodes_page(
    request: Request,
    user: NodeViewer,
    status: Annotated[NodeStatus | EmptyFilter, Query()] = "",
    version: VersionFilter = "",
    policy: Annotated[UpdatePolicy | EmptyFilter, Query()] = "",
    q: SearchText = "",
    sort: Annotated[NodeSort, Query()] = NodeSort.CREATED_DESC,
    page: Annotated[int, Query(ge=1, le=MAX_PAGE_NUMBER)] = 1,
) -> HTMLResponse:
    """全部用户的服务器：按状态、版本、更新方式筛选，按服务器名字或主人搜索；默认新建的在前。"""
    await _recheck_viewer(request, user)
    keyword = q.strip()
    query = NodeQuery(
        page=page,
        size=ADMIN_PAGE_SIZE,
        status=NodeStatus(status) if status else None,
        version=version,
        policy=UpdatePolicy(policy) if policy else None,
        keyword=keyword,
        sort=sort,
    )
    now = now_millis()
    async with get_context(request).session_factory() as session:
        listing = await node_dao.list_page(session, query, now)
        status_counts = await node_dao.count_by_status(session, now)
        versions = await node_dao.list_versions(session, MAX_VERSION_OPTIONS)
        owners = await user_dao.list_by_ids(session, {node.user_id for node in listing.rows})
    if version and version not in versions:
        # 链接里的版本已经没有服务器在用：照样列出来，下拉显示的才是正在用的条件
        versions.append(version)
    values = {
        "nav": HubNavKey.ADMIN_NODES.value,
        "listing": listing,
        "owner_names": {owner.id: owner.username for owner in owners},
        "statuses": {node.id: node_status(node, now) for node in listing.rows},
        "status_views": [(view.value, status_counts[view]) for view in STATUS_VIEWS],
        "total_count": sum(status_counts.values()),
        "versions": versions,
        "policies": [item.value for item in UpdatePolicy],
        "filter_status": status,
        "filter_version": version,
        "filter_policy": policy,
        "keyword": keyword,
        "sort": sort.value,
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
        "status": node_status(node, now_millis()),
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
