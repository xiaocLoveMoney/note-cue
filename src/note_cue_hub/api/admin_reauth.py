"""管理动作的公共处理：把业务异常翻译成结果，二次验证连续失败时按操作者锁定。

锁定计数与用户管理共用 ``admin_user_routes.reauth_limiter``：换一个页面不能多得几次猜口令的机会。
"""

import logging
from collections.abc import Awaitable, Callable
from enum import StrEnum
from typing import Annotated

from fastapi import Form, Request

from note_cue.api.security import CurrentUser, PermissionDeniedError, client_ip
from note_cue.consts.auth_consts import MAX_PASSWORD_LENGTH, MAX_TOTP_CODE_LENGTH
from note_cue.service.user_admin_service import (
    AdminForbiddenError,
    AdminStateConflictError,
    AdminTargetNotFoundError,
    Reauth,
    ReauthFailedError,
)
from note_cue_hub.api import admin_user_routes

logger = logging.getLogger(__name__)

ReauthPasswordField = Annotated[str, Form(alias="current_password", max_length=MAX_PASSWORD_LENGTH)]
TotpField = Annotated[str, Form(max_length=MAX_TOTP_CODE_LENGTH)]


class ActionResult(StrEnum):
    """管理动作的结果。除 ``DONE`` 与 ``NOT_FOUND`` 外，取值同时是页面提示的名字。"""

    DONE = "done"
    NOT_FOUND = "not_found"
    STATE_CONFLICT = "state_conflict"
    REAUTH_FAILED = "reauth_failed"
    REAUTH_LOCKED = "reauth_locked"


async def run_action(action: Callable[[], Awaitable[None]]) -> ActionResult:
    """执行一个不要求二次验证的动作。

    Raises:
        PermissionDeniedError: 没有权限，或等级不够。
    """
    try:
        await action()
    except AdminTargetNotFoundError:
        return ActionResult.NOT_FOUND
    except AdminForbiddenError as e:
        raise PermissionDeniedError(str(e)) from e
    except AdminStateConflictError:
        return ActionResult.STATE_CONFLICT
    return ActionResult.DONE


async def run_sensitive_action(
    request: Request,
    user: CurrentUser,
    password: str,
    totp_code: str,
    action: Callable[[Reauth], Awaitable[None]],
) -> ActionResult:
    """执行一个要求二次验证的动作。

    Args:
        request: 当前请求。
        user: 操作者。
        password: 操作者填的当前口令。
        totp_code: 验证码或恢复码；没开二步验证时为空串。
        action: 接收二次验证内容的动作。

    Raises:
        PermissionDeniedError: 没有权限，或等级不够。
    """
    limiter = admin_user_routes.reauth_limiter
    key = str(user.id)
    async with limiter.exclusive(key):
        if limiter.is_locked(key):
            return ActionResult.REAUTH_LOCKED
        reauth = Reauth(password, totp_code.strip())
        try:
            result = await run_action(lambda: action(reauth))
        except ReauthFailedError:
            limiter.record_failure(key)
            logger.warning("admin reauth failed: actor=%s ip=%s", user.id, client_ip(request))
            return ActionResult.REAUTH_FAILED
        if result == ActionResult.DONE:
            limiter.reset(key)
        return result
