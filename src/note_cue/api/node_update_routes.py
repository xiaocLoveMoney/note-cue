"""「系统更新」页 ``/admin/update``：只在节点模式挂载，只有 owner 能用，其余一律 404。只管本机。"""

import logging
from collections.abc import Awaitable, Callable
from enum import StrEnum
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from note_cue.api import admin_routes
from note_cue.api.deps import get_context
from note_cue.api.node_common import NodePageNotFoundError
from note_cue.api.render import CsrfField, redirect, render_page
from note_cue.api.security import (
    CurrentUser,
    LoginRequiredError,
    WindowRateLimiter,
    client_ip,
    current_user,
    require_login,
    verify_csrf,
)
from note_cue.consts.auth_consts import Permission
from note_cue.consts.node_update_consts import MAX_SEQUENCE, UPDATE_REQUEST_MAX_PER_HOUR, UpdatePolicy
from note_cue.consts.web_consts import AdminSection, NavKey
from note_cue.service.node_update_service import (
    RequestPendingError,
    RequestWriteError,
    UpdateNotOfferedError,
    UpdateRunningError,
)
from note_cue.service.user_admin_service import AdminForbiddenError, Reauth, ReauthFailedError

logger = logging.getLogger(__name__)

UPDATE_PATH = "/admin/update"

update_request_limiter = WindowRateLimiter(UPDATE_REQUEST_MAX_PER_HOUR)
"""三种请求合计，按账号计。"""


class UpdateNotice(StrEnum):
    """操作后的提示（经查询参数传递，取值走白名单），文案在模板里。"""

    CHECKING = "update_checking"
    APPROVED = "update_approved"
    POLICY_CHANGED = "update_policy_changed"
    NOT_OFFERED = "update_not_offered"
    RUNNING = "update_running"
    PENDING = "update_pending"
    WRITE_FAILED = "update_write_failed"
    LIMITED = "update_limited"
    REAUTH_FAILED = "reauth_failed"
    REAUTH_LOCKED = "reauth_locked"


async def require_update_owner(request: Request) -> CurrentUser:
    """依赖：已登录且有 ``system.update``。先看权限再走强制改口令、开二步验证的门，无权的人只会看到 404。

    Raises:
        LoginRequiredError: 未登录。
        NodePageNotFoundError: 已登录但不是 owner。
        GateRedirectError: owner 还没完成改口令或开启二步验证。
    """
    user = await current_user(request)
    if user is None:
        raise LoginRequiredError()
    if not user.can(Permission.SYSTEM_UPDATE):
        raise NodePageNotFoundError()
    return await require_login(request)


router = APIRouter()
UpdateUser = Annotated[CurrentUser, Depends(require_update_owner)]


def _back(notice: UpdateNotice) -> RedirectResponse:
    return redirect(f"{UPDATE_PATH}?notice={notice.value}")


async def _submit(
    request: Request,
    user: CurrentUser,
    action: Callable[[], Awaitable[None]],
    success: UpdateNotice,
    *,
    has_reauth: bool,
) -> RedirectResponse:
    """执行一个动作并跳回页面；要二次验证的，连续失败按操作者锁定，与其他管理动作共用计数。"""
    if not has_reauth:
        return _back(await _run_action(user, action, success))
    key = str(user.id)
    reauth_limiter = admin_routes.reauth_limiter
    async with reauth_limiter.exclusive(key):
        if reauth_limiter.is_locked(key):
            return _back(UpdateNotice.REAUTH_LOCKED)
        try:
            notice = await _run_action(user, action, success)
        except ReauthFailedError:
            reauth_limiter.record_failure(key)
            logger.warning("update reauth failed: actor=%s ip=%s", user.id, client_ip(request))
            return _back(UpdateNotice.REAUTH_FAILED)
        if notice == success:
            reauth_limiter.reset(key)
    return _back(notice)


async def _run_action(user: CurrentUser, action: Callable[[], Awaitable[None]], success: UpdateNotice) -> UpdateNotice:
    """执行动作，返回要显示的提示；二次验证失败由调用方处理。"""
    if not update_request_limiter.try_acquire(str(user.id)):
        return UpdateNotice.LIMITED
    try:
        await action()
    except AdminForbiddenError as e:
        raise NodePageNotFoundError() from e
    except UpdateNotOfferedError:
        return UpdateNotice.NOT_OFFERED
    except UpdateRunningError:
        return UpdateNotice.RUNNING
    except RequestPendingError:
        return UpdateNotice.PENDING
    except RequestWriteError:
        return UpdateNotice.WRITE_FAILED
    return success


@router.get(UPDATE_PATH, response_class=HTMLResponse)
async def update_page(
    request: Request, user: UpdateUser, notice: Annotated[UpdateNotice | None, Query()] = None
) -> HTMLResponse:
    """本机的版本、可用更新、更新方式与历史。状态文件有问题时照常显示，只给提示。"""
    context = get_context(request)
    try:
        view = await context.node_updates.get_view(user)
    except AdminForbiddenError as e:
        raise NodePageNotFoundError() from e
    values: dict[str, Any] = {
        "nav": NavKey.ADMIN,
        "section": AdminSection.UPDATE,
        "sections": admin_routes.visible_sections(context, user),
        "view": view,
        "status": view.status,
        "notice": notice,
    }
    return await render_page(request, "admin/update.html", values)


@router.post(UPDATE_PATH + "/check")
async def check_update(request: Request, user: UpdateUser, csrf: CsrfField) -> RedirectResponse:
    """立即检查。"""
    verify_csrf(request, csrf)
    service = get_context(request).node_updates
    return await _submit(request, user, lambda: service.request_check(user), UpdateNotice.CHECKING, has_reauth=False)


@router.post(UPDATE_PATH + "/approve")
async def approve_update(
    request: Request,
    user: UpdateUser,
    csrf: CsrfField,
    sequence: Annotated[int, Form(ge=1, le=MAX_SEQUENCE)],
    reauth_code: admin_routes.ReauthPasswordField = "",
    totp_code: admin_routes.TotpField = "",
) -> RedirectResponse:
    """同意安装页面上显示的那一版（二次验证）。"""
    verify_csrf(request, csrf)
    service = get_context(request).node_updates
    reauth = Reauth(reauth_code, totp_code.strip())
    return await _submit(
        request, user, lambda: service.approve(user, sequence, reauth, request), UpdateNotice.APPROVED, has_reauth=True
    )


@router.post(UPDATE_PATH + "/policy")
async def change_policy(
    request: Request,
    user: UpdateUser,
    csrf: CsrfField,
    policy: Annotated[UpdatePolicy, Form()],
    reauth_code: admin_routes.ReauthPasswordField = "",
    totp_code: admin_routes.TotpField = "",
) -> RedirectResponse:
    """切换更新方式；改成自动要二次验证。"""
    verify_csrf(request, csrf)
    service = get_context(request).node_updates
    has_reauth = policy == UpdatePolicy.AUTO
    reauth = Reauth(reauth_code, totp_code.strip()) if has_reauth else None
    return await _submit(
        request,
        user,
        lambda: service.set_policy(user, policy, reauth, request),
        UpdateNotice.POLICY_CHANGED,
        has_reauth=has_reauth,
    )
