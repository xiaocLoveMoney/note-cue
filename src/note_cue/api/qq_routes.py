"""QQ 接入页。

``/qq`` 按当前用户自己的槽位分支：没有槽位时可以开通或排队，槽位可用时显示接入向导，其余情况显示原因。
所有操作只作用于当前用户自己的槽位；「LLBot 管理口令」只对占着 0 号槽位的用户开放。
"""

import logging
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import ValidationError

from note_cue.api.deps import get_context
from note_cue.api.forms import SecretTokenForm
from note_cue.api.qq_device_routes import QQ_PAGE_PATH, TenantRuntimeDep, load_qq_page
from note_cue.api.render import (
    HTTP_NOT_FOUND,
    CsrfField,
    redirect,
    render_page,
)
from note_cue.api.security import (
    CooldownLimiter,
    CurrentUserDep,
    require_login,
    verify_csrf,
)
from note_cue.clock import now_millis
from note_cue.consts.group_consts import GroupTier
from note_cue.consts.llbot_consts import (
    MAX_AUTH_TOKEN_LENGTH,
    MAX_QUICK_LOGIN_ACCOUNTS,
    QQ_STATUS_POLL_SECONDS,
    QqLoginStage,
)
from note_cue.consts.qq_device_consts import (
    DEVICE_CONFIRM_VALUE,
    MAX_CAPTCHA_FIELD_LENGTH,
    MAX_NEW_DEVICE_SIG_LENGTH,
    MAX_QQ_PASSWORD_LENGTH,
    PASSWORD_LOGIN_WINDOW_SECONDS,
    PasswordLoginNotice,
    QqDeviceNotice,
)
from note_cue.consts.qq_slot_consts import (
    PROXY_NOTICES,
    PROXY_SETTINGS_PATH,
    SLOT_CANCEL_ROUTE,
    SLOT_NOTICE_QUERY_KEY,
    SLOT_REQUEST_ROUTE,
    SLOT_RESUME_ROUTE,
    SLOT_RETRY_SECONDS,
    SLOT_STATUS_ROUTE,
    QqSlotNotice,
    QqSlotPanel,
)
from note_cue.consts.qq_wizard_consts import QqWizardStep
from note_cue.consts.slot_consts import (
    LEGACY_SLOT_ID,
    SLOT_REQUEST_COOLDOWN_SECONDS,
    SlotRequestOutcome,
    SlotState,
)
from note_cue.consts.web_consts import (
    CHECKBOX_ON,
    NavKey,
    QqNotice,
)
from note_cue.labels import TOKEN_VALIDATION_LABELS, WEBUI_PASSWORD_SOURCE_LABELS
from note_cue.manager.egress_sidecar import SidecarConfigError, SidecarStatus
from note_cue.manager.llbot_client import LlbotError
from note_cue.service.errors import InvalidInputError
from note_cue.service.qq_login_service import QqLoginView, ReplaceConfirmationRequiredError, build_wizard
from note_cue.service.slot_egress_service import SIDECAR_STATE_HINTS
from note_cue.service.slot_service import SlotBusyError, SlotOperationError, UserSlotView

logger = logging.getLogger(__name__)

router = APIRouter(dependencies=[Depends(require_login)])
QQ_SLOT_TEMPLATE = "_qq_slot.html"
PASSWORD_PROBLEM_STAGES = frozenset(
    {QqLoginStage.WEBUI_PASSWORD_REQUIRED, QqLoginStage.WEBUI_PASSWORD_REJECTED, QqLoginStage.WEBUI_LOCKED}
)
"""槽位口令出了问题的阶段：只有 0 号槽位的用户能自己处理。"""
SLOT_STATE_PANELS = {
    SlotState.PROVISIONING: QqSlotPanel.PREPARING,
    SlotState.SUSPENDED: QqSlotPanel.SUSPENDED,
}
"""没有异常时各状态对应的内容；``assigned`` 另行判断，其余一律「维护中」。"""
REQUEST_NOTICES = {
    SlotRequestOutcome.ASSIGNED: QqSlotNotice.ASSIGNED,
    SlotRequestOutcome.QUEUED: QqSlotNotice.QUEUED,
    SlotRequestOutcome.ALREADY_HAS_SLOT: QqSlotNotice.ALREADY_HAS_SLOT,
}
slot_request_limiter = CooldownLimiter(SLOT_REQUEST_COOLDOWN_SECONDS)
"""「开通」按用户冷却。"""
CHECKBOX_LENGTH = len(CHECKBOX_ON)
CheckboxField = Annotated[str, Form(max_length=CHECKBOX_LENGTH)]


def _qq_redirect(notice: QqNotice) -> RedirectResponse:
    return redirect(f"{QQ_PAGE_PATH}?notice={notice.value}")


def _slot_redirect(notice: QqSlotNotice) -> RedirectResponse:
    return redirect(f"{QQ_PAGE_PATH}?{SLOT_NOTICE_QUERY_KEY}={notice.value}")


def slot_panel(slot: UserSlotView, *, is_running: bool, is_sidecar_stale: bool) -> QqSlotPanel | None:
    """不用访问 LLBot 就能判断的分支。

    Args:
        slot: 用户的槽位状态。
        is_running: 用户的运行时是否在。
        is_sidecar_stale: 边车是否已停止更新状态。

    Returns:
        要显示的内容；None 表示槽位可用，接着看 LLBot 的状态。
    """
    if not slot.has_slot:
        return QqSlotPanel.APPLY if slot.queue_position is None else QqSlotPanel.QUEUED
    if slot.has_fault:
        return QqSlotPanel.MAINTENANCE
    if slot.state != SlotState.ASSIGNED:
        return SLOT_STATE_PANELS.get(slot.state, QqSlotPanel.MAINTENANCE)
    if is_sidecar_stale:
        return QqSlotPanel.EGRESS_FAULT
    return None if is_running else QqSlotPanel.STARTING


def llbot_panel(slot: UserSlotView, login: QqLoginView) -> QqSlotPanel | None:
    """LLBot 用不了、而用户自己又处理不了时显示的内容；0 号槽位由部署者自己维护，一律走向导。

    Args:
        slot: 用户的槽位状态。
        login: LLBot 的登录状态。

    Returns:
        要显示的内容；None 表示显示接入向导。
    """
    if slot.is_legacy:
        return None
    if login.stage in PASSWORD_PROBLEM_STAGES:
        return QqSlotPanel.MAINTENANCE
    if login.stage != QqLoginStage.UNREACHABLE:
        return None
    is_egress_suspected = slot.has_egress and not login.is_llbot_responding
    return QqSlotPanel.EGRESS_FAULT if is_egress_suspected else QqSlotPanel.LLBOT_NOT_READY


def _slot_snapshot(slot: UserSlotView, *, is_running: bool) -> dict[str, Any]:
    """页面轮询比对的内容；只有当前用户自己的状态，不含槽位编号与异常类别。"""
    return {
        "state": slot.state.value if slot.state is not None else None,
        "queue_position": slot.queue_position,
        "queue_length": slot.queue_length,
        "has_fault": slot.has_fault,
        "is_running": is_running,
    }


async def _proxy_problem(request: Request, user_id: int, notice: QqSlotNotice | None) -> str:
    """提示与出口代理有关时，查出保存的代理为什么不能用于槽位；没有问题或提示无关时为空串。"""
    if notice not in PROXY_NOTICES:
        return ""
    try:
        await get_context(request).slot_egress.check_user_proxy(user_id)
    except SidecarConfigError as e:
        return str(e)
    return ""


async def _render_slot_panel(
    request: Request, panel: QqSlotPanel, values: dict[str, Any], *, is_running: bool, login: QqLoginView | None = None
) -> HTMLResponse:
    """渲染槽位说明页。``login`` 只在问题出在 LLBot 时给出。

    边车与 LLBot 恢复时槽位状态不变，轮询看不出来，这两种情况改为隔一会儿整页刷新。
    """
    return await render_page(
        request,
        QQ_SLOT_TEMPLATE,
        {
            **values,
            "panel": panel,
            "llbot_message": login.message if login is not None else "",
            "is_retrying": login is not None or panel == QqSlotPanel.EGRESS_FAULT,
            "snapshot": _slot_snapshot(values["slot"], is_running=is_running),
            "poll_seconds": QQ_STATUS_POLL_SECONDS,
            "retry_seconds": SLOT_RETRY_SECONDS,
        },
    )


@router.get("/qq", response_class=HTMLResponse)
async def qq_page(
    request: Request,
    user: CurrentUserDep,
    notice: Annotated[QqNotice | None, Query()] = None,
    device_notice: Annotated[QqDeviceNotice | None, Query()] = None,
    password_notice: Annotated[PasswordLoginNotice | None, Query()] = None,
    slot_notice: Annotated[QqSlotNotice | None, Query()] = None,
    retry_after: Annotated[int, Query(ge=0, le=PASSWORD_LOGIN_WINDOW_SECONDS)] = 0,
    step: Annotated[str, Query()] = "",
) -> HTMLResponse:
    """QQ 接入页：先按当前用户自己的槽位分支，槽位可用时按「连接 LLBot → Auth Token → 选择登录设备 → 登录 → 完成」引导。

    ``step`` 用来回看已完成的某一步，只认枚举白名单里的取值；其他值（含超长的）一律忽略，不报错。
    带 ``device_notice`` 跳回时展开「选择登录设备」，好让用户看到切换结果。
    没有运行中槽位的用户不会向任何 LLBot 发请求。
    """
    context = get_context(request)
    slot = await context.slots.view_for_user(user.id)
    runtime = None if slot.slot_id is None else context.tenants.get(slot.slot_id)
    sidecar: SidecarStatus | None = None
    if slot.has_egress:
        sidecar = await context.slot_egress.sidecar_status(user.id, slot.ordinal)
    is_running = runtime is not None
    is_sidecar_stale = sidecar is not None and sidecar.is_stale(now_millis())
    common = {
        "slot": slot,
        "sidecar": sidecar,
        "is_sidecar_stale": is_sidecar_stale,
        "sidecar_hint": SIDECAR_STATE_HINTS.get(sidecar.state, "") if sidecar is not None and sidecar.state else "",
        "slot_notice": slot_notice,
        "proxy_problem": await _proxy_problem(request, user.id, slot_notice),
        "proxy_settings_path": PROXY_SETTINGS_PATH if slot_notice in PROXY_NOTICES else "",
        "nav": NavKey.QQ,
    }
    panel = slot_panel(slot, is_running=is_running, is_sidecar_stale=is_sidecar_stale)
    if panel is not None or runtime is None:
        return await _render_slot_panel(request, panel or QqSlotPanel.STARTING, common, is_running=is_running)
    page = await load_qq_page(runtime)
    panel = llbot_panel(slot, page.login)
    if panel is not None:
        return await _render_slot_panel(request, panel, common, is_running=is_running, login=page.login)
    requested = QqWizardStep(step) if step in QqWizardStep else None
    if requested is None and device_notice is not None:
        # 切换设备类型的结果显示在「选择登录设备」这一步里，跳回来时展开它
        requested = QqWizardStep.DEVICE
    if requested == QqWizardStep.CONNECT and not slot.is_legacy:
        # 「连接 LLBot」这一步里只有管理口令，非 0 号槽位的用户不接触它
        requested = None
    wizard = build_wizard(page.login, page.device, requested)
    groups = await context.dashboard.list_groups(user.id) if wizard.current == QqWizardStep.DONE else []
    return await render_page(
        request,
        "qq.html",
        {
            **common,
            "view": page.login,
            "wizard": wizard,
            "group_count": len(groups),
            "full_group_count": sum(1 for row in groups if row.group.tier == GroupTier.FULL),
            "password_source_label": WEBUI_PASSWORD_SOURCE_LABELS[page.login.password.source],
            "token_validation_label": TOKEN_VALIDATION_LABELS.get(page.login.token_validation, ""),
            "device": page.device,
            "password_login": page.password,
            "device_notice": device_notice,
            "password_notice": password_notice,
            "retry_after": retry_after,
            "device_confirm_value": DEVICE_CONFIRM_VALUE,
            "max_qq_password_length": MAX_QQ_PASSWORD_LENGTH,
            "max_captcha_length": MAX_CAPTCHA_FIELD_LENGTH,
            "max_new_device_sig_length": MAX_NEW_DEVICE_SIG_LENGTH,
            "notice": notice,
            "max_token_length": MAX_AUTH_TOKEN_LENGTH,
            "poll_seconds": QQ_STATUS_POLL_SECONDS,
        },
    )


@router.get("/qq/status")
async def qq_status(runtime: TenantRuntimeDep) -> JSONResponse:
    """当前阶段，供页面轮询：阶段变化（Token 校验完成、扫码成功等）时页面自动刷新。"""
    stage = await runtime.qq_login.current_stage()
    return JSONResponse({"stage": stage.value}, headers={"Cache-Control": "no-store"})


@router.post(SLOT_REQUEST_ROUTE)
async def request_qq_slot(request: Request, csrf: CsrfField, user: CurrentUserDep) -> RedirectResponse:
    """开通 QQ 接入：有空闲槽位就在后台分配，没有就排队。按用户冷却。"""
    verify_csrf(request, csrf)
    if not slot_request_limiter.try_acquire(str(user.id)):
        return _slot_redirect(QqSlotNotice.TOO_FREQUENT)
    try:
        outcome = await get_context(request).slots.request_slot(user.id)
    except InvalidInputError:
        # 具体原因不放进地址栏，由页面按当前设置现查
        return _slot_redirect(QqSlotNotice.PROXY_UNSUPPORTED)
    return _slot_redirect(REQUEST_NOTICES[outcome])


@router.post(SLOT_CANCEL_ROUTE)
async def cancel_qq_slot_request(request: Request, csrf: CsrfField, user: CurrentUserDep) -> RedirectResponse:
    """取消排队。"""
    verify_csrf(request, csrf)
    is_cancelled = await get_context(request).slots.cancel_request(user.id)
    return _slot_redirect(QqSlotNotice.CANCELLED if is_cancelled else QqSlotNotice.NOT_QUEUED)


@router.post(SLOT_RESUME_ROUTE)
async def resume_qq_slot(request: Request, csrf: CsrfField, user: CurrentUserDep) -> RedirectResponse:
    """恢复自己暂停的槽位；不是暂停状态时只给提示。与开通共用按用户的冷却。"""
    verify_csrf(request, csrf)
    if not slot_request_limiter.try_acquire(str(user.id)):
        return _slot_redirect(QqSlotNotice.TOO_FREQUENT)
    try:
        await get_context(request).slots.resume(user.id)
    except InvalidInputError:
        return _slot_redirect(QqSlotNotice.NOT_SUSPENDED)
    except SlotBusyError:
        return _slot_redirect(QqSlotNotice.SLOT_BUSY)
    except (LlbotError, TimeoutError) as e:
        logger.warning("qq slot resume failed, user_id=%d, error=%s", user.id, type(e).__name__)
        if isinstance(e, SlotOperationError) and e.is_egress_failure:
            return _slot_redirect(QqSlotNotice.RESUME_EGRESS_FAILED)
        return _slot_redirect(QqSlotNotice.RESUME_FAILED)
    return _slot_redirect(QqSlotNotice.RESUMED)


@router.get(SLOT_STATUS_ROUTE)
async def qq_slot_status(request: Request, user: CurrentUserDep) -> JSONResponse:
    """自己的槽位状态与排队位置，供页面轮询：分配、恢复完成或排队前移时页面自动刷新。"""
    context = get_context(request)
    slot = await context.slots.view_for_user(user.id)
    is_running = slot.slot_id is not None and context.tenants.get(slot.slot_id) is not None
    return JSONResponse(_slot_snapshot(slot, is_running=is_running), headers={"Cache-Control": "no-store"})


async def require_legacy_slot(request: Request, user: CurrentUserDep) -> None:
    """依赖：当前用户占着 0 号槽位。

    Raises:
        HTTPException: 没有槽位，或占的是别的槽位（404，与路由不存在一样）。
    """
    if not (await get_context(request).slots.view_for_user(user.id)).is_legacy:
        raise HTTPException(HTTP_NOT_FOUND)


TokenField = Annotated[str, Form(max_length=MAX_AUTH_TOKEN_LENGTH)]


@router.post("/qq/token")
async def submit_auth_token(
    request: Request,
    csrf: CsrfField,
    runtime: TenantRuntimeDep,
    auth_token: TokenField = "",
    confirm_replace: CheckboxField = "",
) -> RedirectResponse:
    """把 Auth Token 交给 LLBot 保存并校验（首次填写或更换）；note-cue 不保存它。已登录时须勾选确认。"""
    verify_csrf(request, csrf)
    try:
        form = SecretTokenForm(value=auth_token)
    except ValidationError:
        return _qq_redirect(QqNotice.INVALID)
    try:
        await runtime.qq_login.submit_auth_token(form.value, confirm_replace == CHECKBOX_ON)
    except ReplaceConfirmationRequiredError:
        return _qq_redirect(QqNotice.CONFIRM_REQUIRED)
    except LlbotError:
        return _qq_redirect(QqNotice.LLBOT_FAILED)
    return _qq_redirect(QqNotice.TOKEN_SUBMITTED)


@router.post("/qq/password", dependencies=[Depends(require_legacy_slot)])
async def update_llbot_password(request: Request, csrf: CsrfField, password: TokenField = "") -> RedirectResponse:
    """填写或更换 LLBot 管理口令，加密保存；优先于自动读取的口令文件。锁定期间也可保存，解锁后才发送。"""
    verify_csrf(request, csrf)
    try:
        form = SecretTokenForm(value=password)
    except ValidationError:
        return _qq_redirect(QqNotice.INVALID)
    await get_context(request).gateways.password_store(LEGACY_SLOT_ID).update_password(form.value)
    return _qq_redirect(QqNotice.PASSWORD_SAVED)


@router.post("/qq/password/clear", dependencies=[Depends(require_legacy_slot)])
async def clear_llbot_password(request: Request, csrf: CsrfField) -> RedirectResponse:
    """清除看板保存的管理口令（包括解不开的密文），改用自动读取 LLBot 的口令文件。"""
    verify_csrf(request, csrf)
    await get_context(request).gateways.password_store(LEGACY_SLOT_ID).clear_password()
    return _qq_redirect(QqNotice.PASSWORD_CLEARED)


@router.post("/qq/qrcode/refresh")
async def refresh_qrcode(request: Request, csrf: CsrfField, runtime: TenantRuntimeDep) -> RedirectResponse:
    """换一张登录二维码。"""
    verify_csrf(request, csrf)
    try:
        await runtime.qq_login.refresh_qrcode()
    except LlbotError:
        return _qq_redirect(QqNotice.LLBOT_FAILED)
    return _qq_redirect(QqNotice.QRCODE_REFRESHED)


@router.post("/qq/quick-login")
async def quick_login(
    request: Request,
    csrf: CsrfField,
    runtime: TenantRuntimeDep,
    index: Annotated[int, Form(ge=0, lt=MAX_QUICK_LOGIN_ACCOUNTS)],
) -> RedirectResponse:
    """用登录过的账号免扫码登录。页面只提交序号，不提交 QQ 号。"""
    verify_csrf(request, csrf)
    try:
        await runtime.qq_login.quick_login(index)
    except InvalidInputError:
        return _qq_redirect(QqNotice.INVALID)
    except LlbotError:
        return _qq_redirect(QqNotice.LLBOT_FAILED)
    return _qq_redirect(QqNotice.QUICK_LOGIN_STARTED)


@router.post("/qq/logout")
async def logout_qq(request: Request, csrf: CsrfField, runtime: TenantRuntimeDep) -> RedirectResponse:
    """退出当前 QQ 账号，之后可以扫码登录其他账号。"""
    verify_csrf(request, csrf)
    try:
        await runtime.qq_login.logout()
    except LlbotError:
        return _qq_redirect(QqNotice.LLBOT_FAILED)
    return _qq_redirect(QqNotice.LOGGED_OUT)
