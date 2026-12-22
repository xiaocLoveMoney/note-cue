"""管理动作的公共处理：把业务异常翻译成结果，二次验证连续失败时按操作者锁定。"""

from collections.abc import Awaitable, Callable
from enum import StrEnum

from fastapi import Request

from note_cue.api.security import (
    CurrentUser,
    LoginRateLimiter,
    PermissionDeniedError,
    ReauthLockedError,
    run_with_reauth,
)
from note_cue.service.user_admin_service import (
    AdminForbiddenError,
    AdminStateConflictError,
    AdminTargetNotFoundError,
    Reauth,
    ReauthFailedError,
)

reauth_limiter = LoginRateLimiter()
"""二次验证失败的计数，按操作者 id；管理后台所有页面共用这一份，换一个页面不能多得几次猜口令的机会。"""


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
    reauth = Reauth(password, totp_code.strip())
    try:
        return await run_with_reauth(
            reauth_limiter,
            request,
            user,
            lambda: run_action(lambda: action(reauth)),
            is_success=lambda result: result == ActionResult.DONE,
        )
    except ReauthLockedError:
        return ActionResult.REAUTH_LOCKED
    except ReauthFailedError:
        return ActionResult.REAUTH_FAILED
