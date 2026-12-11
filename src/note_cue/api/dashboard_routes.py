"""看板页面：登录、事务列表、详情与反馈、群分级管理、运行设置、QQ 接入。全部页面服务端渲染。"""

from typing import Annotated

from fastapi import APIRouter, Depends, Form, Path, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import ValidationError

from note_cue.api.deps import get_context
from note_cue.api.forms import (
    BarkSettingsForm,
    CorrectionForm,
    LlmSettingsForm,
    MailSettingsForm,
    SecretTokenForm,
    SmtpSettingsForm,
)
from note_cue.api.security import (
    CooldownLimiter,
    LoginRateLimiter,
    require_login,
    secret_equals,
    start_session,
    verify_csrf,
)
from note_cue.consts.group_consts import GroupTier
from note_cue.consts.item_consts import FeedbackVerdict, ItemStatus
from note_cue.consts.llbot_consts import MAX_AUTH_TOKEN_LENGTH, MAX_QUICK_LOGIN_ACCOUNTS, QQ_STATUS_POLL_SECONDS
from note_cue.consts.notify_consts import NotifyChannel, SmtpSecurity
from note_cue.consts.setting_consts import (
    MAX_EMAIL_LENGTH,
    MAX_HOSTNAME_LENGTH,
    MAX_MAIL_TEMPLATE_LENGTH,
    MAX_MODEL_NAME_LENGTH,
    MAX_SECRET_LENGTH,
    MAX_URL_LENGTH,
)
from note_cue.consts.web_consts import (
    CHECKBOX_ON,
    CSRF_FORM_FIELD,
    DEFAULT_PAGE_SIZE,
    MAIL_PREVIEW_CSP,
    MAX_PAGE_NUMBER,
    MAX_PAGE_SIZE,
    MAX_PASSWORD_LENGTH,
    TEST_ACTION_COOLDOWN_SECONDS,
    ItemSortField,
    NavKey,
    QqNotice,
    SettingsNotice,
)
from note_cue.dao.item_dao import ItemQuery
from note_cue.manager.llbot_client import LlbotError
from note_cue.model.schemas import MAX_GROUP_ID, MIN_GROUP_ID
from note_cue.service.classify_service import LlmCheckResult
from note_cue.service.errors import InvalidInputError, ItemNotFoundError
from note_cue.service.mail_template_service import (
    MailTemplateError,
    default_template,
    render_template,
    sample_context,
)

router = APIRouter()
protected = APIRouter(dependencies=[Depends(require_login)])
login_limiter = LoginRateLimiter()
test_mail_limiter = CooldownLimiter(TEST_ACTION_COOLDOWN_SECONDS)
test_bark_limiter = CooldownLimiter(TEST_ACTION_COOLDOWN_SECONDS)
test_llm_limiter = CooldownLimiter(TEST_ACTION_COOLDOWN_SECONDS)
CHECKBOX_LENGTH = len(CHECKBOX_ON)
NUMBER_FIELD_LENGTH = 16
LLM_CHECK_NOTICES = {
    LlmCheckResult.OK: SettingsNotice.LLM_TEST_OK,
    LlmCheckResult.NOT_CONFIGURED: SettingsNotice.LLM_TEST_SKIPPED,
    LlmCheckResult.FAILED: SettingsNotice.LLM_TEST_FAILED,
}

HTTP_SEE_OTHER = 303
HTTP_BAD_REQUEST = 400
HTTP_UNAUTHORIZED = 401
HTTP_NOT_FOUND = 404
HTTP_TOO_MANY_REQUESTS = 429
MAX_ITEM_ID = 2**31 - 1
UNKNOWN_CLIENT = "unknown"
CsrfField = Annotated[str, Form(alias=CSRF_FORM_FIELD, max_length=MAX_PASSWORD_LENGTH)]


def _render(request: Request, name: str, context: dict | None = None, status_code: int = 200) -> HTMLResponse:
    values = {"onebot_connected": get_context(request).sync.is_connected, **(context or {})}
    return request.app.state.templates.TemplateResponse(request, name, values, status_code=status_code)


def _redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=HTTP_SEE_OTHER)


@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request) -> HTMLResponse:
    """登录页。"""
    return _render(request, "login.html")


@router.post("/login", response_class=HTMLResponse)
async def login(
    request: Request,
    csrf: CsrfField,
    password: Annotated[str, Form(max_length=MAX_PASSWORD_LENGTH)],
) -> Response:
    """校验口令；同一来源连续失败过多会被暂时锁定。"""
    verify_csrf(request, csrf)
    client = request.client.host if request.client else UNKNOWN_CLIENT
    if login_limiter.is_locked(client):
        return _render(request, "login.html", {"error": "失败次数过多，请稍后再试"}, HTTP_TOO_MANY_REQUESTS)
    expected = get_context(request).settings.dashboard_password.get_secret_value()
    if not secret_equals(password, expected):
        login_limiter.record_failure(client)
        return _render(request, "login.html", {"error": "口令错误"}, HTTP_UNAUTHORIZED)
    login_limiter.reset(client)
    start_session(request)
    return _redirect("/")


@protected.post("/logout")
async def logout(request: Request, csrf: CsrfField) -> RedirectResponse:
    """退出登录。"""
    verify_csrf(request, csrf)
    request.session.clear()
    return _redirect("/login")


@protected.get("/", response_class=HTMLResponse)
async def item_list(
    request: Request,
    status: Annotated[ItemStatus | None, Query()] = None,
    sort: Annotated[ItemSortField, Query()] = ItemSortField.CREATED,
    page: Annotated[int, Query(ge=1, le=MAX_PAGE_NUMBER)] = 1,
    page_size: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = DEFAULT_PAGE_SIZE,
) -> HTMLResponse:
    """事务列表，支持按状态筛选、白名单字段排序与分页。"""
    context = get_context(request)
    items, total = await context.dashboard.list_items(ItemQuery(status, sort, page, page_size))
    page_count = max(1, (total + page_size - 1) // page_size)
    return _render(
        request,
        "items.html",
        {
            "items": items,
            "total": total,
            "page": page,
            "page_count": page_count,
            "page_size": page_size,
            "status": status,
            "sort": sort,
            "statuses": list(ItemStatus),
            "sorts": list(ItemSortField),
            "stats": await context.dashboard.stats(),
            "nav": NavKey.ITEMS,
        },
    )


@protected.get("/items/{item_id}", response_class=HTMLResponse)
async def item_detail(request: Request, item_id: Annotated[int, Path(ge=1, le=MAX_ITEM_ID)]) -> HTMLResponse:
    """事务详情：字段、来源消息溯源、反馈表单、推送记录。"""
    try:
        detail = await get_context(request).dashboard.item_detail(item_id)
    except ItemNotFoundError:
        return _render(request, "error.html", {"message": "事务不存在"}, HTTP_NOT_FOUND)
    return _render(request, "item_detail.html", {"detail": detail, "item": detail.item, "nav": NavKey.ITEMS})


@protected.post("/items/{item_id}/feedback")
async def submit_feedback(
    request: Request,
    item_id: Annotated[int, Path(ge=1, le=MAX_ITEM_ID)],
    csrf: CsrfField,
    verdict: Annotated[FeedbackVerdict, Form()],
    title: Annotated[str, Form(max_length=MAX_PASSWORD_LENGTH)] = "",
    start_time: Annotated[str, Form(max_length=MAX_PASSWORD_LENGTH)] = "",
    deadline: Annotated[str, Form(max_length=MAX_PASSWORD_LENGTH)] = "",
    location: Annotated[str, Form(max_length=MAX_PASSWORD_LENGTH)] = "",
    action_required: Annotated[str, Form(max_length=MAX_PASSWORD_LENGTH)] = "",
) -> Response:
    """提交反馈：相关 / 无关 / 纠正字段。"""
    verify_csrf(request, csrf)
    context = get_context(request)
    correction = None
    if verdict == FeedbackVerdict.CORRECTED:
        try:
            form = CorrectionForm(
                title=title,
                start_time=start_time,
                deadline=deadline,
                location=location,
                action_required=action_required,
            )
        except ValidationError:
            return _render(request, "error.html", {"message": "纠正内容不合法"}, HTTP_BAD_REQUEST)
        correction = form.to_correction(context.settings.tz)
    try:
        await context.feedback.submit(item_id, verdict, correction)
    except ItemNotFoundError:
        return _render(request, "error.html", {"message": "事务不存在"}, HTTP_NOT_FOUND)
    return _redirect(f"/items/{item_id}")


@protected.get("/groups", response_class=HTMLResponse)
async def group_list(request: Request) -> HTMLResponse:
    """群分级管理页。"""
    groups = await get_context(request).dashboard.list_groups()
    return _render(request, "groups.html", {"groups": groups, "tiers": list(GroupTier), "nav": NavKey.GROUPS})


@protected.post("/groups/{group_id}/tier")
async def update_group_tier(
    request: Request,
    group_id: Annotated[int, Path(ge=MIN_GROUP_ID, le=MAX_GROUP_ID)],
    csrf: CsrfField,
    tier: Annotated[GroupTier, Form()],
) -> Response:
    """修改群分级。"""
    verify_csrf(request, csrf)
    try:
        await get_context(request).dashboard.update_group_tier(group_id, tier)
    except InvalidInputError:
        return _render(request, "error.html", {"message": "群不存在"}, HTTP_NOT_FOUND)
    return _redirect("/groups")


def _settings_redirect(notice: SettingsNotice) -> RedirectResponse:
    return _redirect(f"/settings?notice={notice.value}")


@protected.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request, notice: Annotated[SettingsNotice | None, Query()] = None) -> HTMLResponse:
    """设置页：模型、邮件、Bark 的参数，以及最近的邮件发送记录。密钥只显示来源，不回显内容。"""
    return await _render_settings(request, notice)


async def _render_settings(
    request: Request,
    notice: SettingsNotice | None,
    template_draft: str | None = None,
    template_error: str = "",
) -> HTMLResponse:
    context = get_context(request)
    saved_template = await context.app_settings.get_mail_template()
    return _render(
        request,
        "settings.html",
        {
            "mail_template": template_draft if template_draft is not None else saved_template or default_template(),
            "is_custom_template": bool(saved_template.strip()),
            "template_error": template_error,
            "overview": await context.app_settings.overview(),
            "mail_logs": await context.app_settings.list_recent_mail_logs(),
            "smtp_securities": list(SmtpSecurity),
            "notice": notice,
            "limits": {
                "email": MAX_EMAIL_LENGTH,
                "url": MAX_URL_LENGTH,
                "hostname": MAX_HOSTNAME_LENGTH,
                "model": MAX_MODEL_NAME_LENGTH,
                "secret": MAX_SECRET_LENGTH,
                "template": MAX_MAIL_TEMPLATE_LENGTH,
            },
            "nav": NavKey.SETTINGS,
        },
    )


CheckboxField = Annotated[str, Form(max_length=CHECKBOX_LENGTH)]
SecretField = Annotated[str, Form(max_length=MAX_SECRET_LENGTH)]


@protected.post("/settings/llm")
async def update_llm_settings(
    request: Request,
    csrf: CsrfField,
    base_url: Annotated[str, Form(max_length=MAX_URL_LENGTH)],
    model: Annotated[str, Form(max_length=MAX_MODEL_NAME_LENGTH)],
    daily_budget_usd: Annotated[str, Form(max_length=NUMBER_FIELD_LENGTH)],
    api_key: SecretField = "",
    clear_api_key: CheckboxField = "",
) -> RedirectResponse:
    """保存模型设置。API Key 留空保持不变，勾选清除则删除看板上保存的 Key。"""
    verify_csrf(request, csrf)
    try:
        form = LlmSettingsForm(
            base_url=base_url,
            model=model,
            daily_budget_usd=daily_budget_usd,
            api_key=api_key,
            should_clear_api_key=clear_api_key == CHECKBOX_ON,
        )
    except ValidationError:
        return _settings_redirect(SettingsNotice.INVALID)
    await get_context(request).app_settings.update_llm_settings(form.to_update())
    return _settings_redirect(SettingsNotice.SAVED)


@protected.post("/settings/llm/test")
async def test_llm(request: Request, csrf: CsrfField) -> RedirectResponse:
    """用当前设置发一个极短的模型请求；有冷却时间。"""
    verify_csrf(request, csrf)
    if not test_llm_limiter.try_acquire():
        return _settings_redirect(SettingsNotice.COOLDOWN)
    result = await get_context(request).classify.check_connection()
    return _settings_redirect(LLM_CHECK_NOTICES[result])


@protected.post("/settings/mail")
async def update_mail_settings(
    request: Request,
    csrf: CsrfField,
    mail_to: Annotated[str, Form(max_length=MAX_EMAIL_LENGTH)] = "",
    enabled: CheckboxField = "",
) -> RedirectResponse:
    """保存邮件收件地址与开关。"""
    verify_csrf(request, csrf)
    try:
        form = MailSettingsForm(mail_to=mail_to, is_enabled=enabled == CHECKBOX_ON)
    except ValidationError:
        return _settings_redirect(SettingsNotice.INVALID)
    await get_context(request).app_settings.update_mail_settings(form.mail_to, form.is_enabled)
    return _settings_redirect(SettingsNotice.SAVED)


@protected.post("/settings/smtp")
async def update_smtp_settings(
    request: Request,
    csrf: CsrfField,
    smtp_host: Annotated[str, Form(max_length=MAX_HOSTNAME_LENGTH)] = "",
    smtp_port: Annotated[str, Form(max_length=NUMBER_FIELD_LENGTH)] = "",
    smtp_security: Annotated[str, Form(max_length=MAX_HOSTNAME_LENGTH)] = "",
    smtp_user: Annotated[str, Form(max_length=MAX_EMAIL_LENGTH)] = "",
    smtp_password: SecretField = "",
    clear_smtp_password: CheckboxField = "",
) -> RedirectResponse:
    """保存 SMTP 设置。授权码留空保持不变。"""
    verify_csrf(request, csrf)
    try:
        form = SmtpSettingsForm(
            host=smtp_host,
            port=smtp_port,
            security=smtp_security,
            user=smtp_user,
            password=smtp_password,
            should_clear_password=clear_smtp_password == CHECKBOX_ON,
        )
    except ValidationError:
        return _settings_redirect(SettingsNotice.INVALID)
    await get_context(request).app_settings.update_smtp_settings(form.to_update())
    return _settings_redirect(SettingsNotice.SAVED)


@protected.post("/settings/mail/test")
async def send_test_mail(request: Request, csrf: CsrfField) -> RedirectResponse:
    """给当前收件地址发一封测试邮件；有冷却时间，不能连续触发。"""
    verify_csrf(request, csrf)
    if not test_mail_limiter.try_acquire():
        return _settings_redirect(SettingsNotice.COOLDOWN)
    context = get_context(request)
    is_ready = await context.app_settings.get_smtp_config() is not None
    if not is_ready or await context.app_settings.current_recipient() is None:
        return _settings_redirect(SettingsNotice.MAIL_TEST_SKIPPED)
    is_sent = await context.notify.send_test(NotifyChannel.EMAIL)
    return _settings_redirect(SettingsNotice.MAIL_TEST_SENT if is_sent else SettingsNotice.MAIL_TEST_FAILED)


TemplateField = Annotated[str, Form(max_length=MAX_MAIL_TEMPLATE_LENGTH)]


@protected.post("/settings/mail/template", response_model=None)
async def update_mail_template(
    request: Request, csrf: CsrfField, template: TemplateField = ""
) -> RedirectResponse | HTMLResponse:
    """保存 HTML 邮件模板。先用示例数据在沙箱里渲染一遍，出错则不保存并把错误和草稿留在页面上。"""
    verify_csrf(request, csrf)
    context = get_context(request)
    try:
        render_template(template, sample_context(context.settings.tz))
    except MailTemplateError as exc:
        return await _render_settings(request, SettingsNotice.TEMPLATE_INVALID, template, str(exc))
    is_default = template.strip() == default_template().strip()
    await context.app_settings.update_mail_template("" if is_default else template)
    return _settings_redirect(SettingsNotice.SAVED)


@protected.post("/settings/mail/template/reset")
async def reset_mail_template(request: Request, csrf: CsrfField) -> RedirectResponse:
    """恢复默认 HTML 邮件模板。"""
    verify_csrf(request, csrf)
    await get_context(request).app_settings.update_mail_template("")
    return _settings_redirect(SettingsNotice.TEMPLATE_RESET)


@protected.post("/settings/mail/template/preview")
async def preview_mail_template(request: Request, csrf: CsrfField, template: TemplateField = "") -> HTMLResponse:
    """用最新一条事务（没有则用示例）渲染编辑框里的模板，在新标签页里预览，不保存。

    预览页是用户自己写的 HTML，单独下发更严的 CSP：禁止脚本、表单、外部资源，只放行内联样式。
    """
    verify_csrf(request, csrf)
    context = get_context(request)
    try:
        html = render_template(template or default_template(), await context.notify.preview_context())
    except MailTemplateError as exc:
        return _render(request, "error.html", {"message": f"模板无法渲染：{exc}"}, HTTP_BAD_REQUEST)
    return HTMLResponse(html, headers={"Content-Security-Policy": MAIL_PREVIEW_CSP})


@protected.post("/settings/bark")
async def update_bark_settings(
    request: Request,
    csrf: CsrfField,
    bark_server: Annotated[str, Form(max_length=MAX_URL_LENGTH)],
    bark_key: SecretField = "",
    clear_bark_key: CheckboxField = "",
) -> RedirectResponse:
    """保存 Bark 设置。设备 key 留空保持不变。"""
    verify_csrf(request, csrf)
    try:
        form = BarkSettingsForm(
            server=bark_server, device_key=bark_key, should_clear_device_key=clear_bark_key == CHECKBOX_ON
        )
    except ValidationError:
        return _settings_redirect(SettingsNotice.INVALID)
    await get_context(request).app_settings.update_bark_settings(form.to_update())
    return _settings_redirect(SettingsNotice.SAVED)


@protected.post("/settings/bark/test")
async def send_test_bark(request: Request, csrf: CsrfField) -> RedirectResponse:
    """发一条 Bark 测试推送；有冷却时间。"""
    verify_csrf(request, csrf)
    if not test_bark_limiter.try_acquire():
        return _settings_redirect(SettingsNotice.COOLDOWN)
    context = get_context(request)
    if await context.app_settings.get_bark_config() is None:
        return _settings_redirect(SettingsNotice.BARK_TEST_SKIPPED)
    is_sent = await context.notify.send_test(NotifyChannel.BARK)
    return _settings_redirect(SettingsNotice.BARK_TEST_SENT if is_sent else SettingsNotice.BARK_TEST_FAILED)


def _qq_redirect(notice: QqNotice) -> RedirectResponse:
    return _redirect(f"/qq?notice={notice.value}")


@protected.get("/qq", response_class=HTMLResponse)
async def qq_page(request: Request, notice: Annotated[QqNotice | None, Query()] = None) -> HTMLResponse:
    """QQ 接入页：录入 Auth Token、扫码登录、快速登录登录过的账号、退出换号。"""
    return _render(
        request,
        "qq.html",
        {
            "view": await get_context(request).qq_login.view(),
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
async def submit_auth_token(request: Request, csrf: CsrfField, auth_token: TokenField = "") -> RedirectResponse:
    """把 Auth Token 交给 LLBot 保存并校验；note-cue 不保存它。"""
    verify_csrf(request, csrf)
    try:
        form = SecretTokenForm(value=auth_token)
    except ValidationError:
        return _qq_redirect(QqNotice.INVALID)
    try:
        await get_context(request).qq_login.submit_auth_token(form.value)
    except LlbotError:
        return _qq_redirect(QqNotice.LLBOT_FAILED)
    return _qq_redirect(QqNotice.TOKEN_SUBMITTED)


@protected.post("/qq/password")
async def update_llbot_password(request: Request, csrf: CsrfField, password: TokenField = "") -> RedirectResponse:
    """LLBot 已被设置过其他 WebUI 口令时，在这里填入那个口令，加密保存。"""
    verify_csrf(request, csrf)
    try:
        form = SecretTokenForm(value=password)
    except ValidationError:
        return _qq_redirect(QqNotice.INVALID)
    await get_context(request).app_settings.update_llbot_password(form.value)
    return _qq_redirect(QqNotice.PASSWORD_SAVED)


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


router.include_router(protected)
