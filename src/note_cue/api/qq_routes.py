"""QQ 接入页。

第一期只有 owner 能接 QQ：其他用户打开 ``/qq`` 看到说明页，``/qq`` 下的操作与轮询接口返回 403。
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import ValidationError

from note_cue.api.deps import get_context
from note_cue.api.forms import (
    SecretTokenForm,
)
from note_cue.api.qq_device_routes import is_qq_operator, load_qq_page, require_qq_access
from note_cue.api.render import (
    CsrfField,
    redirect,
    render_page,
)
from note_cue.api.security import (
    CurrentUserDep,
    require_login,
    verify_csrf,
)
from note_cue.consts.group_consts import GroupTier
from note_cue.consts.llbot_consts import MAX_AUTH_TOKEN_LENGTH, MAX_QUICK_LOGIN_ACCOUNTS, QQ_STATUS_POLL_SECONDS
from note_cue.consts.qq_device_consts import (
    DEVICE_CONFIRM_VALUE,
    MAX_CAPTCHA_FIELD_LENGTH,
    MAX_NEW_DEVICE_SIG_LENGTH,
    MAX_QQ_PASSWORD_LENGTH,
    PASSWORD_LOGIN_WINDOW_SECONDS,
    PasswordLoginNotice,
    QqDeviceNotice,
)
from note_cue.consts.qq_wizard_consts import QqWizardStep
from note_cue.consts.web_consts import (
    CHECKBOX_ON,
    NavKey,
    QqNotice,
)
from note_cue.labels import TOKEN_VALIDATION_LABELS, WEBUI_PASSWORD_SOURCE_LABELS
from note_cue.manager.llbot_client import LlbotError
from note_cue.service.errors import InvalidInputError
from note_cue.service.qq_login_service import ReplaceConfirmationRequiredError, build_wizard

router = APIRouter()
page_router = APIRouter(dependencies=[Depends(require_login)])
"""``/qq`` 页面本身：登录即可打开，非 owner 看到说明页。"""
protected = APIRouter(dependencies=[Depends(require_login), Depends(require_qq_access)])
"""``/qq`` 下的操作与轮询接口：只有 owner 可用。"""
QQ_UNAVAILABLE_TEMPLATE = "_qq_unavailable.html"
CHECKBOX_LENGTH = len(CHECKBOX_ON)
CheckboxField = Annotated[str, Form(max_length=CHECKBOX_LENGTH)]


def _qq_redirect(notice: QqNotice) -> RedirectResponse:
    return redirect(f"/qq?notice={notice.value}")


@page_router.get("/qq", response_class=HTMLResponse)
async def qq_page(
    request: Request,
    user: CurrentUserDep,
    notice: Annotated[QqNotice | None, Query()] = None,
    device_notice: Annotated[QqDeviceNotice | None, Query()] = None,
    password_notice: Annotated[PasswordLoginNotice | None, Query()] = None,
    retry_after: Annotated[int, Query(ge=0, le=PASSWORD_LOGIN_WINDOW_SECONDS)] = 0,
    step: Annotated[str, Query()] = "",
) -> HTMLResponse:
    """QQ 接入页：按「连接 LLBot → Auth Token → 选择登录设备 → 登录 → 完成」引导，只展开当前这一步。

    ``step`` 用来回看已完成的某一步，只认枚举白名单里的取值；其他值（含超长的）一律忽略，不报错。
    带 ``device_notice`` 跳回时展开「选择登录设备」，好让用户看到切换结果。
    初始 owner 以外的用户（含转让后的新 owner）只看到说明页，不向 LLBot 发任何请求。
    """
    if not is_qq_operator(request, user):
        return await render_page(request, QQ_UNAVAILABLE_TEMPLATE, {"nav": NavKey.QQ})
    context = get_context(request)
    page = await load_qq_page(context)
    requested = QqWizardStep(step) if step in QqWizardStep else None
    if requested is None and device_notice is not None:
        # 切换设备类型的结果显示在「选择登录设备」这一步里，跳回来时展开它
        requested = QqWizardStep.DEVICE
    wizard = build_wizard(page.login, page.device, requested)
    groups = await context.dashboard.list_groups(user.id) if wizard.current == QqWizardStep.DONE else []
    return await render_page(
        request,
        "qq.html",
        {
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
            "nav": NavKey.QQ,
        },
    )


@protected.get("/qq/status")
async def qq_status(request: Request) -> JSONResponse:
    """当前阶段，供页面轮询：阶段变化（Token 校验完成、扫码成功等）时页面自动刷新。"""
    stage = await get_context(request).qq_login.current_stage()
    return JSONResponse({"stage": stage.value}, headers={"Cache-Control": "no-store"})


TokenField = Annotated[str, Form(max_length=MAX_AUTH_TOKEN_LENGTH)]


@protected.post("/qq/token")
async def submit_auth_token(
    request: Request, csrf: CsrfField, auth_token: TokenField = "", confirm_replace: CheckboxField = ""
) -> RedirectResponse:
    """把 Auth Token 交给 LLBot 保存并校验（首次填写或更换）；note-cue 不保存它。已登录时须勾选确认。"""
    verify_csrf(request, csrf)
    try:
        form = SecretTokenForm(value=auth_token)
    except ValidationError:
        return _qq_redirect(QqNotice.INVALID)
    try:
        await get_context(request).qq_login.submit_auth_token(form.value, confirm_replace == CHECKBOX_ON)
    except ReplaceConfirmationRequiredError:
        return _qq_redirect(QqNotice.CONFIRM_REQUIRED)
    except LlbotError:
        return _qq_redirect(QqNotice.LLBOT_FAILED)
    return _qq_redirect(QqNotice.TOKEN_SUBMITTED)


@protected.post("/qq/password")
async def update_llbot_password(request: Request, csrf: CsrfField, password: TokenField = "") -> RedirectResponse:
    """填写或更换 LLBot 管理口令，加密保存；优先于自动读取的口令文件。锁定期间也可保存，解锁后才发送。"""
    verify_csrf(request, csrf)
    try:
        form = SecretTokenForm(value=password)
    except ValidationError:
        return _qq_redirect(QqNotice.INVALID)
    await get_context(request).system_settings.update_llbot_password(form.value)
    return _qq_redirect(QqNotice.PASSWORD_SAVED)


@protected.post("/qq/password/clear")
async def clear_llbot_password(request: Request, csrf: CsrfField) -> RedirectResponse:
    """清除看板保存的管理口令（包括解不开的密文），改用自动读取 LLBot 的口令文件。"""
    verify_csrf(request, csrf)
    await get_context(request).system_settings.clear_llbot_password()
    return _qq_redirect(QqNotice.PASSWORD_CLEARED)


@protected.post("/qq/qrcode/refresh")
async def refresh_qrcode(request: Request, csrf: CsrfField) -> RedirectResponse:
    """换一张登录二维码。"""
    verify_csrf(request, csrf)
    try:
        await get_context(request).qq_login.refresh_qrcode()
    except LlbotError:
        return _qq_redirect(QqNotice.LLBOT_FAILED)
    return _qq_redirect(QqNotice.QRCODE_REFRESHED)


@protected.post("/qq/quick-login")
async def quick_login(
    request: Request,
    csrf: CsrfField,
    index: Annotated[int, Form(ge=0, lt=MAX_QUICK_LOGIN_ACCOUNTS)],
) -> RedirectResponse:
    """用登录过的账号免扫码登录。页面只提交序号，不提交 QQ 号。"""
    verify_csrf(request, csrf)
    try:
        await get_context(request).qq_login.quick_login(index)
    except InvalidInputError:
        return _qq_redirect(QqNotice.INVALID)
    except LlbotError:
        return _qq_redirect(QqNotice.LLBOT_FAILED)
    return _qq_redirect(QqNotice.QUICK_LOGIN_STARTED)


@protected.post("/qq/logout")
async def logout_qq(request: Request, csrf: CsrfField) -> RedirectResponse:
    """退出当前 QQ 账号，之后可以扫码登录其他账号。"""
    verify_csrf(request, csrf)
    try:
        await get_context(request).qq_login.logout()
    except LlbotError:
        return _qq_redirect(QqNotice.LLBOT_FAILED)
    return _qq_redirect(QqNotice.LOGGED_OUT)


router.include_router(page_router)
router.include_router(protected)
