"""首次建管理员页 ``/setup``：只在节点模式挂载，且只在 owner 还没有口令时可用，其余情况 404。"""

import logging
from typing import Annotated

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, Response

from note_cue.api.auth_routes import error_field_of
from note_cue.api.deps import get_context
from note_cue.api.node_common import NodePageNotFoundError
from note_cue.api.render import (
    HTTP_BAD_REQUEST,
    HTTP_TOO_MANY_REQUESTS,
    HTTP_UNAUTHORIZED,
    CsrfField,
    redirect,
    render_page,
)
from note_cue.api.security import LoginRateLimiter, client_ip, client_key, start_session, verify_csrf
from note_cue.consts.auth_consts import MAX_EMAIL_LENGTH, MAX_PASSWORD_LENGTH, MAX_USERNAME_LENGTH, MIN_PASSWORD_LENGTH
from note_cue.consts.node_update_consts import (
    MAX_SETUP_CODE_LENGTH,
    SETUP_CODE_LOCK_MINUTES,
    SETUP_CODE_MAX_FAILURES,
)
from note_cue.consts.time_consts import MILLIS_PER_MINUTE, MILLIS_PER_SECOND
from note_cue.consts.web_consts import ACCOUNT_TOTP_PATH
from note_cue.service.node_setup_service import OwnerInput, SetupResult, validate_owner_input

logger = logging.getLogger(__name__)

SETUP_PATH = "/setup"
CODE_INVALID_MESSAGE = "开通码不对，请核对终端里显示的那一串"
LOCKED_MESSAGE = f"开通码错误次数过多，请 {SETUP_CODE_LOCK_MINUTES} 分钟后再试"
IDENTITY_TAKEN_MESSAGE = "用户名或邮箱已被占用"

SETUP_CODE_LOCK_SECONDS = SETUP_CODE_LOCK_MINUTES * MILLIS_PER_MINUTE // MILLIS_PER_SECOND

setup_code_limiter = LoginRateLimiter(max_failures=SETUP_CODE_MAX_FAILURES, lock_seconds=SETUP_CODE_LOCK_SECONDS)
"""猜错开通码按来源计。"""


async def require_setup_available(request: Request) -> None:
    """依赖：首次建管理员现在能用。

    Raises:
        NodePageNotFoundError: 不能用。
        DAOError: 读库失败。
    """
    if not await get_context(request).node_setup.is_available():
        raise NodePageNotFoundError()


router = APIRouter(dependencies=[Depends(require_setup_available)])


async def _render(
    request: Request, status_code: int = 200, *, error: str = "", username: str = "", email: str = ""
) -> HTMLResponse:
    values = {
        "error": error,
        "error_field": error_field_of(error),
        "username": username,
        "email": email,
        "max_code_length": MAX_SETUP_CODE_LENGTH,
        "min_password_length": MIN_PASSWORD_LENGTH,
    }
    return await render_page(request, "auth/setup.html", values, status_code)


@router.get(SETUP_PATH, response_class=HTMLResponse)
async def setup_page(request: Request) -> HTMLResponse:
    """填开通码、用户名、邮箱与口令的页面。"""
    return await _render(request)


@router.post(SETUP_PATH, response_class=HTMLResponse)
async def setup(
    request: Request,
    csrf: CsrfField,
    code: Annotated[str, Form(alias="setup_code", max_length=MAX_SETUP_CODE_LENGTH)],
    username: Annotated[str, Form(max_length=MAX_USERNAME_LENGTH)],
    email: Annotated[str, Form(max_length=MAX_EMAIL_LENGTH)],
    plain: Annotated[str, Form(alias="password", max_length=MAX_PASSWORD_LENGTH)],
    confirm: Annotated[str, Form(alias="password_confirm", max_length=MAX_PASSWORD_LENGTH)],
) -> Response:
    """先核对开通码再看其余内容。成功后直接登录，去开启二步验证。"""
    verify_csrf(request, csrf)
    service = get_context(request).node_setup
    form = OwnerInput(username=username.strip().lower(), email=email.strip().lower(), plain=plain)
    echo = {"username": form.username, "email": form.email}
    source = client_key(request)
    # 查锁定、核对、计数之间没有 await：并发提交不能多猜
    if setup_code_limiter.is_locked(source):
        return await _render(request, HTTP_TOO_MANY_REQUESTS, error=LOCKED_MESSAGE, **echo)
    if not service.is_code_valid(code.strip()):
        setup_code_limiter.record_failure(source)
        logger.warning("setup code rejected, ip=%s", client_ip(request))
        return await _render(request, HTTP_UNAUTHORIZED, error=CODE_INVALID_MESSAGE, **echo)
    setup_code_limiter.reset(source)
    problem = validate_owner_input(form, confirm)
    if problem:
        return await _render(request, HTTP_BAD_REQUEST, error=problem, **echo)
    outcome = await service.create_owner(form, request)
    if outcome.result == SetupResult.IDENTITY_TAKEN:
        return await _render(request, HTTP_BAD_REQUEST, error=IDENTITY_TAKEN_MESSAGE, **echo)
    if outcome.owner is None:
        raise NodePageNotFoundError()
    start_session(request, outcome.owner)
    return redirect(ACCOUNT_TOTP_PATH)
