"""管理端：版本发布与灰度进度（``/admin/releases*``）。业务规则全部在 ``ReleaseService``。"""

from enum import StrEnum
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, Request
from fastapi.responses import HTMLResponse, Response

from note_cue.api.security import CurrentUser, PermissionDeniedError, verify_csrf
from note_cue.api.web_common import CsrfField, redirect, render_page
from note_cue.consts.auth_consts import ADMIN_PAGE_SIZE
from note_cue.consts.web_consts import MAX_PAGE_NUMBER
from note_cue.service.user_admin_service import AdminForbiddenError, AdminTargetNotFoundError
from note_cue_hub.api.admin_reauth import (
    ActionResult,
    ReauthPasswordField,
    TotpField,
    run_action,
    run_sensitive_action,
)
from note_cue_hub.api.admin_user_routes import not_found_page
from note_cue_hub.api.deps import get_context
from note_cue_hub.api.hub_security import require_hub_permission
from note_cue_hub.consts.auth_consts import HubPermission
from note_cue_hub.consts.release_consts import (
    OFFER_TIMEOUT_MINUTES,
    ROLLOUT_ABSENT_HOURS,
    ROLLOUT_CONCURRENCY,
    ROLLOUT_MAX_FAILED_USERS,
)
from note_cue_hub.consts.web_consts import ADMIN_RELEASES_PATH, HubNavKey
from note_cue_release.consts import MAX_SEQUENCE

router = APIRouter()

RELEASE_NOT_FOUND_MESSAGE = "版本不存在"
DETAIL_PATH = ADMIN_RELEASES_PATH + "/{sequence}"
ROLLOUT_LIMITS = {
    "concurrency": ROLLOUT_CONCURRENCY,
    "failed_users": ROLLOUT_MAX_FAILED_USERS,
    "offer_timeout_minutes": OFFER_TIMEOUT_MINUTES,
    "absent_hours": ROLLOUT_ABSENT_HOURS,
}
"""页面说明里要写的几个固定数值。"""


class ReleaseNotice(StrEnum):
    """版本操作后的提示（经查询参数传递，取值走白名单）。"""

    APPROVED = "release_approved"
    PAUSED = "release_paused"
    RESUMED = "release_resumed"
    WITHDRAWN = "release_withdrawn"
    STATE_CONFLICT = "release_conflict"
    REAUTH_FAILED = "reauth_failed"
    REAUTH_LOCKED = "reauth_locked"


FAILURE_NOTICES = {
    ActionResult.STATE_CONFLICT: ReleaseNotice.STATE_CONFLICT,
    ActionResult.REAUTH_FAILED: ReleaseNotice.REAUTH_FAILED,
    ActionResult.REAUTH_LOCKED: ReleaseNotice.REAUTH_LOCKED,
}

Viewer = Annotated[CurrentUser, Depends(require_hub_permission(HubPermission.RELEASE_VIEW))]
Pauser = Annotated[CurrentUser, Depends(require_hub_permission(HubPermission.RELEASE_PAUSE))]
Manager = Annotated[CurrentUser, Depends(require_hub_permission(HubPermission.RELEASE_MANAGE))]
SequenceParam = Annotated[int, Path(ge=1, le=MAX_SEQUENCE)]


async def _finish(request: Request, sequence: int, result: ActionResult, success: ReleaseNotice) -> Response:
    if result == ActionResult.NOT_FOUND:
        return await not_found_page(request, RELEASE_NOT_FOUND_MESSAGE)
    notice = FAILURE_NOTICES.get(result, success)
    return redirect(f"{ADMIN_RELEASES_PATH}/{sequence}?notice={notice.value}")


@router.get(ADMIN_RELEASES_PATH, response_class=HTMLResponse)
async def releases_page(
    request: Request, user: Viewer, page: Annotated[int, Query(ge=1, le=MAX_PAGE_NUMBER)] = 1
) -> HTMLResponse:
    """全部版本，新的在前；附最近一次同步发布页的结果。"""
    try:
        listing = await get_context(request).releases.list_releases(user, page=page, size=ADMIN_PAGE_SIZE)
    except AdminForbiddenError as e:
        raise PermissionDeniedError(str(e)) from e
    values = {
        "nav": HubNavKey.ADMIN_RELEASES.value,
        "listing": listing.page,
        "results": listing.results,
        "settings": listing.settings,
        "last_sync": listing.last_sync,
    }
    return await render_page(request, "admin/releases.html", values)


@router.get(DETAIL_PATH, response_class=HTMLResponse)
async def release_detail_page(
    request: Request, user: Viewer, sequence: SequenceParam, notice: Annotated[ReleaseNotice | None, Query()] = None
) -> HTMLResponse:
    """一个版本的说明、灰度进度与可用的操作；查不到返回 404。"""
    try:
        detail = await get_context(request).releases.get_detail(user, sequence)
    except AdminTargetNotFoundError:
        return await not_found_page(request, RELEASE_NOT_FOUND_MESSAGE)
    except AdminForbiddenError as e:
        raise PermissionDeniedError(str(e)) from e
    values = {
        "nav": HubNavKey.ADMIN_RELEASES.value,
        "detail": detail,
        "release": detail.release,
        "plan": detail.plan,
        "limits": ROLLOUT_LIMITS,
        "notice": notice,
    }
    return await render_page(request, "admin/releases_detail.html", values)


@router.post(DETAIL_PATH + "/pause")
async def pause_release(request: Request, user: Pauser, sequence: SequenceParam, csrf: CsrfField) -> Response:
    """暂停推荐；不要求二次验证，出事时要能尽快按下。"""
    verify_csrf(request, csrf)
    result = await run_action(lambda: get_context(request).releases.pause(user, sequence, request))
    return await _finish(request, sequence, result, ReleaseNotice.PAUSED)


@router.post(DETAIL_PATH + "/approve")
async def approve_release(
    request: Request,
    user: Manager,
    sequence: SequenceParam,
    csrf: CsrfField,
    reauth_code: ReauthPasswordField = "",
    totp_code: TotpField = "",
) -> Response:
    """放行：开始分批推荐（二次验证）。"""
    verify_csrf(request, csrf)
    service = get_context(request).releases
    result = await run_sensitive_action(
        request, user, reauth_code, totp_code, lambda reauth: service.approve(user, sequence, reauth, request)
    )
    return await _finish(request, sequence, result, ReleaseNotice.APPROVED)


@router.post(DETAIL_PATH + "/resume")
async def resume_release(
    request: Request,
    user: Manager,
    sequence: SequenceParam,
    csrf: CsrfField,
    reauth_code: ReauthPasswordField = "",
    totp_code: TotpField = "",
) -> Response:
    """恢复推荐（二次验证）。"""
    verify_csrf(request, csrf)
    service = get_context(request).releases
    result = await run_sensitive_action(
        request, user, reauth_code, totp_code, lambda reauth: service.resume(user, sequence, reauth, request)
    )
    return await _finish(request, sequence, result, ReleaseNotice.RESUMED)


@router.post(DETAIL_PATH + "/withdraw")
async def withdraw_release(
    request: Request,
    user: Manager,
    sequence: SequenceParam,
    csrf: CsrfField,
    reauth_code: ReauthPasswordField = "",
    totp_code: TotpField = "",
) -> Response:
    """撤回，不能恢复（二次验证）。"""
    verify_csrf(request, csrf)
    service = get_context(request).releases
    result = await run_sensitive_action(
        request, user, reauth_code, totp_code, lambda reauth: service.withdraw(user, sequence, reauth, request)
    )
    return await _finish(request, sequence, result, ReleaseNotice.WITHDRAWN)
