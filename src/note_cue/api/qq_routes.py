"""QQ 接入页。

能接几个 QQ 的账号，``/qq`` 先列出各个位置，``/qq?slot=<位置>`` 是其中一个；只有一个位置的账号，``/qq`` 直接就是它。
单个位置按槽位状态分支：没有槽位时可以开通或排队，槽位可用时显示接入向导，其余情况显示原因。
所有操作只作用于当前用户自己的槽位；Auth Token 与备注名属于账号；「LLBot 管理口令」只对占着 0 号槽位的用户开放。
"""

import asyncio
import logging
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import ValidationError

from note_cue.api.deps import get_context
from note_cue.api.forms import SecretTokenForm
from note_cue.api.qq_device_routes import (
    NO_RUNTIME_LOCATION,
    SlotParam,
    TenantRuntimeDep,
    UserSlotDep,
    load_qq_page,
    pick_slot,
    qq_page_url,
)
from note_cue.api.qq_slot_state import (
    LOGGED_IN_ROW_STATUSES,
    POLLED_ROW_STATUSES,
    has_slot_list,
    list_snapshot,
    llbot_panel,
    load_slot_rows,
    slot_panel,
    slot_snapshot,
)
from note_cue.api.render import (
    HTTP_NOT_FOUND,
    CsrfField,
    redirect,
    render_page,
)
from note_cue.api.security import (
    CooldownLimiter,
    CurrentUserDep,
    WindowRateLimiter,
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
from note_cue.consts.qq_consts import (
    ACCOUNT_EDIT_MAX_PER_WINDOW,
    ACCOUNT_EDIT_WINDOW_SECONDS,
    ACCOUNT_NOTICE_QUERY_KEY,
    MAX_QQ_LABEL_LENGTH,
    MAX_QQ_SEQ,
    MIN_QQ_SEQ,
    MIN_RELEASABLE_ORDINAL,
    QQ_LABEL_ROUTE,
    QQ_NOTICE_QUERY_KEY,
    QQ_OWNERSHIP_ROUTE,
    QQ_PARAM,
    QQ_TOKEN_CLEAR_ROUTE,
    QQ_TOKEN_ROUTE,
    SLOT_PARAM,
    SLOT_RELEASE_ROUTE,
    TOKEN_SUBMIT_COOLDOWN_SECONDS,
    QqAccountNotice,
    QqRowStatus,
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
    MAX_ACCOUNT_SLOTS,
    NODE_SLOT_LIMIT,
    SLOT_REQUEST_COOLDOWN_SECONDS,
    SlotRequestOutcome,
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
from note_cue.service.qq_login_service import QqLoginView, build_wizard
from note_cue.service.slot_egress_service import SIDECAR_STATE_HINTS
from note_cue.service.slot_service import (
    HostedSlotsClosedError,
    SlotBusyError,
    SlotOperationError,
    UserSlotsView,
    UserSlotView,
)
from note_cue.service.tenant_runtime import TenantRuntime
from note_cue.service.user_qq_service import QqNotFoundError

logger = logging.getLogger(__name__)

router = APIRouter(dependencies=[Depends(require_login)])
QQ_SLOT_TEMPLATE = "_qq_slot.html"
QQ_LIST_TEMPLATE = "_qq_list.html"
REQUEST_NOTICES = {
    SlotRequestOutcome.ASSIGNED: QqSlotNotice.ASSIGNED,
    SlotRequestOutcome.QUEUED: QqSlotNotice.QUEUED,
    SlotRequestOutcome.ALREADY_HAS_SLOT: QqSlotNotice.ALREADY_HAS_SLOT,
}
slot_request_limiter = CooldownLimiter(SLOT_REQUEST_COOLDOWN_SECONDS)
"""「开通」按用户冷却，「恢复」按用户的每个位置冷却：恢复第一个不挡住第二个。"""
token_submit_limiter = CooldownLimiter(TOKEN_SUBMIT_COOLDOWN_SECONDS)
"""保存 Auth Token，按用户冷却。"""
account_edit_limiter = WindowRateLimiter(ACCOUNT_EDIT_MAX_PER_WINDOW, ACCOUNT_EDIT_WINDOW_SECONDS)
"""释放、改备注名、删除 Token、标记是否本人的号：按用户合计。逐个改名是正常用法，所以不用冷却。"""
CHECKBOX_LENGTH = len(CHECKBOX_ON)
CheckboxField = Annotated[str, Form(max_length=CHECKBOX_LENGTH)]


def _qq_redirect(slot: int | None, notice: QqNotice) -> RedirectResponse:
    return redirect(qq_page_url(slot, **{QQ_NOTICE_QUERY_KEY: notice.value}))


def _slot_redirect(slot: int | None, notice: QqSlotNotice) -> RedirectResponse:
    return redirect(qq_page_url(slot, **{SLOT_NOTICE_QUERY_KEY: notice.value}))


def _account_redirect(notice: QqAccountNotice) -> RedirectResponse:
    """账号级的操作（Token、备注名、释放）都回到 ``/qq``，不停在某个位置上。"""
    return redirect(qq_page_url(None, **{ACCOUNT_NOTICE_QUERY_KEY: notice.value}))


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
            "snapshot": slot_snapshot(values["slot"], is_running=is_running),
            "poll_seconds": QQ_STATUS_POLL_SECONDS,
            "retry_seconds": SLOT_RETRY_SECONDS,
        },
    )


def _slot_links(slot: int | None) -> dict[str, str]:
    """模板里拼地址用的片段：带着请求里的 ``slot``，没带时都是空串，地址与只有一个位置时一样。"""
    selected = "" if slot is None else f"{SLOT_PARAM}={slot}"
    return {
        "slot_suffix": f"?{selected}" if selected else "",
        "slot_prefix": f"{selected}&" if selected else "",
        "qq_url": qq_page_url(slot),
    }


async def _account_values(request: Request, user_id: int, view: UserSlotsView) -> dict[str, Any]:
    """列表页与单个位置共用的模板变量：Token 保存情况、QQ 档案、申请是否开放。"""
    context = get_context(request)
    return {
        "slots_view": view,
        "is_multi": has_slot_list(view),
        "is_request_open": view.is_request_open,
        "accounts": await context.user_qqs.list_accounts(user_id),
        "token_source": (await context.qq_tokens.source(user_id)).value,
        "node_slot_limit": NODE_SLOT_LIMIT if context.settings.node_mode else 0,
        "max_token_length": MAX_AUTH_TOKEN_LENGTH,
        "max_label_length": MAX_QQ_LABEL_LENGTH,
        "poll_seconds": QQ_STATUS_POLL_SECONDS,
        "nav": NavKey.QQ,
    }


async def _render_slot_list(request: Request, user_id: int, values: dict[str, Any]) -> HTMLResponse:
    """各个位置的列表；有正在变化的状态时页面自己刷新。"""
    context, view = get_context(request), values["slots_view"]
    rows = await load_slot_rows(context, user_id, view, values["accounts"])
    statuses = {row.status for row in rows}
    return await render_page(
        request,
        QQ_LIST_TEMPLATE,
        {
            **values,
            "rows": rows,
            "first_vacant": next((row.ordinal for row in rows if row.status == QqRowStatus.VACANT), None),
            "is_any_online": bool(statuses & LOGGED_IN_ROW_STATUSES),
            "is_polling": view.queue_position is not None or bool(statuses & POLLED_ROW_STATUSES),
            "min_releasable_ordinal": MIN_RELEASABLE_ORDINAL,
            "snapshot": list_snapshot(context, view),
        },
    )


@router.get("/qq", response_class=HTMLResponse)
async def qq_page(
    request: Request,
    user: CurrentUserDep,
    slot: SlotParam = None,
    notice: Annotated[QqNotice | None, Query()] = None,
    device_notice: Annotated[QqDeviceNotice | None, Query()] = None,
    password_notice: Annotated[PasswordLoginNotice | None, Query()] = None,
    slot_notice: Annotated[QqSlotNotice | None, Query()] = None,
    account_notice: Annotated[QqAccountNotice | None, Query()] = None,
    retry_after: Annotated[int, Query(ge=0, le=PASSWORD_LOGIN_WINDOW_SECONDS)] = 0,
    step: Annotated[str, Query()] = "",
) -> HTMLResponse:
    """QQ 接入页：能接几个 QQ 时先列出各个位置，``slot`` 指明其中一个；只有一个位置时直接显示它。

    单个位置先按槽位状态分支，槽位可用时按「连接 LLBot → Auth Token → 选择登录设备 → 登录 → 完成」引导。
    ``step`` 用来回看已完成的某一步，只认枚举白名单里的取值；其他值（含超长的）一律忽略，不报错。
    带 ``device_notice`` 跳回时展开「选择登录设备」，好让用户看到切换结果。
    没有运行中槽位的用户不会向任何 LLBot 发请求。

    Raises:
        HTTPException: ``slot`` 指的位置上没有自己的槽位（404）。
    """
    context = get_context(request)
    view = await context.slots.views_for_user(user.id)
    values = {
        **await _account_values(request, user.id, view),
        "notice": notice,
        "slot_notice": slot_notice,
        "account_notice": account_notice,
        "proxy_problem": await _proxy_problem(request, user.id, slot_notice),
        "proxy_settings_path": PROXY_SETTINGS_PATH if slot_notice in PROXY_NOTICES else "",
    }
    if slot is None and has_slot_list(view):
        return await _render_slot_list(request, user.id, values)
    owned = pick_slot(view, slot) or UserSlotView(queue_position=view.queue_position, queue_length=view.queue_length)
    runtime = None if owned.slot_id is None else context.tenants.get(owned.slot_id)
    sidecar: SidecarStatus | None = None
    if owned.has_egress:
        sidecar = await context.slot_egress.sidecar_status(user.id, owned.ordinal)
    is_running = runtime is not None
    is_sidecar_stale = sidecar is not None and sidecar.is_stale(now_millis())
    values |= {
        **_slot_links(slot),
        "slot": owned,
        "account": next((item for item in values["accounts"] if item.ordinal == owned.ordinal and owned.ordinal), None),
        "sidecar": sidecar,
        "is_sidecar_stale": is_sidecar_stale,
        "sidecar_hint": SIDECAR_STATE_HINTS.get(sidecar.state, "") if sidecar is not None and sidecar.state else "",
    }
    panel = slot_panel(owned, is_running=is_running, is_sidecar_stale=is_sidecar_stale)
    if panel is not None or runtime is None:
        return await _render_slot_panel(request, panel or QqSlotPanel.STARTING, values, is_running=is_running)
    page = await load_qq_page(runtime)
    panel = llbot_panel(owned, page.login)
    if panel is not None:
        return await _render_slot_panel(request, panel, values, is_running=is_running, login=page.login)
    wizard = build_wizard(page.login, page.device, _requested_step(step, owned, device_notice))
    groups = await context.dashboard.list_groups(user.id) if wizard.current == QqWizardStep.DONE else []
    return await render_page(
        request,
        "qq.html",
        {
            **values,
            "view": page.login,
            "wizard": wizard,
            "is_receiving": runtime.is_connected,
            "duplicate_ordinal": runtime.duplicate_ordinal,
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
        },
    )


def _requested_step(step: str, owned: UserSlotView, device_notice: QqDeviceNotice | None) -> QqWizardStep | None:
    """要回看哪一步；取值不在白名单里、或用户不该接触的步骤一律忽略。"""
    requested = QqWizardStep(step) if step in QqWizardStep else None
    if requested is None and device_notice is not None:
        # 切换设备类型的结果显示在「选择登录设备」这一步里，跳回来时展开它
        return QqWizardStep.DEVICE
    if requested == QqWizardStep.CONNECT and not owned.is_legacy:
        # 「连接 LLBot」这一步里只有管理口令，非 0 号槽位的用户不接触它
        return None
    return requested


@router.get("/qq/status")
async def qq_status(runtime: TenantRuntimeDep) -> JSONResponse:
    """当前阶段，供页面轮询：阶段变化（Token 校验完成、扫码成功等）时页面自动刷新。"""
    stage = await runtime.qq_login.current_stage()
    return JSONResponse({"stage": stage.value}, headers={"Cache-Control": "no-store"})


@router.post(SLOT_REQUEST_ROUTE)
async def request_qq_slot(request: Request, csrf: CsrfField, user: CurrentUserDep) -> RedirectResponse:
    """开通 QQ 接入（或再接一个）：有空闲槽位就在后台分配，没有就排队。按用户冷却。"""
    verify_csrf(request, csrf)
    if not slot_request_limiter.try_acquire(str(user.id)):
        return _slot_redirect(None, QqSlotNotice.TOO_FREQUENT)
    try:
        outcome = await get_context(request).slots.request_slot(user.id)
    except HostedSlotsClosedError:
        return _account_redirect(QqAccountNotice.HOSTED_CLOSED)
    except InvalidInputError:
        # 具体原因不放进地址栏，由页面按当前设置现查
        return _slot_redirect(None, QqSlotNotice.PROXY_UNSUPPORTED)
    return _slot_redirect(None, REQUEST_NOTICES[outcome])


@router.post(SLOT_CANCEL_ROUTE)
async def cancel_qq_slot_request(request: Request, csrf: CsrfField, user: CurrentUserDep) -> RedirectResponse:
    """取消排队。"""
    verify_csrf(request, csrf)
    is_cancelled = await get_context(request).slots.cancel_request(user.id)
    return _slot_redirect(None, QqSlotNotice.CANCELLED if is_cancelled else QqSlotNotice.NOT_QUEUED)


@router.post(SLOT_RESUME_ROUTE)
async def resume_qq_slot(
    request: Request, csrf: CsrfField, user: CurrentUserDep, owned: UserSlotDep, slot: SlotParam = None
) -> RedirectResponse:
    """恢复自己暂停的槽位；不是暂停状态时只给提示。按位置冷却：失败后连点会反复启停实例。"""
    verify_csrf(request, csrf)
    ordinal = None if owned is None else owned.ordinal
    if not slot_request_limiter.try_acquire(f"{user.id}:{ordinal}"):
        return _slot_redirect(slot, QqSlotNotice.TOO_FREQUENT)
    try:
        await get_context(request).slots.resume(user.id, ordinal)
    except InvalidInputError:
        return _slot_redirect(slot, QqSlotNotice.NOT_SUSPENDED)
    except SlotBusyError:
        return _slot_redirect(slot, QqSlotNotice.SLOT_BUSY)
    except (LlbotError, TimeoutError) as e:
        logger.warning("qq slot resume failed, user_id=%d, error=%s", user.id, type(e).__name__)
        if isinstance(e, SlotOperationError) and e.is_egress_failure:
            return _slot_redirect(slot, QqSlotNotice.RESUME_EGRESS_FAILED)
        return _slot_redirect(slot, QqSlotNotice.RESUME_FAILED)
    return _slot_redirect(slot, QqSlotNotice.RESUMED)


@router.post(SLOT_RELEASE_ROUTE)
async def release_qq_slot(
    request: Request,
    csrf: CsrfField,
    user: CurrentUserDep,
    owned: UserSlotDep,
    slot: Annotated[int, Query(alias=SLOT_PARAM, ge=MIN_RELEASABLE_ORDINAL, le=MAX_ACCOUNT_SLOTS)],
    confirm: CheckboxField = "",
) -> RedirectResponse:
    """主动释放第 2、3 个位置：退出 QQ 并清掉槽位里的登录会话。地址必须带 ``slot``，且须勾选确认。"""
    verify_csrf(request, csrf)
    if confirm != CHECKBOX_ON:
        return _account_redirect(QqAccountNotice.RELEASE_CONFIRM_REQUIRED)
    if not account_edit_limiter.try_acquire(str(user.id)):
        return _account_redirect(QqAccountNotice.TOO_FREQUENT)
    try:
        await get_context(request).slots.release(user.id, slot)
    except InvalidInputError:
        return _account_redirect(QqAccountNotice.RELEASE_REFUSED)
    return _account_redirect(QqAccountNotice.RELEASED)


@router.get(SLOT_STATUS_ROUTE)
async def qq_slot_status(request: Request, user: CurrentUserDep, slot: SlotParam = None) -> JSONResponse:
    """自己的槽位状态与排队位置，供页面轮询：分配、恢复完成或排队前移时页面自动刷新。

    与 ``/qq`` 同样分支：能接几个 QQ 而没带 ``slot`` 时，返回列表页比对的内容。
    """
    context = get_context(request)
    view = await context.slots.views_for_user(user.id)
    if slot is None and has_slot_list(view):
        content = list_snapshot(context, view)
    else:
        owned = pick_slot(view, slot) or UserSlotView(
            queue_position=view.queue_position, queue_length=view.queue_length
        )
        is_running = owned.slot_id is not None and context.tenants.get(owned.slot_id) is not None
        content = slot_snapshot(owned, is_running=is_running)
    return JSONResponse(content, headers={"Cache-Control": "no-store"})


async def require_legacy_slot(request: Request, user: CurrentUserDep, slot: SlotParam = None) -> None:
    """依赖：当前用户占着 0 号槽位；带了 ``slot`` 时，那个位置就是 0 号。

    Raises:
        HTTPException: 没有槽位，或占的是别的槽位（404，与路由不存在一样）。
    """
    view = await get_context(request).slots.views_for_user(user.id)
    if not any(item.is_legacy and slot in (None, item.ordinal) for item in view.slots):
        raise HTTPException(HTTP_NOT_FOUND)


TokenField = Annotated[str, Form(max_length=MAX_AUTH_TOKEN_LENGTH)]


async def _is_any_logged_in(runtimes: tuple[TenantRuntime, ...]) -> bool:
    """有没有 QQ 正登录着；连不上的 LLBot 当作没登录，它的 Token 会等恢复后再下发。"""
    stages = await asyncio.gather(*(runtime.qq_login.current_stage() for runtime in runtimes))
    return QqLoginStage.ONLINE in stages


@router.post(QQ_TOKEN_ROUTE)
async def submit_auth_token(
    request: Request,
    csrf: CsrfField,
    user: CurrentUserDep,
    auth_token: TokenField = "",
    confirm_replace: CheckboxField = "",
) -> RedirectResponse:
    """保存（或更换）账号的 Auth Token，并逐个交给名下的 LLBot 校验。有 QQ 登录着时须勾选确认。"""
    verify_csrf(request, csrf)
    context = get_context(request)
    if not (await context.slots.views_for_user(user.id)).slots:
        return redirect(NO_RUNTIME_LOCATION)
    try:
        form = SecretTokenForm(value=auth_token)
    except ValidationError:
        return _qq_redirect(None, QqNotice.INVALID)
    if confirm_replace != CHECKBOX_ON and await _is_any_logged_in(context.tenants.for_user(user.id)):
        return _qq_redirect(None, QqNotice.CONFIRM_REQUIRED)
    if not token_submit_limiter.try_acquire(str(user.id)):
        return _account_redirect(QqAccountNotice.TOO_FREQUENT)
    if await context.qq_tokens.save(user.id, form.value):
        return _account_redirect(QqAccountNotice.TOKEN_PENDING)
    return _qq_redirect(None, QqNotice.TOKEN_SUBMITTED)


@router.post(QQ_TOKEN_CLEAR_ROUTE)
async def clear_auth_token(request: Request, csrf: CsrfField, user: CurrentUserDep) -> RedirectResponse:
    """删掉 note-cue 里保存的 Auth Token；已经下发到槽位里的不动。"""
    verify_csrf(request, csrf)
    if not account_edit_limiter.try_acquire(str(user.id)):
        return _account_redirect(QqAccountNotice.TOO_FREQUENT)
    await get_context(request).qq_tokens.clear(user.id)
    return _account_redirect(QqAccountNotice.TOKEN_CLEARED)


@router.post(QQ_LABEL_ROUTE)
async def rename_qq(
    request: Request,
    csrf: CsrfField,
    user: CurrentUserDep,
    seq: Annotated[int, Form(alias=QQ_PARAM, ge=MIN_QQ_SEQ, le=MAX_QQ_SEQ)],
    label: Annotated[str, Form(max_length=MAX_QQ_LABEL_LENGTH)] = "",
) -> RedirectResponse:
    """改一个 QQ 的备注名；留空表示恢复成「QQ 1」。

    Raises:
        HTTPException: 编号不存在或不是自己的（404）。
    """
    verify_csrf(request, csrf)
    if not account_edit_limiter.try_acquire(str(user.id)):
        return _account_redirect(QqAccountNotice.TOO_FREQUENT)
    try:
        await get_context(request).user_qqs.rename(user.id, seq, label)
    except QqNotFoundError as e:
        raise HTTPException(HTTP_NOT_FOUND) from e
    except InvalidInputError:
        return _account_redirect(QqAccountNotice.LABEL_INVALID)
    return _account_redirect(QqAccountNotice.LABEL_SAVED)


@router.post(QQ_OWNERSHIP_ROUTE)
async def set_qq_ownership(
    request: Request,
    csrf: CsrfField,
    user: CurrentUserDep,
    seq: Annotated[int, Form(alias=QQ_PARAM, ge=MIN_QQ_SEQ, le=MAX_QQ_SEQ)],
    disowned: CheckboxField = "",
) -> RedirectResponse:
    """把一个停用的 QQ 标为「不再是我的号」（``disowned=on``），或改回来。只影响之后的「@我」判断。

    Raises:
        HTTPException: 编号不存在或不是自己的（404）。
    """
    verify_csrf(request, csrf)
    if not account_edit_limiter.try_acquire(str(user.id)):
        return _account_redirect(QqAccountNotice.TOO_FREQUENT)
    is_disowned = disowned == CHECKBOX_ON
    try:
        is_changed = await get_context(request).user_qqs.set_disowned(user.id, seq, is_disowned)
    except QqNotFoundError as e:
        raise HTTPException(HTTP_NOT_FOUND) from e
    if not is_changed:
        return _account_redirect(QqAccountNotice.OWNERSHIP_REFUSED)
    return _account_redirect(QqAccountNotice.DISOWNED if is_disowned else QqAccountNotice.RECLAIMED)


@router.post("/qq/password", dependencies=[Depends(require_legacy_slot)])
async def update_llbot_password(
    request: Request, csrf: CsrfField, slot: SlotParam = None, password: TokenField = ""
) -> RedirectResponse:
    """填写或更换 LLBot 管理口令，加密保存；优先于自动读取的口令文件。锁定期间也可保存，解锁后才发送。"""
    verify_csrf(request, csrf)
    try:
        form = SecretTokenForm(value=password)
    except ValidationError:
        return _qq_redirect(slot, QqNotice.INVALID)
    await get_context(request).gateways.password_store(LEGACY_SLOT_ID).update_password(form.value)
    return _qq_redirect(slot, QqNotice.PASSWORD_SAVED)


@router.post("/qq/password/clear", dependencies=[Depends(require_legacy_slot)])
async def clear_llbot_password(request: Request, csrf: CsrfField, slot: SlotParam = None) -> RedirectResponse:
    """清除看板保存的管理口令（包括解不开的密文），改用自动读取 LLBot 的口令文件。"""
    verify_csrf(request, csrf)
    await get_context(request).gateways.password_store(LEGACY_SLOT_ID).clear_password()
    return _qq_redirect(slot, QqNotice.PASSWORD_CLEARED)


@router.post("/qq/qrcode/refresh")
async def refresh_qrcode(
    request: Request, csrf: CsrfField, runtime: TenantRuntimeDep, slot: SlotParam = None
) -> RedirectResponse:
    """换一张登录二维码。"""
    verify_csrf(request, csrf)
    try:
        await runtime.qq_login.refresh_qrcode()
    except LlbotError:
        return _qq_redirect(slot, QqNotice.LLBOT_FAILED)
    return _qq_redirect(slot, QqNotice.QRCODE_REFRESHED)


@router.post("/qq/quick-login")
async def quick_login(
    request: Request,
    csrf: CsrfField,
    runtime: TenantRuntimeDep,
    index: Annotated[int, Form(ge=0, lt=MAX_QUICK_LOGIN_ACCOUNTS)],
    slot: SlotParam = None,
) -> RedirectResponse:
    """用登录过的账号免扫码登录。页面只提交序号，不提交 QQ 号。"""
    verify_csrf(request, csrf)
    try:
        await runtime.qq_login.quick_login(index)
    except InvalidInputError:
        return _qq_redirect(slot, QqNotice.INVALID)
    except LlbotError:
        return _qq_redirect(slot, QqNotice.LLBOT_FAILED)
    return _qq_redirect(slot, QqNotice.QUICK_LOGIN_STARTED)


@router.post("/qq/logout")
async def logout_qq(
    request: Request, csrf: CsrfField, user: CurrentUserDep, runtime: TenantRuntimeDep, slot: SlotParam = None
) -> RedirectResponse:
    """退出当前 QQ 账号，之后可以扫码登录其他账号；它的历史保留，标为已停用。"""
    verify_csrf(request, csrf)
    user_qqs = get_context(request).user_qqs
    user_qq_id = await user_qqs.bound_account_id(runtime.slot_id, user.id)
    try:
        await runtime.qq_login.logout()
    except LlbotError:
        return _qq_redirect(slot, QqNotice.LLBOT_FAILED)
    if user_qq_id is not None:
        await user_qqs.unbind_slot(runtime.slot_id, user.id, user_qq_id)
    return _qq_redirect(slot, QqNotice.LOGGED_OUT)
