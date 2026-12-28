"""管理后台（``/admin/*``）：用户、邀请码、审计、系统设置、公告、QQ 槽位。

每条路由都挂 ``require_permission(...)``（Web 层），Service 层再按操作者的库内角色校验一次（两层校验）。
页面只输出账号元数据（契约「管理端可见字段」），不出任何人的事务、群消息、画像、设置值、密钥。
一次性明文（邀请码、重置链接）只在生成它的那次 POST 响应里直接渲染，不放进重定向地址。
"""

import logging
from collections.abc import Awaitable, Callable
from enum import StrEnum
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Form, Path, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import ValidationError

from note_cue.api.deps import get_context
from note_cue.api.forms import SMTP_FIELD_MESSAGES, SmtpSettingsForm, invalid_fields
from note_cue.api.render import (
    HTTP_BAD_REQUEST,
    HTTP_NOT_FOUND,
    HTTP_TOO_MANY_REQUESTS,
    MAX_ITEM_ID,
    CsrfField,
    redirect,
    render_page,
)
from note_cue.api.security import (
    CurrentUser,
    LoginRateLimiter,
    PermissionDeniedError,
    ReauthLockedError,
    WindowRateLimiter,
    client_key,
    require_permission,
    run_with_reauth,
    start_session,
    verify_csrf,
)
from note_cue.api.web_common import ReauthPasswordField, TotpField, invite_register_link
from note_cue.app_context import AppContext
from note_cue.consts.auth_consts import (
    ADMIN_ASSIGNABLE_ROLES,
    ADMIN_PAGE_SIZE,
    ADMIN_RESET_TOKEN_HOURS,
    DEFAULT_INVITE_DAYS,
    DEFAULT_INVITE_USES,
    MAX_ACTIVE_ANNOUNCEMENTS,
    MAX_ADMIN_SEARCH_LENGTH,
    MAX_ANNOUNCEMENT_LENGTH,
    MAX_INVITE_DAYS,
    MAX_INVITE_NOTE_LENGTH,
    MAX_INVITE_USES,
    MAX_TOTP_CODE_LENGTH,
    MAX_USERNAME_LENGTH,
    SMTP_TEST_ACCOUNT_MAX_PER_HOUR,
    AuditAction,
    Permission,
    Role,
    UserStatus,
    outranks,
)
from note_cue.consts.egress_consts import MAX_ALLOWED_PORT
from note_cue.consts.notify_consts import SmtpSecurity
from note_cue.consts.quota_consts import QUOTA_RANGES
from note_cue.consts.setting_consts import (
    MAX_EMAIL_LENGTH,
    MAX_HOSTNAME_LENGTH,
    MAX_MAIL_FROM_NAME_LENGTH,
    MAX_SECRET_LENGTH,
)
from note_cue.consts.slot_consts import MAX_SLOT_DAYS, MAX_SLOT_ID, MIN_SLOT_IDLE_DAYS, SLOT_POLICY_OFF
from note_cue.consts.web_consts import CHECKBOX_ON, MAX_PAGE_NUMBER, MAX_PASSWORD_LENGTH, AdminSection, NavKey
from note_cue.dao.audit_dao import AuditQuery
from note_cue.dao.user_dao import UserQuery
from note_cue.manager.llbot_client import LlbotError
from note_cue.service.errors import InvalidInputError
from note_cue.service.invite_service import CreatedInvite, InviteLimitError
from note_cue.service.slot_admin_service import (
    SlotAssignRejectedError,
    SlotEgressRequiredError,
    SlotManifestFaultError,
    SlotTargetError,
)
from note_cue.service.slot_service import SlotOccupantChangedError
from note_cue.service.user_admin_service import (
    AdminForbiddenError,
    AdminPage,
    AdminStateConflictError,
    AdminTargetNotFoundError,
    Reauth,
    ReauthFailedError,
    ResetLinkDelivery,
    ResetLinkResult,
    ResetMailUnavailableError,
    SmtpTestResult,
)
from note_cue.service.user_settings_service import SecretReentryRequiredError

logger = logging.getLogger(__name__)

router = APIRouter()

USERS_PATH = "/admin/users"
INVITES_PATH = "/admin/invites"
AUDIT_PATH = "/admin/audit"
SYSTEM_PATH = "/admin/system"
SYSTEM_SMTP_PATH = "/admin/system/smtp"
ANNOUNCEMENTS_PATH = "/admin/announcements"
SLOTS_PATH = "/admin/slots"
OWNER_TRANSFER_PATH = "/admin/owner/transfer"
RESET_PAGE_PATH = "/reset-password"
"""A 的重置页；管理员生成的链接指向它（令牌用途 ``admin_reset``）。"""
RESET_LINK_QUERY_KEY = "token"
URL_PATH_SEPARATOR = "/"
DETAIL_AUDIT_LIMIT = 10
"""用户详情页显示的最近审计条数（需要 ``audit.view``）。"""
NOT_FOUND_MESSAGE = "账号不存在"
INVITE_NOT_FOUND_MESSAGE = "邀请码不存在或已吊销"
ANNOUNCEMENT_NOT_FOUND_MESSAGE = "公告不存在"
SLOT_NOT_FOUND_MESSAGE = "槽位不存在"
REENTER_MESSAGE = "SMTP 服务器地址变了，请重新填写授权码；已保存的授权码不会发往新地址"
SMTP_CODE_INPUT = "smtp_password"
FROM_NAME_INPUT = "mail_from_name"
FROM_NAME_MESSAGE = "名字里有看不见的特殊字符，请删掉重新输入"
SLOT_IDLE_MESSAGE = f"请填 0，或 {MIN_SLOT_IDLE_DAYS} 到 {MAX_SLOT_DAYS} 之间的整数"
SLOT_RECLAIM_MESSAGE = f"请填 {SLOT_POLICY_OFF} 到 {MAX_SLOT_DAYS} 之间的整数"
SMTP_TEST_IP_MAX_PER_HOUR = SMTP_TEST_ACCOUNT_MAX_PER_HOUR
"""系统发信测试按来源 IP 的每小时上限，与按账号的相同（只有 admin 及以上能用）。"""
CHECKBOX_LENGTH = len(CHECKBOX_ON)
NUMBER_FIELD_LENGTH = 16
HTTP_OK = 200
HTTP_BAD_GATEWAY = 502
NO_STORE_HEADERS = {"Cache-Control": "no-store"}

reauth_limiter = LoginRateLimiter()
"""敏感动作二次验证失败的计数，按操作者 id；连续失败达到上限后锁定一段时间。测试里可 monkeypatch。"""
smtp_test_account_limiter = WindowRateLimiter(SMTP_TEST_ACCOUNT_MAX_PER_HOUR)
smtp_test_ip_limiter = WindowRateLimiter(SMTP_TEST_IP_MAX_PER_HOUR)


class AdminNotice(StrEnum):
    """管理页操作后的提示（经查询参数传递，取值走白名单）。"""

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
    INVALID = "invalid"
    INVITE_REVOKED = "invite_revoked"
    SAVED = "saved"
    SMTP_TEST_SENT = "smtp_test_sent"
    SMTP_TEST_SKIPPED = "smtp_test_skipped"
    SMTP_TEST_FAILED = "smtp_test_failed"
    RATE_LIMITED = "rate_limited"
    ANNOUNCEMENT_CREATED = "announcement_created"
    ANNOUNCEMENT_TOGGLED = "announcement_toggled"
    ANNOUNCEMENT_DELETED = "announcement_deleted"
    INVITE_LIMIT = "invite_limit"
    RESET_LINK_MAILED = "reset_link_mailed"
    RESET_MAIL_FAILED = "reset_mail_failed"
    RESET_MAIL_UNAVAILABLE = "reset_mail_unavailable"
    SLOT_ASSIGNED = "slot_assigned"
    SLOT_RECLAIMED = "slot_reclaimed"
    SLOT_DISABLED = "slot_disabled"
    SLOT_ENABLED = "slot_enabled"
    SLOT_FAULT_CLEARED = "slot_fault_cleared"
    SLOT_RETRIED = "slot_retried"
    SLOT_CONFLICT = "slot_conflict"
    SLOT_TARGET_INVALID = "slot_target_invalid"
    SLOT_EGRESS_REQUIRED = "slot_egress_required"
    SLOT_MANIFEST_MISSING = "slot_manifest_missing"
    SLOT_OCCUPANT_CHANGED = "slot_occupant_changed"


SMTP_TEST_NOTICES = {
    SmtpTestResult.SENT: AdminNotice.SMTP_TEST_SENT,
    SmtpTestResult.NOT_CONFIGURED: AdminNotice.SMTP_TEST_SKIPPED,
    SmtpTestResult.FAILED: AdminNotice.SMTP_TEST_FAILED,
}
REVIEW_NOTICES: dict[tuple[bool, bool], AdminNotice] = {
    (True, True): AdminNotice.APPROVED,
    (True, False): AdminNotice.APPROVED_MAIL_SKIPPED,
    (False, True): AdminNotice.REJECTED,
    (False, False): AdminNotice.REJECTED_MAIL_SKIPPED,
}
"""(是否通过, 通知邮件是否发出) → 提示。"""
SECTION_PERMISSIONS: dict[AdminSection, Permission] = {
    AdminSection.USERS: Permission.USER_VIEW_META,
    AdminSection.INVITES: Permission.INVITE_MANAGE,
    AdminSection.AUDIT: Permission.AUDIT_VIEW,
    AdminSection.SYSTEM: Permission.SYSTEM_SETTINGS,
    AdminSection.ANNOUNCEMENTS: Permission.ANNOUNCEMENT_MANAGE,
    AdminSection.SLOTS: Permission.SLOT_MANAGE,
    AdminSection.UPDATE: Permission.SYSTEM_UPDATE,
}
"""管理页二级导航：每个分区需要的权限点，没有的不显示。"""
NODE_ONLY_SECTIONS = frozenset({AdminSection.UPDATE})
"""只在节点模式出现的分区。"""

UserId = Annotated[int, Path(ge=1, le=MAX_ITEM_ID)]
RecordId = Annotated[int, Path(ge=1, le=MAX_ITEM_ID)]
SlotId = Annotated[int, Path(ge=0, le=MAX_SLOT_ID)]
PageParam = Annotated[int, Query(ge=1, le=MAX_PAGE_NUMBER)]
NoticeParam = Annotated[AdminNotice | None, Query()]
CheckboxField = Annotated[str, Form(max_length=CHECKBOX_LENGTH)]
EMPTY_FILTER = ""
EmptyFilter = Literal[""]
"""筛选表单里「全部」选项提交的空值；其余取值必须是枚举值，否则 422。"""

ViewMetaUser = Annotated[CurrentUser, Depends(require_permission(Permission.USER_VIEW_META))]
ApproveUser = Annotated[CurrentUser, Depends(require_permission(Permission.USER_APPROVE))]
DisableUser = Annotated[CurrentUser, Depends(require_permission(Permission.USER_DISABLE))]
ResetLinkUser = Annotated[CurrentUser, Depends(require_permission(Permission.USER_RESET_PASSWORD_LINK))]
ForceLogoutUser = Annotated[CurrentUser, Depends(require_permission(Permission.USER_FORCE_LOGOUT))]
ChangeRoleUser = Annotated[CurrentUser, Depends(require_permission(Permission.USER_CHANGE_ROLE))]
DeleteUser = Annotated[CurrentUser, Depends(require_permission(Permission.USER_DELETE))]
TransferUser = Annotated[CurrentUser, Depends(require_permission(Permission.OWNER_TRANSFER))]
InviteUser = Annotated[CurrentUser, Depends(require_permission(Permission.INVITE_MANAGE))]
AuditUser = Annotated[CurrentUser, Depends(require_permission(Permission.AUDIT_VIEW))]
SystemUser = Annotated[CurrentUser, Depends(require_permission(Permission.SYSTEM_SETTINGS))]
SmtpUser = Annotated[CurrentUser, Depends(require_permission(Permission.SYSTEM_SMTP))]
AnnouncementUser = Annotated[CurrentUser, Depends(require_permission(Permission.ANNOUNCEMENT_MANAGE))]
SlotUser = Annotated[CurrentUser, Depends(require_permission(Permission.SLOT_MANAGE))]

AdminAction = Callable[[], Awaitable[Any]]


def visible_sections(context: AppContext, user: CurrentUser) -> list[AdminSection]:
    """二级导航里该用户能看到的分区。"""
    hidden = frozenset() if context.settings.node_mode else NODE_ONLY_SECTIONS
    return [
        section for section, permission in SECTION_PERMISSIONS.items() if section not in hidden and user.can(permission)
    ]


async def _render_admin(
    request: Request,
    user: CurrentUser,
    template: str,
    section: AdminSection,
    values: dict[str, Any],
    status_code: int = HTTP_OK,
) -> HTMLResponse:
    sections = visible_sections(get_context(request), user)
    context = {"nav": NavKey.ADMIN, "section": section, "sections": sections, **values}
    return await render_page(request, template, context, status_code)


async def _not_found(request: Request, message: str) -> HTMLResponse:
    return await render_page(request, "error.html", {"message": message}, HTTP_NOT_FOUND)


def _user_redirect(user_id: int, notice: AdminNotice) -> RedirectResponse:
    return redirect(f"{USERS_PATH}/{user_id}?notice={notice.value}")


def _public_base_url(request: Request) -> str:
    """站点对外地址（``PUBLIC_BASE_URL``）。不用请求的 Host 头拼链接：伪造 Host 可以把令牌引到别的域名。"""
    return get_context(request).settings.public_base_url.rstrip(URL_PATH_SEPARATOR)


def _assignable_roles(user: CurrentUser) -> list[Role]:
    """操作者能把别人改成的角色：低于自己；涉及 admin 的需要 ``user.grant_admin``。"""
    can_grant_admin = user.can(Permission.USER_GRANT_ADMIN)
    return [role for role in Role if outranks(user.role, role) and (role in ADMIN_ASSIGNABLE_ROLES or can_grant_admin)]


# ---------------------------------------------------------------------- 用户


@router.get(USERS_PATH, response_class=HTMLResponse)
async def users_page(
    request: Request,
    user: ViewMetaUser,
    status: Annotated[UserStatus | EmptyFilter, Query()] = EMPTY_FILTER,
    role: Annotated[Role | EmptyFilter, Query()] = EMPTY_FILTER,
    q: Annotated[str, Query(max_length=MAX_ADMIN_SEARCH_LENGTH)] = "",
    page: PageParam = 1,
    notice: NoticeParam = None,
) -> HTMLResponse:
    """用户列表：按状态、角色筛选，按用户名 / 昵称 / 邮箱搜索；邮箱脱敏。"""
    keyword = q.strip()
    query = UserQuery(
        status=UserStatus(status) if status else None,
        role=Role(role) if role else None,
        keyword=keyword,
        page=page,
        page_size=ADMIN_PAGE_SIZE,
    )
    context = get_context(request)
    result = await context.user_admin.list_users(user, query)
    values = {
        "listing": result.listing,
        "slots": await context.admin_stats.slots_for_users(user, [row.id for row in result.listing.rows]),
        "status_counts": result.status_counts,
        "statuses": list(UserStatus),
        "roles": list(Role),
        "filter_status": status,
        "filter_role": role,
        "admin_keyword": keyword,
        "notice": notice,
    }
    return await _render_admin(request, user, "admin/users.html", AdminSection.USERS, values)


async def _render_user_detail(
    request: Request,
    user: CurrentUser,
    target_user_id: int,
    *,
    notice: AdminNotice | None = None,
    reset_link: str = "",
) -> HTMLResponse:
    context = get_context(request)
    try:
        detail = await context.user_admin.get_detail(user, target_user_id)
    except AdminTargetNotFoundError:
        return await _not_found(request, NOT_FOUND_MESSAGE)
    stats = await context.admin_stats.stats_for_users(user, [detail.id])
    slots = await context.admin_stats.slots_for_users(user, [detail.id])
    history = []
    if user.can(Permission.AUDIT_VIEW):
        history = await context.user_admin.list_audit_for_target(user, detail.id, DETAIL_AUDIT_LIMIT)
    can_view_quota = user.can(Permission.SYSTEM_SETTINGS)
    is_other = detail.id != user.id
    values = {
        "detail": detail,
        "stats": stats.get(detail.id),
        "owned": slots[detail.id],
        "quota": await context.quota_admin.get_user_quota(user, detail.id) if can_view_quota else None,
        "quota_ranges": QUOTA_RANGES,
        "history": history,
        "can_operate": is_other and outranks(user.role, detail.role),
        "can_transfer": is_other and user.can(Permission.OWNER_TRANSFER) and detail.status == UserStatus.ACTIVE,
        "assignable_roles": [role for role in _assignable_roles(user) if role != detail.role],
        "notice": notice,
        "reset_link": reset_link,
        "is_reset_link_relative": bool(reset_link) and not _public_base_url(request),
        "reset_mode": await _reset_mode(context, user),
        "reset_valid_hours": ADMIN_RESET_TOKEN_HOURS,
    }
    return await _render_admin(request, user, "admin/user_detail.html", AdminSection.USERS, values)


@router.get(USERS_PATH + "/{user_id}", response_class=HTMLResponse)
async def user_detail_page(
    request: Request, user: ViewMetaUser, user_id: UserId, notice: NoticeParam = None
) -> HTMLResponse:
    """用户详情：账号元数据与统计数；有 ``audit.view`` 时附带针对他的最近审计记录。"""
    return await _render_user_detail(request, user, user_id, notice=notice)


async def _run_user_action(request: Request, user_id: int, action: AdminAction) -> Response | None:
    """执行一个用户管理动作，把业务异常翻译成页面响应；成功返回 None，由调用方决定去向。"""
    try:
        await action()
    except AdminTargetNotFoundError:
        return await _not_found(request, NOT_FOUND_MESSAGE)
    except AdminForbiddenError as e:
        raise PermissionDeniedError(str(e)) from e
    except AdminStateConflictError:
        return _user_redirect(user_id, AdminNotice.STATE_CONFLICT)
    return None


async def _review(request: Request, user: CurrentUser, user_id: int, *, is_approved: bool) -> Response:
    context = get_context(request)
    review = context.user_admin.approve if is_approved else context.user_admin.reject
    failure = await _run_user_action(request, user_id, lambda: review(user, user_id, request))
    if failure is not None:
        return failure
    # 审批动作已经提交；发信失败只影响提示，不回滚审批（A 的方法不抛异常，失败返回 False）
    is_mailed = await context.auth.send_review_result_mail(user_id, is_approved=is_approved)
    return _user_redirect(user_id, REVIEW_NOTICES[(is_approved, bool(is_mailed))])


@router.post(USERS_PATH + "/{user_id}/approve")
async def approve_user(request: Request, user: ApproveUser, user_id: UserId, csrf: CsrfField) -> Response:
    """审批通过，并给对方发审批结果邮件（系统 SMTP）。"""
    verify_csrf(request, csrf)
    return await _review(request, user, user_id, is_approved=True)


@router.post(USERS_PATH + "/{user_id}/reject")
async def reject_user(request: Request, user: ApproveUser, user_id: UserId, csrf: CsrfField) -> Response:
    """拒绝注册（终态），并给对方发审批结果邮件（系统 SMTP）。"""
    verify_csrf(request, csrf)
    return await _review(request, user, user_id, is_approved=False)


async def _simple_action(request: Request, user_id: int, action: AdminAction, success: AdminNotice) -> Response:
    failure = await _run_user_action(request, user_id, action)
    return failure if failure is not None else _user_redirect(user_id, success)


@router.post(USERS_PATH + "/{user_id}/disable")
async def disable_user(request: Request, user: DisableUser, user_id: UserId, csrf: CsrfField) -> Response:
    """禁用账号，对方立即下线。"""
    verify_csrf(request, csrf)
    service = get_context(request).user_admin
    return await _simple_action(request, user_id, lambda: service.disable(user, user_id, request), AdminNotice.DISABLED)


@router.post(USERS_PATH + "/{user_id}/enable")
async def enable_user(request: Request, user: DisableUser, user_id: UserId, csrf: CsrfField) -> Response:
    """重新启用账号。"""
    verify_csrf(request, csrf)
    service = get_context(request).user_admin
    return await _simple_action(request, user_id, lambda: service.enable(user, user_id, request), AdminNotice.ENABLED)


@router.post(USERS_PATH + "/{user_id}/force-logout")
async def force_logout_user(request: Request, user: ForceLogoutUser, user_id: UserId, csrf: CsrfField) -> Response:
    """强制下线：对方所有设备上的登录立即失效。"""
    verify_csrf(request, csrf)
    service = get_context(request).user_admin
    return await _simple_action(
        request, user_id, lambda: service.force_logout(user, user_id, request), AdminNotice.LOGGED_OUT
    )


class ResetMode(StrEnum):
    """用户详情页上「重置口令」按钮的形态。"""

    MAIL = "mail"
    """配了系统发信：链接只发到对方注册邮箱。"""
    SHOW = "show"
    """没配系统发信、操作者是 owner：生成并显示链接。"""
    UNAVAILABLE = "unavailable"
    """没配系统发信、操作者不是 owner：提示联系站长。"""


async def _reset_mode(context: AppContext, user: CurrentUser) -> ResetMode:
    if await context.auth.is_mail_available():
        return ResetMode.MAIL
    return ResetMode.SHOW if user.can(Permission.USER_RESET_LINK_VIEW) else ResetMode.UNAVAILABLE


RESET_DELIVERY_NOTICES = {
    ResetLinkDelivery.MAILED: AdminNotice.RESET_LINK_MAILED,
    ResetLinkDelivery.MAIL_FAILED: AdminNotice.RESET_MAIL_FAILED,
}


@router.post(USERS_PATH + "/{user_id}/reset-link", response_class=HTMLResponse)
async def reset_link_user(request: Request, user: ResetLinkUser, user_id: UserId, csrf: CsrfField) -> Response:
    """发起口令重置。配了系统发信时链接只发到对方的注册邮箱，页面只提示已发送；没配时只有 owner 能看到链接
    （只在这次响应里显示一次，不进地址栏、日志与审计），其他角色看到「未配置发信，请联系站长」。"""
    verify_csrf(request, csrf)
    results: list[ResetLinkResult] = []

    async def action() -> None:
        results.append(await get_context(request).user_admin.create_reset_link(user, user_id, request))

    try:
        failure = await _run_user_action(request, user_id, action)
    except ResetMailUnavailableError:
        return _user_redirect(user_id, AdminNotice.RESET_MAIL_UNAVAILABLE)
    if failure is not None:
        return failure
    result = results[0]
    if result.delivery != ResetLinkDelivery.SHOWN:
        return _user_redirect(user_id, RESET_DELIVERY_NOTICES[result.delivery])
    link = f"{_public_base_url(request)}{RESET_PAGE_PATH}?{RESET_LINK_QUERY_KEY}={result.plain}"
    return await _render_user_detail(request, user, user_id, reset_link=link)


async def _run_sensitive(
    request: Request, user: CurrentUser, user_id: int, action: AdminAction
) -> tuple[Response | None, Any]:
    """执行要求二次验证的动作：连续失败按操作者锁定一段时间。成功时返回 (None, 动作的返回值)。"""
    try:
        return None, await run_with_reauth(reauth_limiter, request, user, action)
    except ReauthLockedError:
        return _user_redirect(user_id, AdminNotice.REAUTH_LOCKED), None
    except ReauthFailedError:
        return _user_redirect(user_id, AdminNotice.REAUTH_FAILED), None
    except AdminTargetNotFoundError:
        return await _not_found(request, NOT_FOUND_MESSAGE), None
    except AdminForbiddenError as e:
        raise PermissionDeniedError(str(e)) from e
    except AdminStateConflictError:
        return _user_redirect(user_id, AdminNotice.STATE_CONFLICT), None


@router.post(USERS_PATH + "/{user_id}/role")
async def change_user_role(
    request: Request,
    user: ChangeRoleUser,
    user_id: UserId,
    csrf: CsrfField,
    role: Annotated[Role, Form()],
    reauth_code: ReauthPasswordField = "",
    totp_code: TotpField = "",
) -> Response:
    """改角色（要求当前口令；开了 TOTP 的还要验证码或恢复码）。"""
    verify_csrf(request, csrf)
    reauth = Reauth(reauth_code, totp_code.strip())
    service = get_context(request).user_admin
    failure, _ = await _run_sensitive(
        request, user, user_id, lambda: service.change_role(user, user_id, role, reauth, request)
    )
    return failure or _user_redirect(user_id, AdminNotice.ROLE_CHANGED)


@router.post(USERS_PATH + "/{user_id}/delete")
async def delete_user(
    request: Request,
    user: DeleteUser,
    user_id: UserId,
    csrf: CsrfField,
    reauth_code: ReauthPasswordField = "",
    totp_code: TotpField = "",
) -> Response:
    """删除账号及其全部数据（要求当前口令；开了 TOTP 的还要验证码或恢复码）。"""
    verify_csrf(request, csrf)
    reauth = Reauth(reauth_code, totp_code.strip())
    service = get_context(request).user_admin
    failure, _ = await _run_sensitive(
        request, user, user_id, lambda: service.delete_user(user, user_id, reauth, request)
    )
    return failure or redirect(f"{USERS_PATH}?notice={AdminNotice.DELETED.value}")


@router.post(OWNER_TRANSFER_PATH)
async def transfer_owner(
    request: Request,
    user: TransferUser,
    csrf: CsrfField,
    target_user_id: Annotated[int, Form(ge=1, le=MAX_ITEM_ID)],
    reauth_code: ReauthPasswordField = "",
    totp_code: TotpField = "",
) -> Response:
    """把 owner 转让给另一个 active 账号，自己降为 admin（要求当前口令与验证码）。"""
    verify_csrf(request, csrf)
    reauth = Reauth(reauth_code, totp_code.strip())
    service = get_context(request).user_admin
    failure, refreshed = await _run_sensitive(
        request, user, target_user_id, lambda: service.transfer_owner(user, target_user_id, reauth, request)
    )
    if failure is not None:
        return failure
    # 转让把双方的会话版本号都加了一；操作者刚通过二次验证，为当前浏览器重新建会话
    start_session(request, refreshed)
    return _user_redirect(target_user_id, AdminNotice.OWNER_TRANSFERRED)


# ---------------------------------------------------------------------- 邀请码


async def _render_invites(
    request: Request,
    user: CurrentUser,
    page: int,
    *,
    notice: AdminNotice | None = None,
    created: CreatedInvite | None = None,
    status_code: int = HTTP_OK,
) -> HTMLResponse:
    listing = await get_context(request).invites.list_page(user, page, ADMIN_PAGE_SIZE)
    base_url = _public_base_url(request)
    values = {
        "listing": listing,
        "notice": notice,
        "created": created,
        "register_link": invite_register_link(base_url, created.code) if created else "",
        "is_register_link_relative": not base_url,
        "is_own_only": not outranks(user.role, Role.STAFF),
        "limits": {"max_uses": MAX_INVITE_USES, "max_days": MAX_INVITE_DAYS, "note": MAX_INVITE_NOTE_LENGTH},
        "defaults": {"uses": DEFAULT_INVITE_USES, "days": DEFAULT_INVITE_DAYS},
    }
    return await _render_admin(request, user, "admin/invites.html", AdminSection.INVITES, values, status_code)


@router.get(INVITES_PATH, response_class=HTMLResponse)
async def invites_page(request: Request, user: InviteUser, page: PageParam = 1, notice: NoticeParam = None) -> Response:
    """邀请码列表与生成表单；staff 只看到自己建的。"""
    return await _render_invites(request, user, page, notice=notice)


@router.post(INVITES_PATH, response_class=HTMLResponse)
async def create_invite(
    request: Request,
    user: InviteUser,
    csrf: CsrfField,
    max_uses: Annotated[int, Form(ge=1, le=MAX_INVITE_USES)] = DEFAULT_INVITE_USES,
    valid_days: Annotated[int, Form(ge=1, le=MAX_INVITE_DAYS)] = DEFAULT_INVITE_DAYS,
    note: Annotated[str, Form(max_length=MAX_INVITE_NOTE_LENGTH)] = "",
) -> Response:
    """生成邀请码；明文直接显示在这次响应里，只显示一次。"""
    verify_csrf(request, csrf)
    try:
        created = await get_context(request).invites.create(
            user, max_uses=max_uses, valid_days=valid_days, note=note, request=request
        )
    except InvalidInputError:
        return await _render_invites(request, user, 1, notice=AdminNotice.INVALID, status_code=HTTP_BAD_REQUEST)
    except InviteLimitError:
        return await _render_invites(
            request, user, 1, notice=AdminNotice.INVITE_LIMIT, status_code=HTTP_TOO_MANY_REQUESTS
        )
    except AdminForbiddenError as e:
        raise PermissionDeniedError(str(e)) from e
    return await _render_invites(request, user, 1, created=created)


@router.post(INVITES_PATH + "/{invite_id}/revoke")
async def revoke_invite(request: Request, user: InviteUser, invite_id: RecordId, csrf: CsrfField) -> Response:
    """吊销邀请码；staff 只能吊销自己建的（别人的按不存在处理）。"""
    verify_csrf(request, csrf)
    try:
        await get_context(request).invites.revoke(user, invite_id, request)
    except AdminTargetNotFoundError:
        return await _not_found(request, INVITE_NOT_FOUND_MESSAGE)
    except AdminForbiddenError as e:
        raise PermissionDeniedError(str(e)) from e
    return redirect(f"{INVITES_PATH}?notice={AdminNotice.INVITE_REVOKED.value}")


# ---------------------------------------------------------------------- 审计


@router.get(AUDIT_PATH, response_class=HTMLResponse)
async def audit_page(
    request: Request,
    user: AuditUser,
    action: Annotated[AuditAction | EmptyFilter, Query()] = EMPTY_FILTER,
    actor: Annotated[str, Query(max_length=MAX_USERNAME_LENGTH)] = "",
    target: Annotated[str, Query(max_length=MAX_USERNAME_LENGTH)] = "",
    page: PageParam = 1,
) -> HTMLResponse:
    """审计日志：按动作、操作者、目标用户名筛选，新的在前。"""
    query = AuditQuery(
        action=AuditAction(action) if action else None,
        actor_name=actor.strip(),
        target_name=target.strip(),
        page=page,
        page_size=ADMIN_PAGE_SIZE,
    )
    logs, total = await get_context(request).user_admin.list_audit_page(user, query)
    values = {
        "listing": AdminPage(logs, total, page, ADMIN_PAGE_SIZE),
        "actions": list(AuditAction),
        "filter_action": action,
        "filter_actor": query.actor_name,
        "filter_target": query.target_name,
    }
    return await _render_admin(request, user, "admin/audit.html", AdminSection.AUDIT, values)


# ---------------------------------------------------------------------- 系统设置


async def render_system(
    request: Request,
    user: CurrentUser,
    *,
    notice: AdminNotice | None = None,
    field_errors: dict[str, str] | None = None,
    typed: dict[str, str] | None = None,
) -> HTMLResponse:
    """渲染系统设置页；``quota_routes`` 保存默认配额失败时也用它。

    Args:
        request: 当前请求。
        user: 操作者。
        notice: 页面顶部的提示。
        field_errors: 没通过校验的栏目（输入框名 → 说明）；非空时状态码是 400，并提示什么都没有保存。
        typed: 没通过校验时那个表单刚填的内容（输入框名 → 值）；授权码不放进来。

    Raises:
        AdminForbiddenError: 没有 ``system.settings``。
        DAOError: 读库失败。
    """
    overview = await get_context(request).user_admin.system_overview(user)
    values = {
        # 系统 SMTP 只有 owner 能看能改（system.smtp）；admin 的页面不显示 SMTP 区
        "overview": overview,
        "slot_policy": await get_context(request).user_admin.get_slot_policy(user),
        "slot_day_limits": {"idle_min": MIN_SLOT_IDLE_DAYS, "max": MAX_SLOT_DAYS},
        "is_hosted_slots_enabled": await get_context(request).slot_admin.is_hosted_slots_enabled(user),
        "is_node_mode": get_context(request).settings.node_mode,
        "quota": await get_context(request).quota_admin.get_defaults(user),
        "slot_limit_fallback": get_context(request).quotas.fallback_slot_limit,
        "quota_ranges": QUOTA_RANGES,
        "can_manage_smtp": user.can(Permission.SYSTEM_SMTP),
        "notice": AdminNotice.INVALID if field_errors else notice,
        "field_errors": field_errors or {},
        "typed": typed or {},
        "smtp_securities": list(SmtpSecurity),
        "limits": {
            "hostname": MAX_HOSTNAME_LENGTH,
            "email": MAX_EMAIL_LENGTH,
            "secret": MAX_SECRET_LENGTH,
            "from_name": MAX_MAIL_FROM_NAME_LENGTH,
            "port": MAX_ALLOWED_PORT,
        },
    }
    status_code = HTTP_BAD_REQUEST if field_errors else HTTP_OK
    return await _render_admin(request, user, "admin/system.html", AdminSection.SYSTEM, values, status_code)


@router.get(SYSTEM_PATH, response_class=HTMLResponse)
async def system_page(request: Request, user: SystemUser, notice: NoticeParam = None) -> HTMLResponse:
    """系统设置：注册开关、托管开关、QQ 槽位的不活跃策略与默认配额；owner 另有系统 SMTP 与发件人显示名。

    账号邮件只用系统 SMTP；授权码只显示来源。
    """
    return await render_system(request, user, notice=notice)


SmtpCodeField = Annotated[str, Form(alias="smtp_password", max_length=MAX_SECRET_LENGTH)]
ClearSmtpCodeField = Annotated[str, Form(alias="clear_smtp_password", max_length=CHECKBOX_LENGTH)]


SlotDaysField = Annotated[str, Form(max_length=NUMBER_FIELD_LENGTH)]


def _parse_slot_days(raw: str, min_days: int = SLOT_POLICY_OFF) -> int | None:
    """解析不活跃策略的天数：0 表示关闭，否则在 ``min_days``–``MAX_SLOT_DAYS``；不合要求返回 None。"""
    text = raw.strip()
    if not text.isdecimal():
        return None
    days = int(text)
    return days if days == SLOT_POLICY_OFF or min_days <= days <= MAX_SLOT_DAYS else None


@router.post(SYSTEM_PATH)
async def update_system(
    request: Request,
    user: SystemUser,
    csrf: CsrfField,
    registration_open: CheckboxField = "",
    hosted_slots_enabled: CheckboxField = "",
    slot_idle_days: SlotDaysField = "",
    slot_reclaim_days: SlotDaysField = "",
) -> Response:
    """保存系统设置里 SMTP 以外的部分：注册开关、托管开关，以及 QQ 槽位的不活跃策略（两项都没提交时不改策略）。

    策略不合法时整个表单都不保存，留在页面上，保留填过的内容。
    """
    verify_csrf(request, csrf)
    service = get_context(request).user_admin
    idle_days = _parse_slot_days(slot_idle_days, MIN_SLOT_IDLE_DAYS)
    reclaim_days = _parse_slot_days(slot_reclaim_days)
    has_policy = bool(slot_idle_days or slot_reclaim_days)
    if has_policy and (idle_days is None or reclaim_days is None):
        errors = {
            **({"slot_idle_days": SLOT_IDLE_MESSAGE} if idle_days is None else {}),
            **({"slot_reclaim_days": SLOT_RECLAIM_MESSAGE} if reclaim_days is None else {}),
        }
        typed = {
            "registration_open": registration_open,
            "hosted_slots_enabled": hosted_slots_enabled,
            "slot_idle_days": slot_idle_days,
            "slot_reclaim_days": slot_reclaim_days,
        }
        return await render_system(request, user, field_errors=errors, typed=typed)
    try:
        if has_policy and idle_days is not None and reclaim_days is not None:
            await service.update_slot_policy(user, idle_days, reclaim_days, request)
        await get_context(request).slot_admin.update_hosted_slots(
            user, request, is_enabled=hosted_slots_enabled == CHECKBOX_ON
        )
        await service.update_system_settings(user, registration_open == CHECKBOX_ON, request)
    except AdminForbiddenError as e:
        raise PermissionDeniedError(str(e)) from e
    return redirect(f"{SYSTEM_PATH}?notice={AdminNotice.SAVED.value}")


@router.post(SYSTEM_SMTP_PATH)
async def update_system_smtp(
    request: Request,
    user: SmtpUser,
    csrf: CsrfField,
    smtp_host: Annotated[str, Form(max_length=MAX_HOSTNAME_LENGTH)] = "",
    smtp_port: Annotated[str, Form(max_length=NUMBER_FIELD_LENGTH)] = "",
    smtp_security: Annotated[str, Form(max_length=MAX_HOSTNAME_LENGTH)] = "",
    smtp_user: Annotated[str, Form(max_length=MAX_EMAIL_LENGTH)] = "",
    smtp_auth_code: SmtpCodeField = "",
    clear_smtp_auth_code: ClearSmtpCodeField = "",
    mail_from_name: Annotated[str, Form(max_length=MAX_MAIL_FROM_NAME_LENGTH)] = "",
) -> Response:
    """保存系统 SMTP 与发件人显示名（只有 owner）。授权码留空保持不变；发件人显示名不能含控制字符（防邮件头注入）。

    没通过校验时什么都不保存，留在页面上，保留填过的内容；授权码不回填。
    """
    verify_csrf(request, csrf)
    from_name = mail_from_name.strip()
    typed = {
        "smtp_host": smtp_host,
        "smtp_port": smtp_port,
        "smtp_security": smtp_security,
        "smtp_user": smtp_user,
        FROM_NAME_INPUT: mail_from_name,
    }
    form: SmtpSettingsForm | None = None
    errors = {} if from_name.isprintable() else {FROM_NAME_INPUT: FROM_NAME_MESSAGE}
    try:
        form = SmtpSettingsForm.model_validate(
            {
                "host": smtp_host,
                "port": smtp_port,
                "security": smtp_security,
                "user": smtp_user,
                "password": smtp_auth_code,
                "should_clear_password": clear_smtp_auth_code == CHECKBOX_ON,
            }
        )
    except ValidationError as e:
        errors |= invalid_fields(e, SMTP_FIELD_MESSAGES)
    # 渲染放在 except 外面：万一渲染出错，日志里的异常链不会带上授权码
    if form is None or errors:
        return await render_system(request, user, field_errors=errors, typed=typed)
    try:
        await get_context(request).user_admin.update_system_smtp(user, form.to_update(), from_name, request)
    except SecretReentryRequiredError:
        return await render_system(request, user, field_errors={SMTP_CODE_INPUT: REENTER_MESSAGE}, typed=typed)
    except AdminForbiddenError as e:
        raise PermissionDeniedError(str(e)) from e
    return redirect(f"{SYSTEM_PATH}?notice={AdminNotice.SAVED.value}")


@router.post(SYSTEM_SMTP_PATH + "/test")
async def test_system_smtp(request: Request, user: SmtpUser, csrf: CsrfField) -> Response:
    """用系统 SMTP 给自己的邮箱发一封测试邮件；按账号与按来源 IP 各有每小时上限。"""
    verify_csrf(request, csrf)
    is_ip_allowed = smtp_test_ip_limiter.try_acquire(client_key(request))
    if not is_ip_allowed or not smtp_test_account_limiter.try_acquire(str(user.id)):
        return redirect(f"{SYSTEM_PATH}?notice={AdminNotice.RATE_LIMITED.value}")
    try:
        result = await get_context(request).user_admin.send_smtp_test(user)
    except AdminForbiddenError as e:
        raise PermissionDeniedError(str(e)) from e
    return redirect(f"{SYSTEM_PATH}?notice={SMTP_TEST_NOTICES[result].value}")


# ---------------------------------------------------------------------- 公告


async def _render_announcements(
    request: Request,
    user: CurrentUser,
    page: int,
    *,
    notice: AdminNotice | None = None,
    draft: str = "",
    status_code: int = HTTP_OK,
) -> HTMLResponse:
    listing = await get_context(request).announcements.list_page(user, page, ADMIN_PAGE_SIZE)
    values = {
        "listing": listing,
        "notice": notice,
        "draft": draft,
        "max_length": MAX_ANNOUNCEMENT_LENGTH,
        "max_active": MAX_ACTIVE_ANNOUNCEMENTS,
    }
    return await _render_admin(
        request, user, "admin/announcements.html", AdminSection.ANNOUNCEMENTS, values, status_code
    )


@router.get(ANNOUNCEMENTS_PATH, response_class=HTMLResponse)
async def announcements_page(
    request: Request, user: AnnouncementUser, page: PageParam = 1, notice: NoticeParam = None
) -> HTMLResponse:
    """公告列表与发布表单。"""
    return await _render_announcements(request, user, page, notice=notice)


@router.post(ANNOUNCEMENTS_PATH)
async def create_announcement(
    request: Request,
    user: AnnouncementUser,
    csrf: CsrfField,
    body: Annotated[str, Form(max_length=MAX_ANNOUNCEMENT_LENGTH)] = "",
) -> Response:
    """发布公告（纯文本，立即生效）。"""
    verify_csrf(request, csrf)
    try:
        await get_context(request).announcements.create(user, body, request)
    except InvalidInputError:
        return await _render_announcements(
            request, user, 1, notice=AdminNotice.INVALID, draft=body, status_code=HTTP_BAD_REQUEST
        )
    except AdminForbiddenError as e:
        raise PermissionDeniedError(str(e)) from e
    return redirect(f"{ANNOUNCEMENTS_PATH}?notice={AdminNotice.ANNOUNCEMENT_CREATED.value}")


@router.post(ANNOUNCEMENTS_PATH + "/{announcement_id}/toggle")
async def toggle_announcement(
    request: Request, user: AnnouncementUser, announcement_id: RecordId, csrf: CsrfField
) -> Response:
    """启用 / 停用公告。"""
    verify_csrf(request, csrf)
    try:
        await get_context(request).announcements.toggle(user, announcement_id, request)
    except AdminTargetNotFoundError:
        return await _not_found(request, ANNOUNCEMENT_NOT_FOUND_MESSAGE)
    except AdminForbiddenError as e:
        raise PermissionDeniedError(str(e)) from e
    return redirect(f"{ANNOUNCEMENTS_PATH}?notice={AdminNotice.ANNOUNCEMENT_TOGGLED.value}")


@router.post(ANNOUNCEMENTS_PATH + "/{announcement_id}/delete")
async def delete_announcement(
    request: Request, user: AnnouncementUser, announcement_id: RecordId, csrf: CsrfField
) -> Response:
    """删除公告。"""
    verify_csrf(request, csrf)
    try:
        await get_context(request).announcements.delete(user, announcement_id, request)
    except AdminTargetNotFoundError:
        return await _not_found(request, ANNOUNCEMENT_NOT_FOUND_MESSAGE)
    except AdminForbiddenError as e:
        raise PermissionDeniedError(str(e)) from e
    return redirect(f"{ANNOUNCEMENTS_PATH}?notice={AdminNotice.ANNOUNCEMENT_DELETED.value}")


# ---------------------------------------------------------------------- QQ 槽位


OCCUPANT_ID_PATTERN = r"^[0-9]*$"
MAX_OCCUPANT_ID_LENGTH = 18
SLOT_ERROR_NOTICES: tuple[tuple[type[InvalidInputError], AdminNotice], ...] = (
    (SlotTargetError, AdminNotice.SLOT_TARGET_INVALID),
    (SlotEgressRequiredError, AdminNotice.SLOT_EGRESS_REQUIRED),
    (SlotManifestFaultError, AdminNotice.SLOT_MANIFEST_MISSING),
    (SlotOccupantChangedError, AdminNotice.SLOT_OCCUPANT_CHANGED),
    (InvalidInputError, AdminNotice.SLOT_CONFLICT),
)
"""槽位动作被拒的原因 → 提示；基类放最后兜底。"""
SlotReauthField = Annotated[str, Form(alias="password", max_length=MAX_PASSWORD_LENGTH)]
ExpectedOccupantField = Annotated[
    str, Form(alias="expected_user_id", pattern=OCCUPANT_ID_PATTERN, max_length=MAX_OCCUPANT_ID_LENGTH)
]
"""页面上看到的占用者 id；空串表示没有占用者。"""
SlotReauthCodeField = Annotated[str, Form(alias="code", max_length=MAX_TOTP_CODE_LENGTH)]


def _slots_redirect(notice: AdminNotice) -> RedirectResponse:
    return redirect(f"{SLOTS_PATH}?notice={notice.value}")


async def _run_slot_action(request: Request, action: AdminAction, success: AdminNotice) -> Response:
    """执行一个槽位动作，把业务异常翻译成页面响应；二次验证失败、分配被拒由调用方处理。"""
    try:
        await action()
    except AdminTargetNotFoundError:
        return await _not_found(request, SLOT_NOT_FOUND_MESSAGE)
    except AdminForbiddenError as e:
        raise PermissionDeniedError(str(e)) from e
    except SlotAssignRejectedError:
        raise
    except InvalidInputError as e:
        return _slots_redirect(next(notice for kind, notice in SLOT_ERROR_NOTICES if isinstance(e, kind)))
    return _slots_redirect(success)


async def _render_slots(
    request: Request,
    user: CurrentUser,
    *,
    notice: AdminNotice | None = None,
    assign_error: str = "",
    status_code: int = HTTP_OK,
) -> HTMLResponse:
    overview = await get_context(request).slot_admin.overview(user)
    values = {"overview": overview, "notice": notice, "assign_error": assign_error}
    return await _render_admin(request, user, "admin/slots.html", AdminSection.SLOTS, values, status_code)


@router.get(SLOTS_PATH, response_class=HTMLResponse)
async def slots_page(request: Request, user: SlotUser, notice: NoticeParam = None) -> HTMLResponse:
    """QQ 槽位表与排队表，只有元数据。"""
    return await _render_slots(request, user, notice=notice)


@router.get(SLOTS_PATH + "/{slot_id}/logs", response_class=HTMLResponse)
async def slot_logs_page(request: Request, user: SlotUser, slot_id: SlotId) -> HTMLResponse:
    """LLBot 实例日志：只在页面上显示，不写日志、不缓存；别人占用的槽位只有 owner 能看，每次查看写审计。"""
    lines: list[str] = []
    status_code = HTTP_OK
    try:
        lines = await get_context(request).slot_admin.instance_logs(user, slot_id, request)
    except AdminTargetNotFoundError:
        return await _not_found(request, SLOT_NOT_FOUND_MESSAGE)
    except AdminForbiddenError as e:
        raise PermissionDeniedError(str(e)) from e
    except LlbotError as e:
        # 只记错误类型：异常里可能带 LLBot 返回的内容
        logger.warning("slot logs unavailable: slot_id=%d error=%s", slot_id, type(e).__name__)
        status_code = HTTP_BAD_GATEWAY
    values = {"slot_id": slot_id, "lines": lines, "is_unavailable": status_code != HTTP_OK}
    response = await _render_admin(request, user, "admin/slot_logs.html", AdminSection.SLOTS, values, status_code)
    response.headers.update(NO_STORE_HEADERS)
    return response


@router.post(SLOTS_PATH + "/{slot_id}/assign")
async def assign_slot(
    request: Request,
    user: SlotUser,
    slot_id: SlotId,
    csrf: CsrfField,
    username: Annotated[str, Form(max_length=MAX_USERNAME_LENGTH)] = "",
) -> Response:
    """把空闲槽位手动分给一个 active、还没有槽位的用户；被拒时（如对方的代理与边车不兼容）在页面上显示原因。"""
    verify_csrf(request, csrf)
    service = get_context(request).slot_admin

    async def action() -> None:
        await service.assign(user, slot_id, await service.find_target(user, username), request)

    try:
        return await _run_slot_action(request, action, AdminNotice.SLOT_ASSIGNED)
    except SlotAssignRejectedError as e:
        return await _render_slots(request, user, assign_error=str(e), status_code=HTTP_BAD_REQUEST)


@router.post(SLOTS_PATH + "/{slot_id}/reclaim")
async def reclaim_slot(
    request: Request,
    user: SlotUser,
    slot_id: SlotId,
    csrf: CsrfField,
    reauth_code: SlotReauthField = "",
    totp_code: SlotReauthCodeField = "",
    expected_user: ExpectedOccupantField = "",
) -> Response:
    """回收槽位，清除对方的 QQ 登录会话（要求当前口令；开了 TOTP 的还要验证码或恢复码）。

    表单带着页面上看到的占用者；槽位已经换了人就不回收，提示刷新。
    """
    verify_csrf(request, csrf)
    reauth = Reauth(reauth_code, totp_code.strip())
    expected_user_id = int(expected_user) if expected_user else None
    service = get_context(request).slot_admin

    async def action() -> Response:
        return await _run_slot_action(
            request,
            lambda: service.reclaim(user, slot_id, reauth, request, expected_user_id=expected_user_id),
            AdminNotice.SLOT_RECLAIMED,
        )

    try:
        # reclaim 先做二次验证再看槽位：能正常返回，就说明验证通过了，槽位不能回收时也清零
        return await run_with_reauth(reauth_limiter, request, user, action)
    except ReauthLockedError:
        return _slots_redirect(AdminNotice.REAUTH_LOCKED)
    except ReauthFailedError:
        return _slots_redirect(AdminNotice.REAUTH_FAILED)


@router.post(SLOTS_PATH + "/{slot_id}/disable")
async def disable_slot(request: Request, user: SlotUser, slot_id: SlotId, csrf: CsrfField) -> Response:
    """停用空闲槽位。"""
    verify_csrf(request, csrf)
    service = get_context(request).slot_admin
    return await _run_slot_action(request, lambda: service.disable(user, slot_id, request), AdminNotice.SLOT_DISABLED)


@router.post(SLOTS_PATH + "/{slot_id}/enable")
async def enable_slot(request: Request, user: SlotUser, slot_id: SlotId, csrf: CsrfField) -> Response:
    """启用停用的槽位。"""
    verify_csrf(request, csrf)
    service = get_context(request).slot_admin
    return await _run_slot_action(request, lambda: service.enable(user, slot_id, request), AdminNotice.SLOT_ENABLED)


@router.post(SLOTS_PATH + "/{slot_id}/clear-fault")
async def clear_slot_fault(request: Request, user: SlotUser, slot_id: SlotId, csrf: CsrfField) -> Response:
    """清除槽位异常；清掉后会让 QQ 直连、或只能由清单同步清除的，拒绝并说明原因。"""
    verify_csrf(request, csrf)
    service = get_context(request).slot_admin
    return await _run_slot_action(
        request, lambda: service.clear_fault(user, slot_id, request), AdminNotice.SLOT_FAULT_CLEARED
    )


@router.post(SLOTS_PATH + "/{slot_id}/retry")
async def retry_slot(request: Request, user: SlotUser, slot_id: SlotId, csrf: CsrfField) -> Response:
    """重试失败的分配或回收。"""
    verify_csrf(request, csrf)
    service = get_context(request).slot_admin
    return await _run_slot_action(request, lambda: service.retry(user, slot_id, request), AdminNotice.SLOT_RETRIED)
