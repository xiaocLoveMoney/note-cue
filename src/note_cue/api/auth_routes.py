"""认证页面：登录（口令 + 可选的 TOTP）、登出、注册、邮箱验证、找回与重置口令。

频控（模块级实例，测试里可 monkeypatch）：登录失败按来源 IP 与按账号各锁一份；TOTP 校验失败按 IP 与按账号
各计一份；注册、找回按 IP 与按账号各有每小时上限。防账号枚举：登录失败统一提示「账号或口令错误」，
只有口令正确之后才提示待审核 / 已禁用；找回口令无论账号是否存在都显示同一句话，邮件在响应之后才发。
"""

from enum import StrEnum
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, Form, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from note_cue.api.security import (
    CurrentUserDep,
    LoginRateLimiter,
    WindowRateLimiter,
    client_key,
    current_user,
    require_login,
    start_session,
    verify_csrf,
)
from note_cue.api.web_common import (
    HTTP_BAD_REQUEST,
    HTTP_FORBIDDEN,
    HTTP_TOO_MANY_REQUESTS,
    HTTP_UNAUTHORIZED,
    CsrfField,
    redirect,
    render_page,
)
from note_cue.api.web_context import get_account_context
from note_cue.clock import now_millis
from note_cue.consts.auth_consts import (
    FORGOT_ACCOUNT_MAX_PER_HOUR,
    FORGOT_IP_MAX_PER_HOUR,
    MAX_EMAIL_LENGTH,
    MAX_IDENTIFIER_LENGTH,
    MAX_INVITE_NOTE_LENGTH,
    MAX_NICKNAME_LENGTH,
    MAX_PASSWORD_LENGTH,
    MAX_TOTP_CODE_LENGTH,
    MAX_USERNAME_LENGTH,
    PENDING_TOTP_TTL_SECONDS,
    REGISTER_ACCOUNT_MAX_PER_HOUR,
    REGISTER_IP_MAX_PER_HOUR,
    TOTP_ACCOUNT_MAX_PER_HOUR,
    TOTP_IP_MAX_PER_HOUR,
)
from note_cue.consts.time_consts import MILLIS_PER_SECOND
from note_cue.consts.web_consts import (
    LOGIN_ACCOUNT_GLOBAL_MAX_FAILURES,
    LOGIN_ACCOUNT_IP_KEY,
    LOGIN_PATH,
    REGISTER_PATH,
    SESSION_PENDING_TOTP_ACCOUNT_KEY,
    SESSION_PENDING_TOTP_AT_KEY,
    SESSION_PENDING_TOTP_KEY,
)
from note_cue.service.auth_service import (
    LoginResult,
    RegisterResult,
    RegistrationInput,
    new_plain_problem,
    validate_registration,
)

HOME_PATH = "/"
LOGIN_TOTP_PATH = "/login/totp"
MAX_TOKEN_FIELD_LENGTH = 128
"""邮件链接里令牌参数的粗上限；令牌由 ``AUTH_TOKEN_BYTES`` 字节编码而来，远短于此。"""
MAX_INVITE_FIELD_LENGTH = MAX_INVITE_NOTE_LENGTH
"""邀请码表单字段的粗上限；邀请码明文由 ``INVITE_CODE_BYTES`` 字节编码而来，远短于此。"""
PENDING_TOTP_TTL_MILLIS = PENDING_TOTP_TTL_SECONDS * MILLIS_PER_SECOND

LOGIN_INVALID_MESSAGE = "账号或口令错误"
LOGIN_LOCKED_MESSAGE = "失败次数过多，请稍后再试"
LOGIN_BLOCKED_MESSAGES: dict[LoginResult, str] = {
    LoginResult.PENDING: "账号正在等待管理员审核，通过后才能登录",
    LoginResult.DISABLED: "账号已被停用，请联系管理员",
    LoginResult.REJECTED: "注册申请未通过审核",
}
"""只有口令正确之后才会显示的状态提示。"""
TOTP_INVALID_MESSAGE = "验证码错误或已经用过"
REGISTER_LIMITED_MESSAGE = "提交太频繁，请一小时后再试"
REGISTER_RESULT_MESSAGES: dict[RegisterResult, str] = {
    RegisterResult.CLOSED: "暂未开放注册",
    RegisterResult.INVITE_INVALID: "邀请码无效、已过期或已用完",
    RegisterResult.IDENTITY_TAKEN: "用户名或邮箱已被占用",
}
FORGOT_DONE_MESSAGE = "如果这个账号存在且绑定了邮箱，我们已经发出一封重置口令的邮件，请在一小时内查收。"
FORGOT_LIMITED_MESSAGE = "提交太频繁，请一小时后再试"
RESET_INVALID_MESSAGE = "链接无效或已过期，请重新申请找回口令"
ERROR_FIELD_KEYWORDS: tuple[tuple[str, str], ...] = (
    ("邀请码", "invite_code"),
    ("开通码", "setup_code"),
    ("用户名只能", "username"),
    ("邮箱格式", "email"),
    ("昵称", "nickname"),
    ("不一致", "password_confirm"),
    ("口令至少", "password"),
    ("口令最长", "password"),
)
"""校验说明里的字眼 → 该写在哪个输入框旁边。Service 只返回说明文字，不知道页面上的输入框名。"""
FORGOT_PAGE_PATH = "/forgot-password"
"""找回口令页；重置链接无效时提示页上给出它的链接。"""


class LoginNotice(StrEnum):
    """登录页顶部的提示（经查询参数传递，取值走白名单）。"""

    RESET_DONE = "reset"
    """重置口令成功。"""
    ACCOUNT_DELETED = "deleted"
    """自助注销成功。"""


class NoticeKind(StrEnum):
    """``auth/notice.html`` 的提示样式。"""

    SUCCESS = "success"
    WARNING = "warning"
    DESTRUCTIVE = "destructive"


def error_field_of(message: str) -> str | None:
    """这句说明属于哪个输入框；认不出来返回 None，页面就把它放在表单顶部。"""
    return next((name for keyword, name in ERROR_FIELD_KEYWORDS if keyword in message), None)


router = APIRouter()
protected = APIRouter(dependencies=[Depends(require_login)])

login_limiter = LoginRateLimiter()
"""登录失败按来源 IP 计。"""
login_account_limiter = LoginRateLimiter()
"""登录失败按「账号 + 来源 IP」计：别人从自己的来源猜错，只锁他那个来源，不锁账号本人。"""
login_account_global_limiter = LoginRateLimiter(max_failures=LOGIN_ACCOUNT_GLOBAL_MAX_FAILURES)
"""登录失败按账号计（不分来源），阈值远高于单来源，挡分布式猜口令。"""
totp_ip_limiter = WindowRateLimiter(TOTP_IP_MAX_PER_HOUR)
"""TOTP 校验失败按来源 IP 计（登录第二步与开启 TOTP 共用）。"""
totp_account_limiter = WindowRateLimiter(TOTP_ACCOUNT_MAX_PER_HOUR)
"""TOTP 校验失败按用户 id 计。"""
register_ip_limiter = WindowRateLimiter(REGISTER_IP_MAX_PER_HOUR)
register_account_limiter = WindowRateLimiter(REGISTER_ACCOUNT_MAX_PER_HOUR)
"""注册按邮箱（转小写）计。"""
forgot_ip_limiter = WindowRateLimiter(FORGOT_IP_MAX_PER_HOUR)
forgot_account_limiter = WindowRateLimiter(FORGOT_ACCOUNT_MAX_PER_HOUR)
"""找回按登录标识（转小写）计。"""

IdentifierField = Annotated[str, Form(max_length=MAX_IDENTIFIER_LENGTH)]
PlainField = Annotated[str, Form(alias="password", max_length=MAX_PASSWORD_LENGTH)]
ConfirmField = Annotated[str, Form(alias="password_confirm", max_length=MAX_PASSWORD_LENGTH)]
CodeField = Annotated[str, Form(max_length=MAX_TOTP_CODE_LENGTH)]
TokenQuery = Annotated[str, Query(max_length=MAX_TOKEN_FIELD_LENGTH)]


def _account_key(identifier: str) -> str:
    return identifier.strip().lower()


def is_totp_locked(ip: str, user_id: int) -> bool:
    """TOTP 校验是否因失败过多被暂停（按 IP 或按账号任一达到上限）。"""
    return totp_ip_limiter.is_limited(ip) or totp_account_limiter.is_limited(str(user_id))


def record_totp_failure(ip: str, user_id: int) -> None:
    """记一次 TOTP 校验失败（按 IP 与按账号各一份）。"""
    totp_ip_limiter.try_acquire(ip)
    totp_account_limiter.try_acquire(str(user_id))


def _pending_totp_user(request: Request) -> tuple[int, str] | None:
    """会话里等待验证码的用户 id 与 ``account_key``；没有或已超时返回 None（超时的顺手清掉）。"""
    user_id = request.session.get(SESSION_PENDING_TOTP_KEY)
    account_key = request.session.get(SESSION_PENDING_TOTP_ACCOUNT_KEY)
    started = request.session.get(SESSION_PENDING_TOTP_AT_KEY)
    is_valid = (
        isinstance(user_id, int)
        and not isinstance(user_id, bool)
        and isinstance(account_key, str)
        and isinstance(started, int)
        and 0 <= now_millis() - started < PENDING_TOTP_TTL_MILLIS
    )
    if not is_valid:
        _clear_pending_totp(request)
        return None
    return user_id, account_key


def _clear_pending_totp(request: Request) -> None:
    for key in (SESSION_PENDING_TOTP_KEY, SESSION_PENDING_TOTP_ACCOUNT_KEY, SESSION_PENDING_TOTP_AT_KEY):
        request.session.pop(key, None)


async def _render_notice(
    request: Request, title: str, message: str, kind: NoticeKind, status_code: int = 200, *, retry_href: str = ""
) -> HTMLResponse:
    values = {"title": title, "message": message, "kind": kind.value, "retry_href": retry_href}
    return await render_page(request, "auth/notice.html", values, status_code)


# ---------- 登录 ----------


@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request, notice: LoginNotice | None = None) -> Response:
    """登录页；已登录时直接进首页。"""
    if await current_user(request) is not None:
        return redirect(HOME_PATH)
    is_open = await get_account_context(request).auth.is_registration_open()
    return await render_page(request, "login.html", {"notice": notice, "is_registration_open": is_open})


async def _login_error(request: Request, message: str, status_code: int, identifier: str = "") -> HTMLResponse:
    is_open = await get_account_context(request).auth.is_registration_open()
    values = {"error": message, "identifier": identifier, "is_registration_open": is_open}
    return await render_page(request, "login.html", values, status_code)


@router.post("/login", response_class=HTMLResponse)
async def login(request: Request, csrf: CsrfField, identifier: IdentifierField, plain: PlainField) -> Response:
    """用户名或邮箱 + 口令登录。开了 TOTP 的转到验证码页。

    锁定：同一来源 IP、同一账号在同一来源上连续失败过多会被暂时锁定；同一账号不分来源另有一个高得多的阈值。
    所以别人从自己的来源反复猜错，只锁住他那个来源，账号本人照常能登录。
    """
    verify_csrf(request, csrf)
    ip = client_key(request)
    auth = get_account_context(request).auth
    account_key = await auth.login_lock_key(identifier)
    account_ip_key = LOGIN_ACCOUNT_IP_KEY.format(account=account_key, ip=ip)
    is_locked = login_limiter.is_locked(ip) or login_account_limiter.is_locked(account_ip_key)
    if is_locked or login_account_global_limiter.is_locked(account_key):
        return await _login_error(request, LOGIN_LOCKED_MESSAGE, HTTP_TOO_MANY_REQUESTS, identifier)
    outcome = await auth.authenticate(identifier, plain, request)
    if outcome.result == LoginResult.INVALID or outcome.user is None:
        login_limiter.record_failure(ip)
        login_account_limiter.record_failure(account_ip_key)
        login_account_global_limiter.record_failure(account_key)
        return await _login_error(request, LOGIN_INVALID_MESSAGE, HTTP_UNAUTHORIZED, identifier)
    login_limiter.reset(ip)
    login_account_limiter.reset(account_ip_key)
    login_account_global_limiter.reset(account_key)
    blocked_message = LOGIN_BLOCKED_MESSAGES.get(outcome.result)
    if blocked_message is not None:
        return await _login_error(request, blocked_message, HTTP_FORBIDDEN, identifier)
    if outcome.result == LoginResult.TOTP_REQUIRED:
        request.session.clear()
        request.session[SESSION_PENDING_TOTP_KEY] = outcome.user.id
        request.session[SESSION_PENDING_TOTP_ACCOUNT_KEY] = outcome.user.account_key
        request.session[SESSION_PENDING_TOTP_AT_KEY] = now_millis()
        return redirect(LOGIN_TOTP_PATH)
    start_session(request, outcome.user)
    return redirect(HOME_PATH)


@router.get("/login/totp", response_class=HTMLResponse)
async def login_totp_page(request: Request) -> Response:
    """登录第二步：输入验证码或恢复码。会话里没有待验证标记（或已超时）时回到登录页。"""
    if _pending_totp_user(request) is None:
        return redirect(LOGIN_PATH)
    return await render_page(request, "auth/totp.html")


@router.post("/login/totp", response_class=HTMLResponse)
async def login_totp(request: Request, csrf: CsrfField, code: CodeField) -> Response:
    """校验验证码或恢复码；通过后正式登录。同一验证码不能重复使用，失败次数按 IP 与按账号各有上限。"""
    verify_csrf(request, csrf)
    pending = _pending_totp_user(request)
    if pending is None:
        return redirect(LOGIN_PATH)
    user_id, account_key = pending
    if not await get_account_context(request).auth.is_same_account(user_id, account_key):
        # 口令那一步不是在这个应用里、为这个账号做的
        _clear_pending_totp(request)
        return redirect(LOGIN_PATH)
    ip = client_key(request)
    if is_totp_locked(ip, user_id):
        values = {"error": LOGIN_LOCKED_MESSAGE}
        return await render_page(request, "auth/totp.html", values, HTTP_TOO_MANY_REQUESTS)
    user = await get_account_context(request).auth.verify_login_totp(user_id, code, request)
    if user is None:
        record_totp_failure(ip, user_id)
        return await render_page(request, "auth/totp.html", {"error": TOTP_INVALID_MESSAGE}, HTTP_UNAUTHORIZED)
    start_session(request, user)
    return redirect(HOME_PATH)


@protected.post("/logout")
async def logout(request: Request, csrf: CsrfField, user: CurrentUserDep) -> RedirectResponse:
    """退出登录：当前用户的会话版本号加一，登出前复制走的 Cookie 也一并失效（所有设备都需要重新登录）。"""
    verify_csrf(request, csrf)
    await get_account_context(request).auth.logout(user, request)
    request.session.clear()
    return redirect(LOGIN_PATH)


# ---------- 注册与邮箱验证 ----------


@router.get(REGISTER_PATH, response_class=HTMLResponse)
async def register_page(request: Request) -> Response:
    """注册页（邀请码必填，注册后等待审核）；已登录时直接进首页。"""
    if await current_user(request) is not None:
        return redirect(HOME_PATH)
    is_open = await get_account_context(request).auth.is_registration_open()
    return await render_page(request, "auth/register.html", {"is_registration_open": is_open, "form": {}})


@router.post(REGISTER_PATH, response_class=HTMLResponse)
async def register(
    request: Request,
    background: BackgroundTasks,
    csrf: CsrfField,
    invite_code: Annotated[str, Form(max_length=MAX_INVITE_FIELD_LENGTH)],
    username: Annotated[str, Form(max_length=MAX_USERNAME_LENGTH)],
    email: Annotated[str, Form(max_length=MAX_EMAIL_LENGTH)],
    plain: PlainField,
    confirm: ConfirmField,
    nickname: Annotated[str, Form(max_length=MAX_NICKNAME_LENGTH)] = "",
) -> Response:
    """提交注册：校验格式与频控后消耗邀请码、建待审核账号；配了系统 SMTP 时在响应之后发验证邮件。"""
    verify_csrf(request, csrf)
    auth = get_account_context(request).auth
    form = RegistrationInput(
        invite_code=invite_code.strip(),
        username=username.strip().lower(),
        email=email.strip().lower(),
        nickname=nickname.strip(),
        plain=plain,
    )
    echo = {"invite_code": form.invite_code, "username": form.username, "email": form.email, "nickname": form.nickname}

    async def failed(message: str, status_code: int) -> HTMLResponse:
        is_open = await auth.is_registration_open()
        values = {
            "error": message,
            "error_field": error_field_of(message),
            "form": echo,
            "is_registration_open": is_open,
        }
        return await render_page(request, "auth/register.html", values, status_code)

    if not register_ip_limiter.try_acquire(client_key(request)):
        return await failed(REGISTER_LIMITED_MESSAGE, HTTP_TOO_MANY_REQUESTS)
    problem = validate_registration(form, confirm)
    if problem:
        return await failed(problem, HTTP_BAD_REQUEST)
    if not register_account_limiter.try_acquire(form.email):
        return await failed(REGISTER_LIMITED_MESSAGE, HTTP_TOO_MANY_REQUESTS)
    outcome = await auth.register(form, request)
    if outcome.result != RegisterResult.CREATED:
        return await failed(REGISTER_RESULT_MESSAGES[outcome.result], HTTP_BAD_REQUEST)
    if outcome.mail is not None:
        background.add_task(auth.deliver, outcome.mail)
    mail_hint = "我们已向你的邮箱发送了验证邮件。" if outcome.mail is not None else ""
    message = f"注册申请已提交，管理员审核通过后就可以登录。{mail_hint}"
    return await _render_notice(request, "注册成功", message, NoticeKind.SUCCESS)


@router.get("/verify-email", response_class=HTMLResponse)
async def verify_email(request: Request, token: TokenQuery = "") -> HTMLResponse:
    """邮件里的验证链接：令牌一次性，48 小时内有效。"""
    if await get_account_context(request).auth.verify_email(token, request):
        return await _render_notice(request, "邮箱已验证", "感谢确认，你的邮箱已验证。", NoticeKind.SUCCESS)
    return await _render_notice(
        request,
        "链接无效",
        "验证链接无效、已用过或已过期，可以登录后在账号页重新发送。",
        NoticeKind.DESTRUCTIVE,
        HTTP_BAD_REQUEST,
    )


# ---------- 找回与重置口令 ----------


@router.get("/forgot-password", response_class=HTMLResponse)
async def forgot_page(request: Request) -> HTMLResponse:
    """找回口令页；没配系统 SMTP 时提示联系管理员重置。"""
    is_available = await get_account_context(request).auth.is_mail_available()
    return await render_page(request, "auth/forgot.html", {"is_available": is_available})


@router.post("/forgot-password", response_class=HTMLResponse)
async def forgot(
    request: Request, background: BackgroundTasks, csrf: CsrfField, identifier: IdentifierField
) -> HTMLResponse:
    """申请找回：无论账号是否存在都显示同一句话。查账号、发令牌、写审计、发信全部放在响应之后的后台任务里，
    响应耗时与账号是否存在无关。"""
    verify_csrf(request, csrf)
    auth = get_account_context(request).auth
    is_available = await auth.is_mail_available()
    if not forgot_ip_limiter.try_acquire(client_key(request)):
        values = {"is_available": is_available, "error": FORGOT_LIMITED_MESSAGE, "identifier": identifier}
        return await render_page(request, "auth/forgot.html", values, HTTP_TOO_MANY_REQUESTS)
    # 按账号的上限用满时同样显示「已发送」，不泄露账号是否存在
    if is_available and forgot_account_limiter.try_acquire(_account_key(identifier)):
        background.add_task(auth.request_and_deliver_reset, identifier, request)
    return await render_page(request, "auth/forgot.html", {"is_available": is_available, "done": FORGOT_DONE_MESSAGE})


@router.get("/reset-password", response_class=HTMLResponse)
async def reset_page(request: Request, token: TokenQuery = "") -> HTMLResponse:
    """重置口令页（自助找回邮件或管理员生成的链接）；令牌无效时提示重新申请。"""
    if not await get_account_context(request).auth.is_reset_token_valid(token):
        return await _render_notice(
            request,
            "链接无效",
            RESET_INVALID_MESSAGE,
            NoticeKind.DESTRUCTIVE,
            HTTP_BAD_REQUEST,
            retry_href=FORGOT_PAGE_PATH,
        )
    return await render_page(request, "auth/reset.html", {"token": token})


@router.post("/reset-password", response_class=HTMLResponse)
async def reset(
    request: Request,
    csrf: CsrfField,
    token: Annotated[str, Form(max_length=MAX_TOKEN_FIELD_LENGTH)],
    plain: PlainField,
    confirm: ConfirmField,
) -> Response:
    """设置新口令：令牌一次性；成功后该账号所有设备下线，回到登录页。"""
    verify_csrf(request, csrf)
    problem = new_plain_problem(plain, confirm)
    if problem:
        values = {"token": token, "error": problem, "error_field": error_field_of(problem)}
        return await render_page(request, "auth/reset.html", values, HTTP_BAD_REQUEST)
    if not await get_account_context(request).auth.reset_password(token, plain, request):
        return await _render_notice(
            request,
            "链接无效",
            RESET_INVALID_MESSAGE,
            NoticeKind.DESTRUCTIVE,
            HTTP_BAD_REQUEST,
            retry_href=FORGOT_PAGE_PATH,
        )
    request.session.clear()
    return redirect(f"{LOGIN_PATH}?notice={LoginNotice.RESET_DONE.value}")


router.include_router(protected)
