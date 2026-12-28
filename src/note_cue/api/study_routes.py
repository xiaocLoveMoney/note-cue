"""作业监督页：学习通、U校园的作业一览，以及绑定、重新登录、手动同步与解绑。

``/study/{platform}`` 是监督页，没绑定时直接显示绑定表单；``/study/{platform}/account`` 是账号页。
页面只读库与内存里的状态，访问平台都在 ``StudyAccountService`` 与 ``StudySyncService`` 里。
平台返回的错误原文不展示，按错误类型写固定文案。
"""

from collections.abc import Mapping
from typing import Annotated, Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from note_cue.api.deps import get_context
from note_cue.api.render import (
    HTTP_NOT_FOUND,
    HTTP_TOO_MANY_REQUESTS,
    HTTP_UNPROCESSABLE_ENTITY,
    CsrfField,
    redirect,
    render_page,
)
from note_cue.api.security import CooldownLimiter, CurrentUserDep, WindowRateLimiter, require_login, verify_csrf
from note_cue.clock import now_millis
from note_cue.consts.study_consts import (
    BIND_MAX_PER_WINDOW,
    BIND_WINDOW_SECONDS,
    BLOCKED_ACCOUNT_STATES,
    MANUAL_SYNC_COOLDOWN_SECONDS,
    MAX_COURSE_KEY_LENGTH,
    MAX_STUDY_ACCOUNT_LENGTH,
    MAX_STUDY_PASSWORD_LENGTH,
    PLATFORM_VIEWS,
    QR_POLL_SECONDS,
    QR_START_COOLDOWN_SECONDS,
    SYNC_INTERVAL_MINUTES,
    QrLoginState,
    StudyPlatform,
    StudyTaskFilter,
    StudyView,
)
from note_cue.consts.study_page_consts import (
    ACCOUNT_INVALID_MESSAGE,
    ACCOUNT_REQUIRED_MESSAGE,
    BIND_LIMITED_MESSAGE,
    CAPTCHA_MESSAGE,
    CONSENT_REQUIRED_MESSAGE,
    MISMATCH_MESSAGE,
    NO_STORE_HEADERS,
    PAGE_CHANGED_MESSAGE,
    PASSWORD_REQUIRED_MESSAGE,
    PASSWORD_TOO_LONG_MESSAGE,
    PLATFORM_HOME_URLS,
    QR_MEDIA_TYPES,
    QR_PLATFORM,
    REJECTED_MESSAGE,
    STATUS_POLL_SECONDS,
    STUDY_ACCOUNT_SUFFIX,
    STUDY_COURSE_PARAM,
    STUDY_NAV_KEYS,
    STUDY_NOTICE_PARAM,
    STUDY_PATHS,
    STUDY_PREFIX,
    STUDY_STATUS_PARAM,
    UNREACHABLE_MESSAGE,
    StudyNotice,
)
from note_cue.consts.time_consts import MILLIS_PER_MINUTE, MILLIS_PER_SECOND
from note_cue.consts.web_consts import CHECKBOX_ON
from note_cue.labels import STUDY_PLATFORM_LABELS
from note_cue.manager.study.types import (
    CaptchaRequiredError,
    CredentialRejectedError,
    PageChangedError,
    StudyCredential,
    StudyError,
)
from note_cue.service.study_account_service import StudyAccountMismatchError, StudyBindingCancelledError, StudyQr
from note_cue.service.study_views import StudyAccountView

router = APIRouter(prefix=STUDY_PREFIX, dependencies=[Depends(require_login)])

PAGE_TEMPLATE = "study/page.html"
ACCOUNT_TEMPLATE = "study/account.html"
QR_PATH = f"/{QR_PLATFORM.value}/qr"
BIND_WINDOW_MINUTES = BIND_WINDOW_SECONDS * MILLIS_PER_SECOND // MILLIS_PER_MINUTE
ACTIVE_QR_STATES = frozenset({QrLoginState.WAITING, QrLoginState.SCANNED})
"""二维码还能用、要继续查进展的状态。"""
ERROR_MESSAGES: dict[type[StudyError], str] = {
    CredentialRejectedError: REJECTED_MESSAGE,
    CaptchaRequiredError: CAPTCHA_MESSAGE,
    PageChangedError: PAGE_CHANGED_MESSAGE,
}
"""登录失败的说明，子类同样适用；不在表里的按连不上处理。"""

bind_limiter = WindowRateLimiter(BIND_MAX_PER_WINDOW, BIND_WINDOW_SECONDS)
"""提交账号密码，按用户计数、两个平台合计；没填对格式的不计。"""
qr_limiter = CooldownLimiter(QR_START_COOLDOWN_SECONDS)
"""取二维码，按用户冷却。"""
sync_limiter = CooldownLimiter(MANUAL_SYNC_COOLDOWN_SECONDS)
"""立即同步，按用户的每个平台冷却。"""

BindText = Annotated[str, Form()]
"""绑定表单的一栏。不在这里限长：不合格时要在对应栏说明并保留账号；请求体总大小另有上限。"""


def _describe_login_error(error: StudyError) -> str:
    """登录失败的说明模板，平台名由调用方填。"""
    return next((text for kind, text in ERROR_MESSAGES.items() if isinstance(error, kind)), UNREACHABLE_MESSAGE)


def _parse_platform(platform: str) -> StudyPlatform:
    """路径里的平台；不认识的一律 404。"""
    try:
        return StudyPlatform(platform)
    except ValueError as e:
        raise HTTPException(HTTP_NOT_FOUND) from e


PlatformDep = Annotated[StudyPlatform, Depends(_parse_platform)]
CourseQuery = Annotated[str, Query(alias=STUDY_COURSE_PARAM, max_length=MAX_COURSE_KEY_LENGTH)]
NoticeQuery = Annotated[StudyNotice | None, Query(alias=STUDY_NOTICE_PARAM)]
StatusField = Annotated[StudyTaskFilter, Form(alias=STUDY_STATUS_PARAM)]
CourseField = Annotated[str, Form(alias=STUDY_COURSE_PARAM, max_length=MAX_COURSE_KEY_LENGTH)]


def study_url(
    platform: StudyPlatform,
    status: StudyTaskFilter = StudyTaskFilter.OPEN,
    course: str | None = None,
    notice: StudyNotice | None = None,
) -> str:
    """监督页的地址；与缺省值相同的参数不写进去。"""
    query: dict[str, str] = {}
    if status != StudyTaskFilter.OPEN:
        query[STUDY_STATUS_PARAM] = status.value
    if course:
        query[STUDY_COURSE_PARAM] = course
    if notice is not None:
        query[STUDY_NOTICE_PARAM] = notice.value
    path = STUDY_PATHS[platform]
    return f"{path}?{urlencode(query)}" if query else path


def account_url(platform: StudyPlatform, notice: StudyNotice | None = None) -> str:
    """账号页的地址。"""
    path = f"{STUDY_PATHS[platform]}{STUDY_ACCOUNT_SUFFIX}"
    return path if notice is None else f"{path}?{urlencode({STUDY_NOTICE_PARAM: notice.value})}"


def _shared_values(platform: StudyPlatform, account: StudyAccountView, notice: StudyNotice | None) -> dict[str, Any]:
    """监督页与账号页共用的模板变量。"""
    return {
        "nav": STUDY_NAV_KEYS[platform],
        "platform": platform,
        "account": account,
        "notice": notice,
        "is_blocked": account.state in BLOCKED_ACCOUNT_STATES,
        "study_path": STUDY_PATHS[platform],
        "account_path": account_url(platform),
        "platform_home_url": PLATFORM_HOME_URLS[platform],
        "status_poll_seconds": STATUS_POLL_SECONDS,
    }


async def _render_account(
    request: Request,
    user_id: int,
    platform: StudyPlatform,
    account: StudyAccountView,
    *,
    notice: StudyNotice | None = None,
    status_code: int = 200,
    submitted_account: str = "",
    errors: Mapping[str, str] | None = None,
    form_error: str = "",
) -> HTMLResponse:
    """渲染绑定页（没绑定）或账号页（已绑定）。

    Args:
        submitted_account: 出错重显时保留的账号；密码不回填。
        errors: 出错的栏（输入框名 → 说明）。
        form_error: 登录失败、太频繁等不属于某一栏的错误。
    """
    qr = get_context(request).study_accounts.get_qr(user_id) if platform == QR_PLATFORM else None
    is_qr_active = qr is not None and qr.state in ACTIVE_QR_STATES
    values = {
        **_shared_values(platform, account, notice),
        "has_qr_login": platform == QR_PLATFORM,
        "qr": qr,
        "is_qr_active": is_qr_active,
        "qr_seconds_left": max(0, (qr.expires_at - now_millis()) // MILLIS_PER_SECOND) if is_qr_active else 0,
        "qr_poll_seconds": QR_POLL_SECONDS,
        # 出错重显时当前地址是 /bind，不能拿它刷新
        "page_path": account_url(platform) if account.is_bound else STUDY_PATHS[platform],
        "submitted_account": submitted_account,
        "errors": errors or {},
        "form_error": form_error,
        "max_account_length": MAX_STUDY_ACCOUNT_LENGTH,
        "max_password_length": MAX_STUDY_PASSWORD_LENGTH,
        "sync_interval_minutes": SYNC_INTERVAL_MINUTES,
    }
    return await render_page(request, ACCOUNT_TEMPLATE, values, status_code)


@router.get("/{platform}", response_class=HTMLResponse)
async def study_page(
    request: Request,
    user: CurrentUserDep,
    platform: PlatformDep,
    status: Annotated[StudyTaskFilter, Query(alias=STUDY_STATUS_PARAM)] = StudyTaskFilter.OPEN,
    course: CourseQuery = "",
    notice: NoticeQuery = None,
) -> HTMLResponse:
    """监督页；没绑定时是绑定表单。课程不存在按空结果显示。"""
    context = get_context(request)
    view = await context.user_settings.get_study_view(user.id, platform)
    page = await context.study_pages.load(user.id, platform, status=status, view=view, course_key=course or None)
    if not page.account.is_bound:
        return await _render_account(request, user.id, platform, page.account, notice=notice)
    values = {
        **_shared_values(platform, page.account, notice),
        "page": page,
        "filters": list(StudyTaskFilter),
        "views": PLATFORM_VIEWS[platform],
        "filter_url": lambda value: study_url(platform, value, page.course_key),
        "all_courses_url": study_url(platform, status),
        "page_path": study_url(platform, status, page.course_key),
    }
    return await render_page(request, PAGE_TEMPLATE, values)


@router.get("/{platform}/account", response_class=HTMLResponse)
async def account_page(
    request: Request, user: CurrentUserDep, platform: PlatformDep, notice: NoticeQuery = None
) -> HTMLResponse:
    """账号页：看绑定的是哪个账号，重新登录或解绑；没绑定时是绑定表单。"""
    account = await get_context(request).study_accounts.get_account_view(user.id, platform)
    return await _render_account(request, user.id, platform, account, notice=notice)


@router.get("/{platform}/status")
async def study_status(request: Request, user: CurrentUserDep, platform: PlatformDep) -> JSONResponse:
    """账号状态与是否正在同步，页面轮询用；不含账号。"""
    account = await get_context(request).study_accounts.get_account_view(user.id, platform)
    return JSONResponse(
        {
            "state": account.state.value,
            "is_running": account.is_running,
            "last_success_at": account.last_success_at,
        },
        headers=NO_STORE_HEADERS,
    )


@router.post("/{platform}/view")
async def set_view(
    request: Request,
    user: CurrentUserDep,
    platform: PlatformDep,
    csrf: CsrfField,
    view: Annotated[StudyView, Form()],
    status: StatusField = StudyTaskFilter.OPEN,
    course: CourseField = "",
) -> RedirectResponse:
    """记住这个平台用哪种布局，回到原来的筛选。平台没有这种布局时 422。"""
    verify_csrf(request, csrf)
    if view not in PLATFORM_VIEWS[platform]:
        # 与取值不认识时一样处理：422 友好错误页
        raise RequestValidationError([])
    await get_context(request).user_settings.set_study_view(user.id, platform, view)
    return redirect(study_url(platform, status, course))


@router.post("/{platform}/sync")
async def start_sync(
    request: Request,
    user: CurrentUserDep,
    platform: PlatformDep,
    csrf: CsrfField,
    status: StatusField = StudyTaskFilter.OPEN,
    course: CourseField = "",
) -> RedirectResponse:
    """在后台同步一次，马上返回。要先重新登录的账号不同步，提示去处理。"""
    verify_csrf(request, csrf)
    context = get_context(request)
    account = await context.study_accounts.get_account_view(user.id, platform)
    if not account.is_bound:
        return redirect(study_url(platform))

    def back(notice: StudyNotice) -> RedirectResponse:
        return redirect(study_url(platform, status, course, notice))

    if account.state in BLOCKED_ACCOUNT_STATES:
        return back(StudyNotice.SYNC_BLOCKED)
    if account.is_running:
        return back(StudyNotice.SYNC_RUNNING)
    if not sync_limiter.try_acquire(f"{user.id}:{platform.value}"):
        return back(StudyNotice.SYNC_COOLDOWN)
    is_started = context.study_sync.request_sync(user.id, platform)
    return back(StudyNotice.SYNC_STARTED if is_started else StudyNotice.SYNC_RUNNING)


def _bind_errors(account: str, password: str, consent: str) -> dict[str, str]:
    """绑定表单里不合格的栏（输入框名 → 说明）。"""
    errors: dict[str, str] = {}
    if not account:
        errors["account"] = ACCOUNT_REQUIRED_MESSAGE
    elif len(account) > MAX_STUDY_ACCOUNT_LENGTH or not account.isprintable():
        errors["account"] = ACCOUNT_INVALID_MESSAGE
    if not password:
        errors["password"] = PASSWORD_REQUIRED_MESSAGE
    elif len(password) > MAX_STUDY_PASSWORD_LENGTH:
        errors["password"] = PASSWORD_TOO_LONG_MESSAGE
    if consent != CHECKBOX_ON:
        errors["consent"] = CONSENT_REQUIRED_MESSAGE
    return errors


@router.post("/{platform}/bind")
async def bind_account(
    request: Request,
    user: CurrentUserDep,
    platform: PlatformDep,
    csrf: CsrfField,
    account: BindText = "",
    password: BindText = "",
    consent: BindText = "",
) -> Response:
    """用账号密码绑定或重新登录：当场登录，成功才保存。

    没填对、登录失败返回 422，太频繁返回 429，都重显表单；账号保留，密码不回填，已有的绑定不动。
    """
    verify_csrf(request, csrf)
    context = get_context(request)
    account = account.strip()

    async def show_again(status_code: int, **problem: Any) -> HTMLResponse:
        current = await context.study_accounts.get_account_view(user.id, platform)
        kept = account[:MAX_STUDY_ACCOUNT_LENGTH]
        return await _render_account(
            request, user.id, platform, current, status_code=status_code, submitted_account=kept, **problem
        )

    errors = _bind_errors(account, password, consent)
    if errors:
        return await show_again(HTTP_UNPROCESSABLE_ENTITY, errors=errors)
    name = STUDY_PLATFORM_LABELS[platform]
    if not bind_limiter.try_acquire(str(user.id)):
        message = BIND_LIMITED_MESSAGE.format(name=name, minutes=BIND_WINDOW_MINUTES)
        return await show_again(HTTP_TOO_MANY_REQUESTS, form_error=message)
    try:
        await context.study_accounts.bind_password(user.id, platform, StudyCredential(account, password))
    except StudyAccountMismatchError:
        return await show_again(HTTP_UNPROCESSABLE_ENTITY, form_error=MISMATCH_MESSAGE)
    except StudyBindingCancelledError:
        # 在别处解绑了：以解绑为准，回到绑定页
        return redirect(study_url(platform, notice=StudyNotice.UNBOUND))
    except StudyError as e:
        return await show_again(HTTP_UNPROCESSABLE_ENTITY, form_error=_describe_login_error(e).format(name=name))
    return redirect(study_url(platform, notice=StudyNotice.BOUND))


@router.post("/{platform}/unbind")
async def unbind_account(
    request: Request, user: CurrentUserDep, platform: PlatformDep, csrf: CsrfField
) -> RedirectResponse:
    """解绑：删掉保存的账号、登录状态与作业列表。本来就没绑定也回到绑定页。"""
    verify_csrf(request, csrf)
    is_removed = await get_context(request).study_accounts.unbind(user.id, platform)
    return redirect(study_url(platform, notice=StudyNotice.UNBOUND if is_removed else None))


@router.post(QR_PATH)
async def start_qr(request: Request, user: CurrentUserDep, csrf: CsrfField) -> RedirectResponse:
    """取一张新的登录二维码，旧的作废；失败时回到页面说明。"""
    verify_csrf(request, csrf)
    context = get_context(request)
    notice: StudyNotice | None = None
    if not qr_limiter.try_acquire(str(user.id)):
        notice = StudyNotice.QR_COOLDOWN
    else:
        try:
            await context.study_accounts.start_qr(user.id)
        except StudyError:
            # 原因已由服务记进日志，对用户都是同一句「没取到」
            notice = StudyNotice.QR_FAILED
    account = await context.study_accounts.get_account_view(user.id, QR_PLATFORM)
    if account.is_bound:
        return redirect(account_url(QR_PLATFORM, notice))
    return redirect(study_url(QR_PLATFORM, notice=notice))


def _current_qr(request: Request, user_id: int) -> StudyQr:
    """该用户自己的二维码。

    Raises:
        HTTPException: 没有二维码（404）。
    """
    qr = get_context(request).study_accounts.get_qr(user_id)
    if qr is None:
        raise HTTPException(HTTP_NOT_FOUND)
    return qr


@router.get(f"{QR_PATH}/image")
async def qr_image(request: Request, user: CurrentUserDep) -> Response:
    """二维码图片，只从内存取；不能用了、或类型不是图片的都是 404。"""
    qr = _current_qr(request, user.id)
    if qr.state not in ACTIVE_QR_STATES or qr.media_type not in QR_MEDIA_TYPES:
        raise HTTPException(HTTP_NOT_FOUND)
    return Response(qr.image, media_type=qr.media_type, headers=NO_STORE_HEADERS)


@router.get(f"{QR_PATH}/status")
async def qr_status(request: Request, user: CurrentUserDep) -> JSONResponse:
    """扫码进展，页面轮询用。"""
    qr = _current_qr(request, user.id)
    return JSONResponse({"state": qr.state.value, "expires_at": qr.expires_at}, headers=NO_STORE_HEADERS)
