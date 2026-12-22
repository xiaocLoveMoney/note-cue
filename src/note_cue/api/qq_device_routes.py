"""看板「QQ 接入」页的「登录设备类型」与账号密码登录：切换 LLBot 模拟的 QQ 客户端类型，
平板、手机类型经 LLBot 完成账号密码登录、滑块与新设备验证。

QQ 密码只经过 ``/qq/password-login`` 这一次请求：不入库、不记日志、不回填表单、不进跳转地址。

每个用户只能操作自己槽位里的 LLBot：路由经 ``TenantRuntimeDep`` 取当前用户的运行时，不接受任何槽位或用户参数。
"""

import logging
from dataclasses import dataclass
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse

from note_cue.api.deps import get_context
from note_cue.api.render import HTTP_CONFLICT, HTTP_SEE_OTHER, CsrfField, redirect
from note_cue.api.security import CurrentUserDep, require_login, verify_csrf
from note_cue.consts.llbot_consts import QqLoginStage
from note_cue.consts.qq_device_consts import (
    DEVICE_CHANGE_PATH,
    DEVICE_CONFIRM_VALUE,
    DEVICE_HIDDEN_STAGES,
    DEVICE_NOTICE_QUERY_KEY,
    MAX_CAPTCHA_FIELD_LENGTH,
    MAX_NEW_DEVICE_SIG_LENGTH,
    MAX_PROTOCOL_VALUE_LENGTH,
    MAX_QQ_PASSWORD_LENGTH,
    MAX_UIN_FIELD_LENGTH,
    PASSWORD_CANCEL_ROUTE,
    PASSWORD_CAPTCHA_ROUTE,
    PASSWORD_LOGIN_ROUTE,
    PASSWORD_NEW_DEVICE_ROUTE,
    PASSWORD_NOTICE_QUERY_KEY,
    PASSWORD_STATUS_ROUTE,
    RETRY_AFTER_QUERY_KEY,
    DeviceLoginMethod,
    NtqqProtocol,
    PasswordLoginNotice,
    QqDeviceNotice,
)
from note_cue.consts.qq_slot_consts import SLOT_NOTICE_QUERY_KEY, QqSlotNotice
from note_cue.manager.llbot_client import LlbotError
from note_cue.service.errors import InvalidInputError
from note_cue.service.qq_device_service import (
    DeviceChangeRefusal,
    DeviceChangeRefusedError,
    DeviceConfigConflictError,
    QqDeviceView,
)
from note_cue.service.qq_login_service import QqLoginView
from note_cue.service.qq_password_login_service import (
    PasswordLoginNotAllowedError,
    PasswordLoginRateLimitedError,
    PasswordLoginView,
)
from note_cue.service.tenant_runtime import NoRuntimeError, TenantRuntime

logger = logging.getLogger(__name__)

QQ_PAGE_PATH = "/qq"
SAFE_METHODS = frozenset({"GET", "HEAD"})
NO_RUNTIME_MESSAGE = "QQ 槽位没有在运行"
NO_RUNTIME_LOCATION = f"{QQ_PAGE_PATH}?{SLOT_NOTICE_QUERY_KEY}={QqSlotNotice.NO_RUNTIME.value}"


async def require_tenant_runtime(request: Request, user: CurrentUserDep) -> TenantRuntime:
    """依赖：当前用户自己的 QQ 运行时。没有运行中的槽位时，读取类请求（轮询）返回 409 JSON，操作带提示跳回 ``/qq``。

    Raises:
        HTTPException: 当前用户没有运行中的槽位。
    """
    try:
        return get_context(request).tenants.require(user.id)
    except NoRuntimeError as e:
        if request.method in SAFE_METHODS:
            raise HTTPException(HTTP_CONFLICT, NO_RUNTIME_MESSAGE) from e
        raise HTTPException(HTTP_SEE_OTHER, NO_RUNTIME_MESSAGE, headers={"Location": NO_RUNTIME_LOCATION}) from e


TenantRuntimeDep = Annotated[TenantRuntime, Depends(require_tenant_runtime)]

router = APIRouter(dependencies=[Depends(require_login)])

REFUSAL_NOTICES = {
    DeviceChangeRefusal.STATE_UNKNOWN: QqDeviceNotice.LLBOT_FAILED,
    DeviceChangeRefusal.NOT_DIRECT: QqDeviceNotice.NOT_DIRECT,
    DeviceChangeRefusal.ONLINE: QqDeviceNotice.ONLINE,
    DeviceChangeRefusal.TOKEN_UNSUPPORTED: QqDeviceNotice.TOKEN_UNSUPPORTED,
    DeviceChangeRefusal.PLUGIN_UNAVAILABLE: QqDeviceNotice.LLBOT_FAILED,
}
UinField = Annotated[str, Form(max_length=MAX_UIN_FIELD_LENGTH)]
QqPasswordField = Annotated[str, Form(max_length=MAX_QQ_PASSWORD_LENGTH)]
CaptchaField = Annotated[str, Form(max_length=MAX_CAPTCHA_FIELD_LENGTH)]


@dataclass(frozen=True, slots=True)
class QqPageData:
    """「QQ 接入」页要渲染的三块数据。

    Attributes:
        login: 登录状态（含二维码）。
        device: 设备类型卡片；LLBot 不可用时为 None（卡片隐藏）。
        password: 账号密码登录进度；当前类型不走密码登录或不在待登录阶段时为 None。
    """

    login: QqLoginView
    device: QqDeviceView | None
    password: PasswordLoginView | None


async def load_qq_page(runtime: TenantRuntime) -> QqPageData:
    """先读设备类型（决定扫码还是密码登录），再读登录状态；密码类型不向 LLBot 取二维码。"""
    device = await runtime.qq_device.view()
    is_password_device = device.current_login_method == DeviceLoginMethod.PASSWORD
    login = await runtime.qq_login.view(is_password_device=is_password_device)
    if login.stage in DEVICE_HIDDEN_STAGES:
        return QqPageData(login, None, None)
    is_password_pending = is_password_device and login.stage == QqLoginStage.NEED_SCAN
    password = await runtime.qq_password_login.view() if is_password_pending else None
    return QqPageData(login, device, password)


def _device_redirect(notice: QqDeviceNotice) -> RedirectResponse:
    return redirect(f"/qq?{DEVICE_NOTICE_QUERY_KEY}={notice.value}")


def _password_redirect(notice: PasswordLoginNotice, retry_after: int = 0) -> RedirectResponse:
    suffix = f"&{RETRY_AFTER_QUERY_KEY}={retry_after}" if retry_after else ""
    return redirect(f"/qq?{PASSWORD_NOTICE_QUERY_KEY}={notice.value}{suffix}")


@router.post(DEVICE_CHANGE_PATH)
async def change_qq_device(
    request: Request,
    csrf: CsrfField,
    runtime: TenantRuntimeDep,
    protocol: Annotated[str, Form(max_length=MAX_PROTOCOL_VALUE_LENGTH)] = "",
    confirm: Annotated[str, Form(max_length=len(DEVICE_CONFIRM_VALUE))] = "",
) -> RedirectResponse:
    """切换登录设备类型。必须勾选确认框；类型走枚举白名单，状态检查在服务层强制执行。"""
    verify_csrf(request, csrf)
    if protocol not in NtqqProtocol:
        return _device_redirect(QqDeviceNotice.INVALID)
    if confirm != DEVICE_CONFIRM_VALUE:
        return _device_redirect(QqDeviceNotice.CONFIRM_REQUIRED)
    try:
        is_changed = await runtime.qq_device.change(NtqqProtocol(protocol))
    except DeviceChangeRefusedError as e:
        logger.info("qq device change refused: %s", e.refusal.value)
        return _device_redirect(REFUSAL_NOTICES[e.refusal])
    except DeviceConfigConflictError:
        return _device_redirect(QqDeviceNotice.CONFLICT)
    except LlbotError as e:
        logger.warning("qq device change failed: %s", type(e).__name__)
        return _device_redirect(QqDeviceNotice.LLBOT_FAILED)
    return _device_redirect(QqDeviceNotice.CHANGED if is_changed else QqDeviceNotice.UNCHANGED)


@router.post(PASSWORD_LOGIN_ROUTE)
async def start_password_login(
    request: Request, csrf: CsrfField, runtime: TenantRuntimeDep, uin: UinField = "", password: QqPasswordField = ""
) -> RedirectResponse:
    """发起账号密码登录。密码只转交给 LLBot；任何结果都只带提示码跳回，不回填表单。"""
    verify_csrf(request, csrf)
    try:
        await runtime.qq_password_login.start(uin, password)
    except InvalidInputError:
        return _password_redirect(PasswordLoginNotice.INVALID)
    except PasswordLoginRateLimitedError as e:
        return _password_redirect(PasswordLoginNotice.RATE_LIMITED, e.retry_after_seconds)
    except PasswordLoginNotAllowedError:
        return _password_redirect(PasswordLoginNotice.NOT_ALLOWED)
    except LlbotError as e:
        logger.warning("password login request failed: %s", type(e).__name__)
        return _password_redirect(PasswordLoginNotice.LLBOT_FAILED)
    return _password_redirect(PasswordLoginNotice.SUBMITTED)


@router.post(PASSWORD_CAPTCHA_ROUTE)
async def submit_password_captcha(
    request: Request, csrf: CsrfField, runtime: TenantRuntimeDep, ticket: CaptchaField = "", randstr: CaptchaField = ""
) -> RedirectResponse:
    """手动提交滑块结果（中转页没有自动继续时使用）。"""
    verify_csrf(request, csrf)
    try:
        await runtime.qq_password_login.submit_captcha(ticket, randstr)
    except InvalidInputError:
        return _password_redirect(PasswordLoginNotice.INVALID)
    except LlbotError as e:
        logger.warning("password login captcha failed: %s", type(e).__name__)
        return _password_redirect(PasswordLoginNotice.LLBOT_FAILED)
    return _password_redirect(PasswordLoginNotice.CAPTCHA_SUBMITTED)


@router.post(PASSWORD_NEW_DEVICE_ROUTE)
async def submit_password_new_device(
    request: Request,
    csrf: CsrfField,
    runtime: TenantRuntimeDep,
    sig: Annotated[str, Form(max_length=MAX_NEW_DEVICE_SIG_LENGTH)] = "",
) -> RedirectResponse:
    """手动提交新设备验证凭证（LLBot 拿不到验证二维码时使用）。"""
    verify_csrf(request, csrf)
    try:
        await runtime.qq_password_login.submit_new_device(sig)
    except InvalidInputError:
        return _password_redirect(PasswordLoginNotice.INVALID)
    except LlbotError as e:
        logger.warning("password login new device failed: %s", type(e).__name__)
        return _password_redirect(PasswordLoginNotice.LLBOT_FAILED)
    return _password_redirect(PasswordLoginNotice.NEW_DEVICE_SUBMITTED)


@router.post(PASSWORD_CANCEL_ROUTE)
async def cancel_password_login(request: Request, csrf: CsrfField, runtime: TenantRuntimeDep) -> RedirectResponse:
    """取消进行中的账号密码登录。"""
    verify_csrf(request, csrf)
    try:
        await runtime.qq_password_login.cancel()
    except LlbotError as e:
        logger.warning("password login cancel failed: %s", type(e).__name__)
        return _password_redirect(PasswordLoginNotice.LLBOT_FAILED)
    return _password_redirect(PasswordLoginNotice.CANCELLED)


@router.get(PASSWORD_STATUS_ROUTE)
async def password_login_status(runtime: TenantRuntimeDep) -> JSONResponse:
    """密码登录阶段，供页面轮询：LLBot 自行推进（滑块中转、新设备扫码确认）后页面刷新。"""
    view = await runtime.qq_password_login.view()
    return JSONResponse({"phase": view.phase.value}, headers={"Cache-Control": "no-store"})
