"""管理端：用户管理（``/admin/users*``）与转让所有者（``/admin/owner/transfer``）。

业务规则全部在共享的 ``UserAdminService``：它重新读操作者的角色，做等级判断、二次验证并写审计。
这里只做 Web 层的权限依赖、参数校验，以及把业务异常翻译成页面。
重置链接的明文只在生成它的那次响应里显示，不放进重定向地址。
"""

from collections.abc import Awaitable, Callable
from enum import StrEnum
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Form, Path, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from note_cue.api.security import (
    CurrentUser,
    PermissionDeniedError,
    ReauthLockedError,
    require_permission,
    run_with_reauth,
    start_session,
    verify_csrf,
)
from note_cue.api.web_common import CsrfField, ReauthPasswordField, TotpField, redirect, render_page
from note_cue.consts.auth_consts import (
    ADMIN_PAGE_SIZE,
    ADMIN_RESET_TOKEN_HOURS,
    MAX_ADMIN_SEARCH_LENGTH,
    Permission,
    Role,
    UserStatus,
)
from note_cue.consts.web_consts import MAX_PAGE_NUMBER
from note_cue.dao.user_dao import UserQuery, UserSort
from note_cue.service.user_admin_service import (
    AdminForbiddenError,
    AdminStateConflictError,
    AdminTargetNotFoundError,
    Reauth,
    ReauthFailedError,
    ResetLinkDelivery,
    ResetMailUnavailableError,
)
from note_cue_hub.api import admin_reauth
from note_cue_hub.api.deps import get_context
from note_cue_hub.api.pages import not_found_page
from note_cue_hub.consts.web_consts import ADMIN_INVITES_PATH, ADMIN_USERS_PATH, HubNavKey
from note_cue_hub.service.user_action_policy import build_user_action_view

router = APIRouter()

OWNER_TRANSFER_PATH = "/admin/owner/transfer"
RESET_PAGE_PATH = "/reset-password"
"""共享的重置页；管理员生成的链接指向它。"""
RESET_LINK_QUERY_KEY = "token"
DETAIL_AUDIT_LIMIT = 10
"""详情页显示的最近审计条数（需要 ``audit.view``）。"""
USER_NOT_FOUND_MESSAGE = "账号不存在"
MAX_RECORD_ID = 2**31 - 1
"""数据库 Integer 主键的上限；更大的值在 PostgreSQL 上会报错。"""


class UserNotice(StrEnum):
    """用户管理操作后的提示（经查询参数传递，取值走白名单）。"""

    APPROVED = "approved"
    APPROVED_MAIL_SKIPPED = "approved_mail_skipped"
    REJECTED = "rejected"
    REJECTED_MAIL_SKIPPED = "rejected_mail_skipped"
    DISABLED = "disabled"
    ENABLED = "enabled"
    LOGGED_OUT = "logged_out"
    ROLE_CHANGED = "role_changed"
    DELETED = "deleted"
    OWNER_TRANSFERRED = "owner_transferred"
    STATE_CONFLICT = "state_conflict"
    REAUTH_FAILED = "reauth_failed"
    REAUTH_LOCKED = "reauth_locked"
    RESET_LINK_MAILED = "reset_link_mailed"
    RESET_MAIL_FAILED = "reset_mail_failed"
    RESET_MAIL_UNAVAILABLE = "reset_mail_unavailable"


class ReviewReturn(StrEnum):
    """在列表里直接审批后回到哪个列表；详情页的表单不带它，留在详情页。"""

    PENDING = "pending"
    ALL = "all"


REVIEW_RETURN_QUERIES = {
    ReviewReturn.PENDING: f"?status={UserStatus.PENDING.value}&notice=",
    ReviewReturn.ALL: "?notice=",
}


class ResetMode(StrEnum):
    """详情页上「重置口令」按钮的形态。"""

    MAIL = "mail"
    """配了系统发信：链接只发到对方的注册邮箱。"""
    SHOW = "show"
    """没配系统发信，操作者可以亲眼看到链接（``user.reset_link_view``）。"""
    UNAVAILABLE = "unavailable"
    """没配系统发信，操作者也不能看链接。"""


REVIEW_NOTICES: dict[tuple[bool, bool], UserNotice] = {
    (True, True): UserNotice.APPROVED,
    (True, False): UserNotice.APPROVED_MAIL_SKIPPED,
    (False, True): UserNotice.REJECTED,
    (False, False): UserNotice.REJECTED_MAIL_SKIPPED,
}
"""(是否通过, 通知邮件是否发出) → 提示。"""
RESET_DELIVERY_NOTICES = {
    ResetLinkDelivery.MAILED: UserNotice.RESET_LINK_MAILED,
    ResetLinkDelivery.MAIL_FAILED: UserNotice.RESET_MAIL_FAILED,
}

EmptyFilter = Literal[""]
"""筛选表单里「全部」选项提交的空值；其余取值必须是枚举值，否则 422。"""
UserId = Annotated[int, Path(ge=1, le=MAX_RECORD_ID)]
PageParam = Annotated[int, Query(ge=1, le=MAX_PAGE_NUMBER)]
NoticeParam = Annotated[UserNotice | None, Query()]

ViewMetaUser = Annotated[CurrentUser, Depends(require_permission(Permission.USER_VIEW_META))]
ApproveUser = Annotated[CurrentUser, Depends(require_permission(Permission.USER_APPROVE))]
DisableUser = Annotated[CurrentUser, Depends(require_permission(Permission.USER_DISABLE))]
ResetLinkUser = Annotated[CurrentUser, Depends(require_permission(Permission.USER_RESET_PASSWORD_LINK))]
ForceLogoutUser = Annotated[CurrentUser, Depends(require_permission(Permission.USER_FORCE_LOGOUT))]
ChangeRoleUser = Annotated[CurrentUser, Depends(require_permission(Permission.USER_CHANGE_ROLE))]
DeleteUser = Annotated[CurrentUser, Depends(require_permission(Permission.USER_DELETE))]
TransferUser = Annotated[CurrentUser, Depends(require_permission(Permission.OWNER_TRANSFER))]

AdminAction = Callable[[], Awaitable[Any]]


def _user_redirect(user_id: int, notice: UserNotice) -> RedirectResponse:
    return redirect(f"{ADMIN_USERS_PATH}/{user_id}?notice={notice.value}")


@router.get(ADMIN_USERS_PATH, response_class=HTMLResponse)
async def users_page(
    request: Request,
    user: ViewMetaUser,
    status: Annotated[UserStatus | EmptyFilter, Query()] = "",
    role: Annotated[Role | EmptyFilter, Query()] = "",
    q: Annotated[str, Query(max_length=MAX_ADMIN_SEARCH_LENGTH)] = "",
    sort: Annotated[UserSort, Query()] = UserSort.CREATED_DESC,
    page: PageParam = 1,
    notice: NoticeParam = None,
) -> HTMLResponse:
    """用户列表：按状态、角色筛选，按用户名、昵称、邮箱搜索，按白名单里的字段排序；邮箱脱敏。"""
    keyword = q.strip()
    query = UserQuery(
        status=UserStatus(status) if status else None,
        role=Role(role) if role else None,
        keyword=keyword,
        page=page,
        page_size=ADMIN_PAGE_SIZE,
        sort=sort,
    )
    result = await get_context(request).user_admin.list_users(user, query)
    values = {
        "nav": HubNavKey.ADMIN_USERS.value,
        "listing": result.listing,
        "status_counts": result.status_counts,
        "statuses": list(UserStatus),
        "roles": list(Role),
        "filter_status": status,
        "filter_role": role,
        "keyword": keyword,
        "sort": sort.value,
        "default_sort": UserSort.CREATED_DESC.value,
        "invites_path": ADMIN_INVITES_PATH,
        "notice": notice,
    }
    return await render_page(request, "admin/users.html", values)


async def _reset_mode(request: Request, user: CurrentUser) -> ResetMode:
    if await get_context(request).auth.is_mail_available():
        return ResetMode.MAIL
    return ResetMode.SHOW if user.can(Permission.USER_RESET_LINK_VIEW) else ResetMode.UNAVAILABLE


async def _render_user_detail(
    request: Request, user: CurrentUser, user_id: int, *, notice: UserNotice | None = None, reset_link: str = ""
) -> HTMLResponse:
    context = get_context(request)
    try:
        detail = await context.user_admin.get_detail(user, user_id)
    except AdminTargetNotFoundError:
        return await not_found_page(request, USER_NOT_FOUND_MESSAGE)
    history = []
    if user.can(Permission.AUDIT_VIEW):
        history = await context.user_admin.list_audit_for_target(user, detail.id, DETAIL_AUDIT_LIMIT)
    values = {
        "nav": HubNavKey.ADMIN_USERS.value,
        "detail": detail,
        "actions": build_user_action_view(user, detail),
        "history": history,
        "notice": notice,
        "reset_link": reset_link,
        "is_reset_link_relative": bool(reset_link) and not context.settings.public_base_url,
        "reset_mode": await _reset_mode(request, user),
        "reset_valid_hours": ADMIN_RESET_TOKEN_HOURS,
    }
    return await render_page(request, "admin/user_detail.html", values)


@router.get(ADMIN_USERS_PATH + "/{user_id}", response_class=HTMLResponse)
async def user_detail_page(
    request: Request, user: ViewMetaUser, user_id: UserId, notice: NoticeParam = None
) -> HTMLResponse:
    """用户详情：账号元数据；有 ``audit.view`` 时附带针对这个账号的最近审计记录。"""
    return await _render_user_detail(request, user, user_id, notice=notice)


async def _run_user_action(request: Request, user_id: int, action: AdminAction) -> Response | None:
    """执行一个管理动作，把业务异常翻译成页面响应；成功返回 None，由调用方决定去向。"""
    try:
        await action()
    except AdminTargetNotFoundError:
        return await not_found_page(request, USER_NOT_FOUND_MESSAGE)
    except AdminForbiddenError as e:
        raise PermissionDeniedError(str(e)) from e
    except AdminStateConflictError:
        return _user_redirect(user_id, UserNotice.STATE_CONFLICT)
    return None


async def _simple_action(request: Request, user_id: int, action: AdminAction, success: UserNotice) -> Response:
    failure = await _run_user_action(request, user_id, action)
    return failure or _user_redirect(user_id, success)


async def _review(
    request: Request, user: CurrentUser, user_id: int, *, is_approved: bool, return_to: ReviewReturn | None = None
) -> Response:
    context = get_context(request)
    review = context.user_admin.approve if is_approved else context.user_admin.reject
    failure = await _run_user_action(request, user_id, lambda: review(user, user_id, request))
    if failure is not None:
        return failure
    # 审批已经提交；发信失败只影响提示，不回滚审批
    is_mailed = await context.auth.send_review_result_mail(user_id, is_approved=is_approved)
    notice = REVIEW_NOTICES[(is_approved, bool(is_mailed))]
    if return_to is not None:
        return redirect(f"{ADMIN_USERS_PATH}{REVIEW_RETURN_QUERIES[return_to]}{notice.value}")
    return _user_redirect(user_id, notice)


@router.post(ADMIN_USERS_PATH + "/{user_id}/approve")
async def approve_user(
    request: Request,
    user: ApproveUser,
    user_id: UserId,
    csrf: CsrfField,
    return_to: Annotated[ReviewReturn | None, Form()] = None,
) -> Response:
    """审批通过，并给对方发审批结果邮件。在列表里点的回到列表，可以接着处理下一个。"""
    verify_csrf(request, csrf)
    return await _review(request, user, user_id, is_approved=True, return_to=return_to)


@router.post(ADMIN_USERS_PATH + "/{user_id}/reject")
async def reject_user(request: Request, user: ApproveUser, user_id: UserId, csrf: CsrfField) -> Response:
    """拒绝注册（终态），并给对方发审批结果邮件。"""
    verify_csrf(request, csrf)
    return await _review(request, user, user_id, is_approved=False)


@router.post(ADMIN_USERS_PATH + "/{user_id}/disable")
async def disable_user(request: Request, user: DisableUser, user_id: UserId, csrf: CsrfField) -> Response:
    """禁用账号：对方立即下线，名下服务器的登记在同一事务里吊销。"""
    verify_csrf(request, csrf)
    service = get_context(request).user_admin
    return await _simple_action(request, user_id, lambda: service.disable(user, user_id, request), UserNotice.DISABLED)


@router.post(ADMIN_USERS_PATH + "/{user_id}/enable")
async def enable_user(request: Request, user: DisableUser, user_id: UserId, csrf: CsrfField) -> Response:
    """重新启用账号；禁用时吊销的服务器登记不会恢复。"""
    verify_csrf(request, csrf)
    service = get_context(request).user_admin
    return await _simple_action(request, user_id, lambda: service.enable(user, user_id, request), UserNotice.ENABLED)


@router.post(ADMIN_USERS_PATH + "/{user_id}/force-logout")
async def force_logout_user(request: Request, user: ForceLogoutUser, user_id: UserId, csrf: CsrfField) -> Response:
    """强制下线：对方所有设备上的登录立即失效。"""
    verify_csrf(request, csrf)
    service = get_context(request).user_admin
    return await _simple_action(
        request, user_id, lambda: service.force_logout(user, user_id, request), UserNotice.LOGGED_OUT
    )


@router.post(ADMIN_USERS_PATH + "/{user_id}/reset-link", response_class=HTMLResponse)
async def reset_link_user(request: Request, user: ResetLinkUser, user_id: UserId, csrf: CsrfField) -> Response:
    """发起口令重置。配了系统发信时链接只发到对方的注册邮箱；没配时只有能看链接的角色拿到它，
    且只在这次响应里显示一次，不进地址栏、日志与审计。"""
    verify_csrf(request, csrf)
    service = get_context(request).user_admin
    try:
        result = await service.create_reset_link(user, user_id, request)
    except ResetMailUnavailableError:
        return _user_redirect(user_id, UserNotice.RESET_MAIL_UNAVAILABLE)
    except AdminTargetNotFoundError:
        return await not_found_page(request, USER_NOT_FOUND_MESSAGE)
    except AdminForbiddenError as e:
        raise PermissionDeniedError(str(e)) from e
    except AdminStateConflictError:
        return _user_redirect(user_id, UserNotice.STATE_CONFLICT)
    if result.delivery != ResetLinkDelivery.SHOWN:
        return _user_redirect(user_id, RESET_DELIVERY_NOTICES[result.delivery])
    # 站点地址只取配置，不用请求的 Host 头：伪造 Host 可以把令牌引到别的域名
    base_url = get_context(request).settings.public_base_url
    link = f"{base_url}{RESET_PAGE_PATH}?{RESET_LINK_QUERY_KEY}={result.plain}"
    return await _render_user_detail(request, user, user_id, reset_link=link)


async def _run_sensitive(request: Request, user: CurrentUser, user_id: int, action: AdminAction) -> Response | None:
    """执行要求二次验证的动作；连续验证失败时按操作者锁定一段时间。成功返回 None。"""
    try:
        return await run_with_reauth(
            admin_reauth.reauth_limiter,
            request,
            user,
            lambda: _run_user_action(request, user_id, action),
            is_success=lambda failure: failure is None,
        )
    except ReauthLockedError:
        return _user_redirect(user_id, UserNotice.REAUTH_LOCKED)
    except ReauthFailedError:
        return _user_redirect(user_id, UserNotice.REAUTH_FAILED)


@router.post(ADMIN_USERS_PATH + "/{user_id}/role")
async def change_user_role(
    request: Request,
    user: ChangeRoleUser,
    user_id: UserId,
    csrf: CsrfField,
    role: Annotated[Role, Form()],
    reauth_code: ReauthPasswordField = "",
    totp_code: TotpField = "",
) -> Response:
    """改角色（要求当前口令；开了二步验证的还要验证码或恢复码）。"""
    verify_csrf(request, csrf)
    reauth = Reauth(reauth_code, totp_code.strip())
    service = get_context(request).user_admin
    failure = await _run_sensitive(
        request, user, user_id, lambda: service.change_role(user, user_id, role, reauth, request)
    )
    return failure or _user_redirect(user_id, UserNotice.ROLE_CHANGED)


@router.post(ADMIN_USERS_PATH + "/{user_id}/delete")
async def delete_user(
    request: Request,
    user: DeleteUser,
    user_id: UserId,
    csrf: CsrfField,
    reauth_code: ReauthPasswordField = "",
    totp_code: TotpField = "",
) -> Response:
    """删除账号及其名下的服务器登记（二次验证同改角色）。"""
    verify_csrf(request, csrf)
    reauth = Reauth(reauth_code, totp_code.strip())
    service = get_context(request).user_admin
    failure = await _run_sensitive(request, user, user_id, lambda: service.delete_user(user, user_id, reauth, request))
    return failure or redirect(f"{ADMIN_USERS_PATH}?notice={UserNotice.DELETED.value}")


@router.post(OWNER_TRANSFER_PATH)
async def transfer_owner(
    request: Request,
    user: TransferUser,
    csrf: CsrfField,
    target_user_id: Annotated[int, Form(ge=1, le=MAX_RECORD_ID)],
    reauth_code: ReauthPasswordField = "",
    totp_code: TotpField = "",
) -> Response:
    """把所有者转让给另一个正常状态的账号，自己降为管理员（二次验证同改角色）。"""
    verify_csrf(request, csrf)
    reauth = Reauth(reauth_code, totp_code.strip())
    service = get_context(request).user_admin

    async def action() -> None:
        refreshed = await service.transfer_owner(user, target_user_id, reauth, request)
        # 转让让双方的会话都失效；操作者刚通过二次验证，为当前浏览器重新建会话
        start_session(request, refreshed)

    failure = await _run_sensitive(request, user, target_user_id, action)
    return failure or _user_redirect(target_user_id, UserNotice.OWNER_TRANSFERRED)
