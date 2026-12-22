"""看板「QQ 接入」页的「登录设备类型」与账号密码登录：切换 LLBot 模拟的 QQ 客户端类型，
平板、手机类型经 LLBot 完成账号密码登录、滑块与新设备验证。

QQ 密码只经过 ``/qq/password-login`` 这一次请求：不入库、不记日志、不回填表单、不进跳转地址。

每个用户只能操作自己槽位里的 LLBot：路由经 ``TenantRuntimeDep`` 取当前用户的运行时。地址参数 ``slot`` 是账号内的
位置（1 到 3），按（用户, 位置）查，查不到一律 404；槽位编号与内部 id 不出现在地址里。
"""

import logging
from dataclasses import dataclass
from typing import Annotated
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse

from note_cue.api.deps import get_context
from note_cue.api.render import HTTP_CONFLICT, HTTP_NOT_FOUND, HTTP_SEE_OTHER, CsrfField, redirect
from note_cue.api.security import CurrentUserDep, require_login, verify_csrf
from note_cue.consts.llbot_consts import QqLoginStage
from note_cue.consts.qq_consts import ACCOUNT_NOTICE_QUERY_KEY, SLOT_PARAM, QqAccountNotice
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
from note_cue.consts.slot_consts import MAX_ACCOUNT_SLOTS, MIN_SLOT_ORDINAL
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
from note_cue.service.slot_service import UserSlotsView, UserSlotView
from note_cue.service.tenant_runtime import NoRuntimeError, SlotSelectionRequiredError, TenantRuntime

logger = logging.getLogger(__name__)

QQ_PAGE_PATH = "/qq"
SAFE_METHODS = frozenset({"GET", "HEAD"})
NO_RUNTIME_MESSAGE = "QQ 槽位没有在运行"
SLOT_REQUIRED_MESSAGE = "有几个 QQ，请求没有指明是哪一个"

SlotParam = Annotated[int | None, Query(alias=SLOT_PARAM, ge=MIN_SLOT_ORDINAL, le=MAX_ACCOUNT_SLOTS)]
"""地址参数 ``slot``：账号内的位置。只有一个位置时可以不带。"""


def qq_page_url(slot: int | None, **params: str | int) -> str:
    """``/qq`` 的地址：请求带了 ``slot`` 时跳回同一个位置，没带时与只有一个位置时一样。"""
    query = {**({} if slot is None else {SLOT_PARAM: slot}), **params}
    return f"{QQ_PAGE_PATH}?{urlencode(query)}" if query else QQ_PAGE_PATH


NO_RUNTIME_LOCATION = qq_page_url(None, **{SLOT_NOTICE_QUERY_KEY: QqSlotNotice.NO_RUNTIME.value})


def pick_slot(view: UserSlotsView, slot: int | None) -> UserSlotView | None:
    """按地址参数 ``slot`` 取用户自己的槽位；没带时取唯一的那个，一个都没有返回 None。

    Raises:
        HTTPException: 这个位置上没有自己的槽位（404，别人的与不存在的不区分）。
        SlotSelectionRequiredError: 没带 ``slot`` 而用户有几个槽位。
    """
    if slot is not None:
        found = next((item for item in view.slots if item.ordinal == slot), None)
        if found is None:
            raise HTTPException(HTTP_NOT_FOUND)
        return found
    if len(view.slots) > 1:
        raise SlotSelectionRequiredError("slot ordinal is required")
    return view.slots[0] if view.slots else None


def _interrupt(request: Request, detail: str, location: str) -> HTTPException:
    """操作做不了：读取类请求（轮询）回 409 JSON，表单提交带提示跳回 ``/qq``。"""
    if request.method in SAFE_METHODS:
        return HTTPException(HTTP_CONFLICT, detail)
    return HTTPException(HTTP_SEE_OTHER, detail, headers={"Location": location})


async def require_user_slot(request: Request, user: CurrentUserDep, slot: SlotParam = None) -> UserSlotView | None:
    """依赖：地址指明的（或唯一的）那个自己的槽位；一个槽位都没有时为 None。

    以库里占着的槽位为准，不看有几个在运行：一个暂停、一个在线时不带 ``slot``，不会悄悄落到在线的那个上。

    Raises:
        HTTPException: 位置不是自己的（404）；有几个而没有指明（409，或带提示跳回）。
    """
    try:
        return pick_slot(await get_context(request).slots.views_for_user(user.id), slot)
    except SlotSelectionRequiredError as e:
        location = qq_page_url(None, **{ACCOUNT_NOTICE_QUERY_KEY: QqAccountNotice.SLOT_REQUIRED.value})
        raise _interrupt(request, SLOT_REQUIRED_MESSAGE, location) from e


UserSlotDep = Annotated[UserSlotView | None, Depends(require_user_slot)]


async def require_tenant_runtime(
    request: Request, user: CurrentUserDep, owned: UserSlotDep, slot: SlotParam = None
) -> TenantRuntime:
    """依赖：当前用户自己的 QQ 运行时。槽位没有在运行时，读取类请求（轮询）返回 409 JSON，操作带提示跳回 ``/qq``。

    Raises:
        HTTPException: 位置不是自己的（404），没有指明位置，或槽位没有在运行。
    """
    try:
        return get_context(request).tenants.require(user.id, None if owned is None else owned.ordinal)
    except NoRuntimeError as e:
        location = qq_page_url(slot, **{SLOT_NOTICE_QUERY_KEY: QqSlotNotice.NO_RUNTIME.value})
        raise _interrupt(request, NO_RUNTIME_MESSAGE, location) from e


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


def _device_redirect(slot: int | None, notice: QqDeviceNotice) -> RedirectResponse:
    return redirect(qq_page_url(slot, **{DEVICE_NOTICE_QUERY_KEY: notice.value}))


def _password_redirect(slot: int | None, notice: PasswordLoginNotice, retry_after: int = 0) -> RedirectResponse:
    extra = {RETRY_AFTER_QUERY_KEY: retry_after} if retry_after else {}
    return redirect(qq_page_url(slot, **{PASSWORD_NOTICE_QUERY_KEY: notice.value}, **extra))


@router.post(DEVICE_CHANGE_PATH)
async def change_qq_device(
    request: Request,
    csrf: CsrfField,
    runtime: TenantRuntimeDep,
    slot: SlotParam = None,
    protocol: Annotated[str, Form(max_length=MAX_PROTOCOL_VALUE_LENGTH)] = "",
    confirm: Annotated[str, Form(max_length=len(DEVICE_CONFIRM_VALUE))] = "",
) -> RedirectResponse:
    """切换登录设备类型。必须勾选确认框；类型走枚举白名单，状态检查在服务层强制执行。"""
    verify_csrf(request, csrf)
    if protocol not in NtqqProtocol:
        return _device_redirect(slot, QqDeviceNotice.INVALID)
    if confirm != DEVICE_CONFIRM_VALUE:
        return _device_redirect(slot, QqDeviceNotice.CONFIRM_REQUIRED)
    try:
        is_changed = await runtime.qq_device.change(NtqqProtocol(protocol))
    except DeviceChangeRefusedError as e:
        logger.info("qq device change refused: %s", e.refusal.value)
        return _device_redirect(slot, REFUSAL_NOTICES[e.refusal])
    except DeviceConfigConflictError:
        return _device_redirect(slot, QqDeviceNotice.CONFLICT)
    except LlbotError as e:
        logger.warning("qq device change failed: %s", type(e).__name__)
        return _device_redirect(slot, QqDeviceNotice.LLBOT_FAILED)
    return _device_redirect(slot, QqDeviceNotice.CHANGED if is_changed else QqDeviceNotice.UNCHANGED)


@router.post(PASSWORD_LOGIN_ROUTE)
async def start_password_login(
    request: Request,
    csrf: CsrfField,
    runtime: TenantRuntimeDep,
    slot: SlotParam = None,
    uin: UinField = "",
    password: QqPasswordField = "",
) -> RedirectResponse:
    """发起账号密码登录。密码只转交给 LLBot；任何结果都只带提示码跳回，不回填表单。"""
    verify_csrf(request, csrf)
    try:
        await runtime.qq_password_login.start(uin, password)
    except InvalidInputError:
        return _password_redirect(slot, PasswordLoginNotice.INVALID)
    except PasswordLoginRateLimitedError as e:
        return _password_redirect(slot, PasswordLoginNotice.RATE_LIMITED, e.retry_after_seconds)
    except PasswordLoginNotAllowedError:
        return _password_redirect(slot, PasswordLoginNotice.NOT_ALLOWED)
    except LlbotError as e:
        logger.warning("password login request failed: %s", type(e).__name__)
        return _password_redirect(slot, PasswordLoginNotice.LLBOT_FAILED)
    return _password_redirect(slot, PasswordLoginNotice.SUBMITTED)


@router.post(PASSWORD_CAPTCHA_ROUTE)
async def submit_password_captcha(
    request: Request,
    csrf: CsrfField,
    runtime: TenantRuntimeDep,
    slot: SlotParam = None,
    ticket: CaptchaField = "",
    randstr: CaptchaField = "",
) -> RedirectResponse:
    """手动提交滑块结果（中转页没有自动继续时使用）。"""
    verify_csrf(request, csrf)
    try:
        await runtime.qq_password_login.submit_captcha(ticket, randstr)
    except InvalidInputError:
        return _password_redirect(slot, PasswordLoginNotice.INVALID)
    except LlbotError as e:
        logger.warning("password login captcha failed: %s", type(e).__name__)
        return _password_redirect(slot, PasswordLoginNotice.LLBOT_FAILED)
    return _password_redirect(slot, PasswordLoginNotice.CAPTCHA_SUBMITTED)


@router.post(PASSWORD_NEW_DEVICE_ROUTE)
async def submit_password_new_device(
    request: Request,
    csrf: CsrfField,
    runtime: TenantRuntimeDep,
    slot: SlotParam = None,
    sig: Annotated[str, Form(max_length=MAX_NEW_DEVICE_SIG_LENGTH)] = "",
) -> RedirectResponse:
    """手动提交新设备验证凭证（LLBot 拿不到验证二维码时使用）。"""
    verify_csrf(request, csrf)
    try:
        await runtime.qq_password_login.submit_new_device(sig)
    except InvalidInputError:
        return _password_redirect(slot, PasswordLoginNotice.INVALID)
    except LlbotError as e:
        logger.warning("password login new device failed: %s", type(e).__name__)
        return _password_redirect(slot, PasswordLoginNotice.LLBOT_FAILED)
    return _password_redirect(slot, PasswordLoginNotice.NEW_DEVICE_SUBMITTED)


@router.post(PASSWORD_CANCEL_ROUTE)
async def cancel_password_login(
    request: Request, csrf: CsrfField, runtime: TenantRuntimeDep, slot: SlotParam = None
) -> RedirectResponse:
    """取消进行中的账号密码登录。"""
    verify_csrf(request, csrf)
    try:
        await runtime.qq_password_login.cancel()
    except LlbotError as e:
        logger.warning("password login cancel failed: %s", type(e).__name__)
        return _password_redirect(slot, PasswordLoginNotice.LLBOT_FAILED)
    return _password_redirect(slot, PasswordLoginNotice.CANCELLED)


@router.get(PASSWORD_STATUS_ROUTE)
async def password_login_status(runtime: TenantRuntimeDep) -> JSONResponse:
    """密码登录阶段，供页面轮询：LLBot 自行推进（滑块中转、新设备扫码确认）后页面刷新。"""
    view = await runtime.qq_password_login.view()
    return JSONResponse({"phase": view.phase.value}, headers={"Cache-Control": "no-store"})
