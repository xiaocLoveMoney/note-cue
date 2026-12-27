"""管理端：审计日志（``/admin/audit``），只读。"""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse

from note_cue.api.security import CurrentUser, require_permission
from note_cue.api.web_common import render_page
from note_cue.consts.auth_consts import ADMIN_PAGE_SIZE, MAX_USERNAME_LENGTH, AuditAction, Permission
from note_cue.consts.web_consts import MAX_PAGE_NUMBER
from note_cue.dao.audit_dao import AuditQuery
from note_cue.service.user_admin_service import AdminPage
from note_cue_hub.api.deps import get_context
from note_cue_hub.consts.auth_consts import HubAuditAction
from note_cue_hub.consts.web_consts import ADMIN_AUDIT_PATH, HubNavKey

router = APIRouter()

FILTER_ACTIONS = (
    AuditAction.LOGIN_SUCCESS,
    AuditAction.LOGIN_FAILURE,
    AuditAction.LOGIN_TOTP_FAILURE,
    AuditAction.LOGOUT,
    AuditAction.REGISTER,
    AuditAction.EMAIL_VERIFY,
    AuditAction.PASSWORD_CHANGE,
    AuditAction.PASSWORD_RESET_REQUEST,
    AuditAction.PASSWORD_RESET,
    AuditAction.TOTP_ENABLE,
    AuditAction.TOTP_DISABLE,
    AuditAction.ACCOUNT_EXPORT,
    AuditAction.ACCOUNT_DELETE,
    AuditAction.USER_APPROVE,
    AuditAction.USER_REJECT,
    AuditAction.USER_DISABLE,
    AuditAction.USER_ENABLE,
    AuditAction.USER_RESET_LINK,
    AuditAction.USER_FORCE_LOGOUT,
    AuditAction.USER_ROLE_CHANGE,
    AuditAction.USER_DELETE,
    AuditAction.OWNER_TRANSFER,
    AuditAction.INVITE_CREATE,
    AuditAction.INVITE_REVOKE,
    AuditAction.SYSTEM_SETTINGS_UPDATE,
    *HubAuditAction,
)
"""可以筛选的动作：管理后台会写的那些，文案在 ``admin/_admin.html``。``AuditAction`` 里其余的只有事务前台才有。"""
ACTIONS_BY_VALUE = {action.value: action for action in FILTER_ACTIONS}
FilterAction = Literal[FILTER_ACTIONS]
"""名单外的取值返回 422。"""

AuditUser = Annotated[CurrentUser, Depends(require_permission(Permission.AUDIT_VIEW))]


@router.get(ADMIN_AUDIT_PATH, response_class=HTMLResponse)
async def audit_page(
    request: Request,
    user: AuditUser,
    action: Annotated[FilterAction | Literal[""], Query()] = "",
    actor: Annotated[str, Query(max_length=MAX_USERNAME_LENGTH)] = "",
    target: Annotated[str, Query(max_length=MAX_USERNAME_LENGTH)] = "",
    page: Annotated[int, Query(ge=1, le=MAX_PAGE_NUMBER)] = 1,
) -> HTMLResponse:
    """审计日志：按动作、操作者、目标用户名筛选，新的在前。"""
    query = AuditQuery(
        action=ACTIONS_BY_VALUE[action] if action else None,
        actor_name=actor.strip(),
        target_name=target.strip(),
        page=page,
        page_size=ADMIN_PAGE_SIZE,
    )
    logs, total = await get_context(request).user_admin.list_audit_page(user, query)
    values = {
        "nav": HubNavKey.ADMIN_AUDIT.value,
        "listing": AdminPage(logs, total, page, ADMIN_PAGE_SIZE),
        "actions": FILTER_ACTIONS,
        "filter_action": action,
        "filter_actor": query.actor_name,
        "filter_target": query.target_name,
    }
    return await render_page(request, "admin/audit.html", values)
