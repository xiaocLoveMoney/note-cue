"""设置页：外观、模型、邮件、Bark、画像、日历订阅、出口代理。全部按当前用户读写。

密钥类字段只显示来源，不回显内容；用户可填的服务地址保存时过 ``EgressPolicy``（owner 不受内网限制）；
出口代理只显示脱敏后的 ``协议://主机:端口``；日历订阅地址的明文只在重置那次响应里出现。
"""

import logging
from dataclasses import dataclass, field
from typing import Annotated

import httpx
from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import ValidationError

from note_cue.api.deps import get_context
from note_cue.api.forms import (
    KEY_FORMAT_MESSAGE,
    SMTP_FIELD_MESSAGES,
    BarkSettingsForm,
    LlmSettingsForm,
    MailSettingsForm,
    SmtpSettingsForm,
    invalid_fields,
)
from note_cue.api.render import (
    HTTP_BAD_REQUEST,
    HTTP_TOO_MANY_REQUESTS,
    CsrfField,
    redirect,
    render_page,
)
from note_cue.api.return_target import ReturnFieldsDep, ReturnRoute, resolve_return
from note_cue.api.security import (
    CooldownLimiter,
    CurrentUser,
    CurrentUserDep,
    WindowRateLimiter,
    client_key,
    require_login,
    verify_csrf,
)
from note_cue.consts.egress_consts import PROXY_PROBE_URL, ProxyScheme
from note_cue.consts.notify_consts import NotifyChannel, SmtpSecurity
from note_cue.consts.setting_consts import (
    MAX_DAILY_BUDGET_USD,
    MAX_EMAIL_LENGTH,
    MAX_HOSTNAME_LENGTH,
    MAX_MAIL_TEMPLATE_LENGTH,
    MAX_MODEL_NAME_LENGTH,
    MAX_PROFILE_ENTRIES,
    MAX_PROFILE_ENTRY_LENGTH,
    MAX_PROXY_URL_LENGTH,
    MAX_SECRET_LENGTH,
    MAX_URL_LENGTH,
)
from note_cue.consts.web_consts import (
    CACHE_CONTROL_HEADER,
    CHECKBOX_ON,
    CSP_HEADER,
    MAIL_PREVIEW_CSP,
    MAIL_TEMPLATE_RENDER_MAX_PER_HOUR,
    MAIL_TEST_ACCOUNT_MAX_PER_HOUR,
    MAIL_TEST_IP_MAX_PER_HOUR,
    NO_STORE,
    TEST_ACTION_COOLDOWN_SECONDS,
    HomePage,
    NavKey,
    ReadingPane,
    SettingsNotice,
    SettingsTab,
)
from note_cue.manager.egress import EgressDeniedError, EgressError, InvalidProxyError
from note_cue.manager.egress_sidecar import SidecarConfigError
from note_cue.service.classify_service import LlmCheckResult
from note_cue.service.mail_template_service import (
    MailTemplateError,
    default_template,
    is_default_template,
)
from note_cue.service.profile_service import PROFILE_FIELDS, profile_from_text, profile_to_text
from note_cue.service.user_settings_service import SecretReentryRequiredError, UiPreferences

logger = logging.getLogger(__name__)

router = APIRouter()
protected = APIRouter(dependencies=[Depends(require_login)], route_class=ReturnRoute)
test_mail_limiter = CooldownLimiter(TEST_ACTION_COOLDOWN_SECONDS)
test_mail_account_limiter = WindowRateLimiter(MAIL_TEST_ACCOUNT_MAX_PER_HOUR)
test_mail_ip_limiter = WindowRateLimiter(MAIL_TEST_IP_MAX_PER_HOUR)
mail_template_limiter = WindowRateLimiter(MAIL_TEMPLATE_RENDER_MAX_PER_HOUR)
test_bark_limiter = CooldownLimiter(TEST_ACTION_COOLDOWN_SECONDS)
test_llm_limiter = CooldownLimiter(TEST_ACTION_COOLDOWN_SECONDS)
test_proxy_limiter = CooldownLimiter(TEST_ACTION_COOLDOWN_SECONDS)
"""各项测试按用户冷却（键是用户 id），一个人的测试不挡别人。"""
CHECKBOX_LENGTH = len(CHECKBOX_ON)
NUMBER_FIELD_LENGTH = 16
LINE_BREAK_LENGTH = len("\r\n")
PROFILE_FIELD_MAX_LENGTH = MAX_PROFILE_ENTRIES * (MAX_PROFILE_ENTRY_LENGTH + LINE_BREAK_LENGTH)
"""画像每个文本框的长度上限：条数上限 ×（单项上限 + 换行）。条数与单项长度再由 ``ProfileConfig`` 校验。"""
LLM_CHECK_NOTICES = {
    LlmCheckResult.OK: SettingsNotice.LLM_TEST_OK,
    LlmCheckResult.NOT_CONFIGURED: SettingsNotice.LLM_TEST_SKIPPED,
    LlmCheckResult.FAILED: SettingsNotice.LLM_TEST_FAILED,
}
HTTP_OK = 200
HTTP_PROXY_PREFIX = f"{ProxyScheme.HTTP.value}://"
REENTER_TITLE = "地址变了，请重新填写密钥"
REENTER_DETAIL = "服务地址换了，已保存的密钥不会发往新地址。请在密钥栏重新填写后再保存；这次没有保存任何改动。"
REENTER_FIELD_MESSAGE = "地址变了，请重新填写"
INVALID_TITLE = "有内容填得不对，没有保存"
INVALID_DETAIL = "请改好下面标红的地方再保存。其他内容还在；密钥出于安全不会留在页面上，填过的话要重新填一次。"
FIX_FIELD_DETAIL = "请改好下面标红的地方再保存。"
URL_INVALID_MESSAGE = "请填写以 http:// 或 https:// 开头的完整地址"
TEMPLATE_RATE_LIMITED_MESSAGE = (
    f"操作太频繁：邮件模板的保存和预览每小时合计最多 {MAIL_TEMPLATE_RENDER_MAX_PER_HOUR} 次，请过一会儿再试。"
)
FIELD_MESSAGES: dict[SettingsTab, dict[str, tuple[str, str]]] = {
    SettingsTab.LLM: {
        "base_url": ("base_url", URL_INVALID_MESSAGE),
        "model": ("model", "只能用字母、数字和 . _ : -，例如 deepseek-chat"),
        "daily_budget_usd": ("daily_budget_usd", f"请填 0 到 {MAX_DAILY_BUDGET_USD} 之间的数字"),
        "api_key": ("api_key", KEY_FORMAT_MESSAGE),
    },
    SettingsTab.MAIL: {
        "mail_to": ("mail_to", "邮箱格式不对，应该像 name@example.com"),
        **SMTP_FIELD_MESSAGES,
    },
    SettingsTab.BARK: {
        "server": ("bark_server", URL_INVALID_MESSAGE),
        "device_key": ("bark_key", KEY_FORMAT_MESSAGE),
    },
}
"""校验不通过的表单字段 →（页面上的输入框名, 写在那一栏旁边的说明）。"""
EGRESS_DENIED_TITLE = "地址不被允许，没有保存"
PROXY_INVALID_TITLE = "代理地址无效，没有保存"
PROFILE_INVALID_TITLE = "画像超出上限，没有保存"
PROFILE_INVALID_DETAIL = (
    f"每一栏最多 {MAX_PROFILE_ENTRIES} 行，每行最多 {MAX_PROFILE_ENTRY_LENGTH} 个字。你填写的内容还在下面的编辑框里。"
)
CALENDAR_FEED_PATH = "calendar/{token}.ics"
URL_PATH_SEPARATOR = "/"
"""订阅地址相对站点根的路径（ICS 路由见 ``calendar_routes``）。"""


@dataclass(frozen=True, slots=True)
class FormError:
    """保存失败时的提示：``fields`` 写在对应的输入框旁（输入框名 → 说明），标题与详情在页面顶部。

    不回显用户填写的密钥与代理地址。
    """

    title: str
    detail: str
    fields: dict[str, str] = field(default_factory=dict)


PROFILE_INVALID_ERROR = FormError(PROFILE_INVALID_TITLE, PROFILE_INVALID_DETAIL)


def _settings_redirect(notice: SettingsNotice, tab: SettingsTab) -> RedirectResponse:
    return redirect(f"/settings?tab={tab.value}&notice={notice.value}")


def _user_key(user: CurrentUser) -> str:
    return str(user.id)


def _egress_error(exc: EgressDeniedError, input_name: str = "") -> FormError:
    # 提示文案按原因给出，不含解析结果
    if not input_name:
        return FormError(EGRESS_DENIED_TITLE, str(exc))
    return FormError(EGRESS_DENIED_TITLE, FIX_FIELD_DETAIL, {input_name: str(exc)})


def _reenter_error(input_name: str) -> FormError:
    return FormError(REENTER_TITLE, REENTER_DETAIL, {input_name: REENTER_FIELD_MESSAGE})


def _invalid_error(tab: SettingsTab, exc: ValidationError) -> FormError:
    """把校验结果翻成写在各栏旁边的说明；只取字段名，不带提交的原值。"""
    return FormError(INVALID_TITLE, INVALID_DETAIL, invalid_fields(exc, FIELD_MESSAGES[tab]))


@protected.get("/settings", response_class=HTMLResponse)
async def settings_page(
    request: Request,
    user: CurrentUserDep,
    tab: Annotated[SettingsTab, Query()] = SettingsTab.APPEARANCE,
    notice: Annotated[SettingsNotice | None, Query()] = None,
) -> HTMLResponse:
    """设置页（当前用户）。密钥只显示来源，不回显内容。"""
    return await _render_settings(request, user, tab, notice)


async def _render_settings(
    request: Request,
    user: CurrentUser,
    tab: SettingsTab,
    notice: SettingsNotice | None,
    template_draft: str | None = None,
    template_error: str = "",
    *,
    error: FormError | None = None,
    drafts: dict[str, str] | None = None,
    profile_draft: dict[str, str] | None = None,
    calendar_url: str = "",
    status_code: int = HTTP_OK,
) -> HTMLResponse:
    """渲染设置页。设置项（含外观偏好、邮件模板）一次查询读出，各标签只多读自己要的数据。

    Args:
        user: 当前用户，页面只读写他自己的设置。
        tab: 当前标签。
        notice: 操作结果提示。
        template_draft: 保存失败时留在编辑框里的模板草稿。
        template_error: 模板错误说明。
        error: 保存失败的提示。
        drafts: 保存失败时留在各输入框里的内容（输入框名 → 原文），不含密钥与代理地址。
        profile_draft: 画像保存失败时留在编辑框里的草稿。
        calendar_url: 刚重置的订阅地址明文（只在重置那次响应里给）。
        status_code: HTTP 状态码。
    """
    context = get_context(request)
    overview = await context.user_settings.overview(user.id)
    page: dict[str, object] = {
        "overview": overview,
        "notice": notice,
        "error": error,
        "drafts": drafts or {},
        "tab": tab,
        "tabs": list(SettingsTab),
        "limits": {
            "email": MAX_EMAIL_LENGTH,
            "url": MAX_URL_LENGTH,
            "hostname": MAX_HOSTNAME_LENGTH,
            "model": MAX_MODEL_NAME_LENGTH,
            "secret": MAX_SECRET_LENGTH,
            "template": MAX_MAIL_TEMPLATE_LENGTH,
            "proxy": MAX_PROXY_URL_LENGTH,
            "profile_field": PROFILE_FIELD_MAX_LENGTH,
            "profile_entries": MAX_PROFILE_ENTRIES,
            "profile_entry": MAX_PROFILE_ENTRY_LENGTH,
        },
        "nav": NavKey.SETTINGS,
    }
    if tab == SettingsTab.APPEARANCE:
        page.update(reading_panes=list(ReadingPane), homes=list(HomePage))
    if tab == SettingsTab.MAIL:
        saved_template = overview.mail_template
        page.update(
            mail_template=template_draft if template_draft is not None else saved_template or default_template(),
            is_custom_template=bool(saved_template.strip()) and not is_default_template(saved_template),
            template_error=template_error,
            mail_logs=await context.user_settings.list_recent_mail_logs(user.id),
            smtp_securities=list(SmtpSecurity),
        )
    if tab == SettingsTab.PROFILE:
        page["profile"] = profile_draft or profile_to_text(await context.profiles.get_profile(user.id))
    if tab == SettingsTab.CALENDAR:
        page["calendar_url"] = calendar_url
    if tab == SettingsTab.NETWORK:
        page["slot_egresses"] = await context.slot_egress.views_for_user(user.id)
        page["qq_accounts"] = {
            account.ordinal: account
            for account in await context.user_qqs.list_accounts(user.id)
            if account.ordinal is not None
        }
        page["is_http_proxy"] = overview.proxy_masked.startswith(HTTP_PROXY_PREFIX)
    response = await render_page(request, "settings.html", page, status_code, ui=overview.ui)
    if calendar_url:
        response.headers[CACHE_CONTROL_HEADER] = NO_STORE
    return response


async def _error_page(
    request: Request, user: CurrentUser, tab: SettingsTab, error: FormError, drafts: dict[str, str] | None = None
) -> HTMLResponse:
    return await _render_settings(request, user, tab, None, error=error, drafts=drafts, status_code=HTTP_BAD_REQUEST)


CheckboxField = Annotated[str, Form(max_length=CHECKBOX_LENGTH)]
SecretField = Annotated[str, Form(max_length=MAX_SECRET_LENGTH)]
ProfileField = Annotated[str, Form(max_length=PROFILE_FIELD_MAX_LENGTH)]


@protected.post("/settings/appearance")
async def update_appearance(
    request: Request,
    user: CurrentUserDep,
    csrf: CsrfField,
    reading_pane: Annotated[ReadingPane, Form()],
    default_home: Annotated[HomePage, Form()],
    calendar_show_ignored: CheckboxField = "",
) -> RedirectResponse:
    """保存外观偏好：阅读窗格、默认首页、日历是否显示已忽略的事务。主题与密度存在浏览器本地，不经过这里。"""
    verify_csrf(request, csrf)
    preferences = UiPreferences(reading_pane, default_home, calendar_show_ignored == CHECKBOX_ON)
    await get_context(request).user_settings.update_ui_preferences(user.id, preferences)
    return _settings_redirect(SettingsNotice.SAVED, SettingsTab.APPEARANCE)


@protected.post("/settings/reading-pane")
async def update_reading_pane(
    request: Request,
    user: CurrentUserDep,
    csrf: CsrfField,
    reading_pane: Annotated[ReadingPane, Form()],
    fields: ReturnFieldsDep,
) -> Response:
    """快速设置里切换阅读窗格，保存后回到原来的列表页（去向字段见 ``return_target``）。"""
    verify_csrf(request, csrf)
    target = await resolve_return(request, user, fields)
    await get_context(request).user_settings.update_reading_pane(user.id, reading_pane)
    return target.redirect()


@protected.post("/settings/llm")
async def update_llm_settings(
    request: Request,
    user: CurrentUserDep,
    csrf: CsrfField,
    base_url: Annotated[str, Form(max_length=MAX_URL_LENGTH)],
    model: Annotated[str, Form(max_length=MAX_MODEL_NAME_LENGTH)],
    daily_budget_usd: Annotated[str, Form(max_length=NUMBER_FIELD_LENGTH)],
    api_key: SecretField = "",
    clear_api_key: CheckboxField = "",
) -> Response:
    """保存模型设置。API Key 留空保持不变，勾选清除则删除看板上保存的 Key。"""
    verify_csrf(request, csrf)
    tab = SettingsTab.LLM
    drafts = {"base_url": base_url, "model": model, "daily_budget_usd": daily_budget_usd}
    try:
        form = LlmSettingsForm(
            base_url=base_url,
            model=model,
            daily_budget_usd=daily_budget_usd,
            api_key=api_key,
            should_clear_api_key=clear_api_key == CHECKBOX_ON,
        )
    except ValidationError as exc:
        return await _error_page(request, user, tab, _invalid_error(tab, exc), drafts)
    try:
        await get_context(request).user_settings.update_llm_settings(user.id, form.to_update())
    except EgressDeniedError as exc:
        return await _error_page(request, user, tab, _egress_error(exc, "base_url"), drafts)
    except SecretReentryRequiredError:
        return await _error_page(request, user, tab, _reenter_error("api_key"), drafts)
    return _settings_redirect(SettingsNotice.SAVED, tab)


@protected.post("/settings/llm/test")
async def test_llm(request: Request, user: CurrentUserDep, csrf: CsrfField) -> RedirectResponse:
    """用当前用户的设置发一个极短的模型请求；按用户冷却。"""
    verify_csrf(request, csrf)
    if not test_llm_limiter.try_acquire(_user_key(user)):
        return _settings_redirect(SettingsNotice.COOLDOWN, SettingsTab.LLM)
    result = await get_context(request).classify.check_connection(user.id)
    return _settings_redirect(LLM_CHECK_NOTICES[result], SettingsTab.LLM)


@protected.post("/settings/mail")
async def update_mail_settings(
    request: Request,
    user: CurrentUserDep,
    csrf: CsrfField,
    mail_to: Annotated[str, Form(max_length=MAX_EMAIL_LENGTH)] = "",
    enabled: CheckboxField = "",
) -> Response:
    """保存邮件收件地址与开关。"""
    verify_csrf(request, csrf)
    try:
        form = MailSettingsForm(mail_to=mail_to, is_enabled=enabled == CHECKBOX_ON)
    except ValidationError as exc:
        drafts = {"mail_to": mail_to, "enabled": enabled}
        error = _invalid_error(SettingsTab.MAIL, exc)
        return await _error_page(request, user, SettingsTab.MAIL, error, drafts)
    await get_context(request).user_settings.update_mail_settings(user.id, form.mail_to, form.is_enabled)
    return _settings_redirect(SettingsNotice.SAVED, SettingsTab.MAIL)


@protected.post("/settings/smtp")
async def update_smtp_settings(
    request: Request,
    user: CurrentUserDep,
    csrf: CsrfField,
    smtp_host: Annotated[str, Form(max_length=MAX_HOSTNAME_LENGTH)] = "",
    smtp_port: Annotated[str, Form(max_length=NUMBER_FIELD_LENGTH)] = "",
    smtp_security: Annotated[str, Form(max_length=MAX_HOSTNAME_LENGTH)] = "",
    smtp_user: Annotated[str, Form(max_length=MAX_EMAIL_LENGTH)] = "",
    smtp_password: SecretField = "",
    clear_smtp_password: CheckboxField = "",
) -> Response:
    """保存个人 SMTP（主机留空表示改用系统发件服务器）。授权码留空保持不变。"""
    verify_csrf(request, csrf)
    tab = SettingsTab.MAIL
    drafts = {
        "smtp_host": smtp_host,
        "smtp_port": smtp_port,
        "smtp_security": smtp_security,
        "smtp_user": smtp_user,
    }
    try:
        form = SmtpSettingsForm(
            host=smtp_host,
            port=smtp_port,
            security=smtp_security,
            user=smtp_user,
            password=smtp_password,
            should_clear_password=clear_smtp_password == CHECKBOX_ON,
        )
    except ValidationError as exc:
        return await _error_page(request, user, tab, _invalid_error(tab, exc), drafts)
    try:
        await get_context(request).user_settings.update_smtp_settings(user.id, form.to_update())
    except EgressDeniedError as exc:
        return await _error_page(request, user, tab, _egress_error(exc, "smtp_host"), drafts)
    except SecretReentryRequiredError:
        return await _error_page(request, user, tab, _reenter_error("smtp_password"), drafts)
    return _settings_redirect(SettingsNotice.SAVED, tab)


@protected.post("/settings/mail/test")
async def send_test_mail(request: Request, user: CurrentUserDep, csrf: CsrfField) -> RedirectResponse:
    """发一封测试邮件：个人 SMTP 完整时用它发到自己填的收件地址（发信前重新校验主机）；否则用系统 SMTP，
    只发到已验证的注册邮箱。按用户冷却，另有按用户、按来源 IP 的每小时上限。"""
    verify_csrf(request, csrf)
    if not test_mail_limiter.try_acquire(_user_key(user)):
        return _settings_redirect(SettingsNotice.COOLDOWN, SettingsTab.MAIL)
    is_ip_allowed = test_mail_ip_limiter.try_acquire(client_key(request))
    if not is_ip_allowed or not test_mail_account_limiter.try_acquire(_user_key(user)):
        return _settings_redirect(SettingsNotice.MAIL_TEST_RATE_LIMITED, SettingsTab.MAIL)
    context = get_context(request)
    try:
        route = await context.user_settings.get_mail_route(user.id)
    except EgressDeniedError as exc:
        return await _error_page(request, user, SettingsTab.MAIL, _egress_error(exc))
    if route is None:
        return _settings_redirect(SettingsNotice.MAIL_TEST_SKIPPED, SettingsTab.MAIL)
    is_sent = await context.notify.send_test(user.id, NotifyChannel.EMAIL)
    return _settings_redirect(
        SettingsNotice.MAIL_TEST_SENT if is_sent else SettingsNotice.MAIL_TEST_FAILED, SettingsTab.MAIL
    )


TemplateField = Annotated[str, Form(max_length=MAX_MAIL_TEMPLATE_LENGTH)]


@protected.post("/settings/mail/template", response_model=None)
async def update_mail_template(
    request: Request, user: CurrentUserDep, csrf: CsrfField, template: TemplateField = ""
) -> RedirectResponse | HTMLResponse:
    """保存 HTML 邮件模板。先用示例数据在子进程的沙箱里渲染一遍，出错则不保存并把错误和草稿留在页面上。

    与预览共用按账号的次数上限；超限时不渲染、不保存，草稿留在页面上。
    """
    verify_csrf(request, csrf)
    if not mail_template_limiter.try_acquire(_user_key(user)):
        return await _render_settings(
            request,
            user,
            SettingsTab.MAIL,
            SettingsNotice.TEMPLATE_RATE_LIMITED,
            template,
            status_code=HTTP_TOO_MANY_REQUESTS,
        )
    context = get_context(request)
    try:
        normalized = await context.notify.mail_templates.normalize(user.id, template, context.settings.tz)
    except MailTemplateError as exc:
        return await _render_settings(
            request, user, SettingsTab.MAIL, SettingsNotice.TEMPLATE_INVALID, template, str(exc)
        )
    await context.user_settings.update_mail_template(user.id, normalized)
    return _settings_redirect(SettingsNotice.SAVED, SettingsTab.MAIL)


@protected.post("/settings/mail/template/reset")
async def reset_mail_template(request: Request, user: CurrentUserDep, csrf: CsrfField) -> RedirectResponse:
    """恢复默认 HTML 邮件模板。"""
    verify_csrf(request, csrf)
    await get_context(request).user_settings.update_mail_template(user.id, "")
    return _settings_redirect(SettingsNotice.TEMPLATE_RESET, SettingsTab.MAIL)


@protected.post("/settings/mail/template/preview")
async def preview_mail_template(
    request: Request, user: CurrentUserDep, csrf: CsrfField, template: TemplateField = ""
) -> HTMLResponse:
    """用当前用户最新一条事务（没有则用示例）渲染编辑框里的模板，在新标签页里预览，不保存。

    预览页是用户自己写的 HTML，单独下发更严的 CSP：禁止脚本、表单、外部资源，只放行内联样式。
    与保存共用按账号的次数上限；超限时不渲染，返回 429 的说明页。
    """
    verify_csrf(request, csrf)
    if not mail_template_limiter.try_acquire(_user_key(user)):
        return await render_page(
            request, "error.html", {"message": TEMPLATE_RATE_LIMITED_MESSAGE}, HTTP_TOO_MANY_REQUESTS
        )
    context = get_context(request)
    try:
        html = await context.notify.mail_templates.render_source(
            user.id, template, await context.notify.preview_context(user.id)
        )
    except MailTemplateError as exc:
        return await render_page(request, "error.html", {"message": f"模板无法渲染：{exc}"}, HTTP_BAD_REQUEST)
    return HTMLResponse(html, headers={CSP_HEADER: MAIL_PREVIEW_CSP})


@protected.post("/settings/bark")
async def update_bark_settings(
    request: Request,
    user: CurrentUserDep,
    csrf: CsrfField,
    bark_server: Annotated[str, Form(max_length=MAX_URL_LENGTH)],
    bark_key: SecretField = "",
    clear_bark_key: CheckboxField = "",
) -> Response:
    """保存 Bark 设置。设备 key 留空保持不变。"""
    verify_csrf(request, csrf)
    tab = SettingsTab.BARK
    drafts = {"bark_server": bark_server}
    try:
        form = BarkSettingsForm(
            server=bark_server, device_key=bark_key, should_clear_device_key=clear_bark_key == CHECKBOX_ON
        )
    except ValidationError as exc:
        return await _error_page(request, user, tab, _invalid_error(tab, exc), drafts)
    try:
        await get_context(request).user_settings.update_bark_settings(user.id, form.to_update())
    except EgressDeniedError as exc:
        return await _error_page(request, user, tab, _egress_error(exc, "bark_server"), drafts)
    except SecretReentryRequiredError:
        return await _error_page(request, user, tab, _reenter_error("bark_key"), drafts)
    return _settings_redirect(SettingsNotice.SAVED, tab)


@protected.post("/settings/bark/test")
async def send_test_bark(request: Request, user: CurrentUserDep, csrf: CsrfField) -> RedirectResponse:
    """发一条 Bark 测试推送；按用户冷却。"""
    verify_csrf(request, csrf)
    if not test_bark_limiter.try_acquire(_user_key(user)):
        return _settings_redirect(SettingsNotice.COOLDOWN, SettingsTab.BARK)
    context = get_context(request)
    if await context.user_settings.get_bark_config(user.id) is None:
        return _settings_redirect(SettingsNotice.BARK_TEST_SKIPPED, SettingsTab.BARK)
    is_sent = await context.notify.send_test(user.id, NotifyChannel.BARK)
    return _settings_redirect(
        SettingsNotice.BARK_TEST_SENT if is_sent else SettingsNotice.BARK_TEST_FAILED, SettingsTab.BARK
    )


@protected.post("/settings/profile", response_model=None)
async def update_profile(
    request: Request,
    user: CurrentUserDep,
    csrf: CsrfField,
    identity: ProfileField = "",
    roles: ProfileField = "",
    interests: ProfileField = "",
    ignore_topics: ProfileField = "",
    alert_keywords: ProfileField = "",
) -> RedirectResponse | HTMLResponse:
    """保存个人画像。五个字段各是多行文本，每行一项；超出条数或单项长度时不保存，草稿留在页面上。"""
    verify_csrf(request, csrf)
    texts = (identity, roles, interests, ignore_topics, alert_keywords)
    fields = dict(zip(PROFILE_FIELDS, texts, strict=True))
    try:
        profile = profile_from_text(fields)
    except ValidationError:
        return await _render_settings(
            request,
            user,
            SettingsTab.PROFILE,
            None,
            error=PROFILE_INVALID_ERROR,
            profile_draft=fields,
            status_code=HTTP_BAD_REQUEST,
        )
    await get_context(request).profiles.update_profile(user.id, profile)
    return _settings_redirect(SettingsNotice.SAVED, SettingsTab.PROFILE)


@protected.post("/settings/calendar/reset")
async def reset_calendar_token(request: Request, user: CurrentUserDep, csrf: CsrfField) -> HTMLResponse:
    """生成新的日历订阅地址，旧地址立即失效。明文地址只在这次响应里显示：不重定向、不缓存。"""
    verify_csrf(request, csrf)
    context = get_context(request)
    token = await context.user_settings.reset_calendar_token(user.id)
    feed_path = CALENDAR_FEED_PATH.format(token=token)
    # 配了站点对外地址就用它（契约第 10 节：链接一律用 public_base_url），没配才退回请求的地址
    base = context.settings.public_base_url.rstrip(URL_PATH_SEPARATOR)
    calendar_url = f"{base}{URL_PATH_SEPARATOR}{feed_path}" if base else f"{request.base_url}{feed_path}"
    return await _render_settings(
        request, user, SettingsTab.CALENDAR, SettingsNotice.CALENDAR_RESET, calendar_url=calendar_url
    )


@protected.post("/settings/proxy")
async def update_proxy(
    request: Request,
    user: CurrentUserDep,
    csrf: CsrfField,
    proxy_url: Annotated[str, Form(max_length=MAX_PROXY_URL_LENGTH)] = "",
) -> Response:
    """保存出口代理（整条地址加密存）并同步到用户的 QQ 槽位。

    地址无效、指向受限网段或槽位的出口用不了时不保存，页面不回显填写的地址。同步失败时设置照样保存，
    「网络」标签按槽位的待同步标记提示。
    """
    verify_csrf(request, csrf)
    context = get_context(request)
    try:
        await context.user_settings.update_proxy(user.id, proxy_url)
    except (InvalidProxyError, SidecarConfigError) as exc:
        error = FormError(PROXY_INVALID_TITLE, FIX_FIELD_DETAIL, {"proxy_url": str(exc)})
        return await _error_page(request, user, SettingsTab.NETWORK, error)
    except EgressDeniedError as exc:
        return await _error_page(request, user, SettingsTab.NETWORK, _egress_error(exc, "proxy_url"))
    return _settings_redirect(SettingsNotice.SAVED, SettingsTab.NETWORK)


@protected.post("/settings/proxy/clear")
async def clear_proxy(request: Request, user: CurrentUserDep, csrf: CsrfField) -> RedirectResponse:
    """清除出口代理，之后替该用户发的请求直连；QQ 槽位的出口一并改为直连。"""
    verify_csrf(request, csrf)
    context = get_context(request)
    await context.user_settings.clear_proxy(user.id)
    return _settings_redirect(SettingsNotice.PROXY_CLEARED, SettingsTab.NETWORK)


@protected.post("/settings/proxy/test")
async def test_proxy(request: Request, user: CurrentUserDep, csrf: CsrfField) -> RedirectResponse:
    """用该用户当前的出站设置请求固定的探测地址（配了代理就只经代理，不回落直连）；按用户冷却。"""
    verify_csrf(request, csrf)
    if not test_proxy_limiter.try_acquire(_user_key(user)):
        return _settings_redirect(SettingsNotice.COOLDOWN, SettingsTab.NETWORK)
    context = get_context(request)
    try:
        client = await context.http_clients.for_user(user.id)
        response = await client.get(PROXY_PROBE_URL)
    except (EgressError, httpx.HTTPError) as exc:
        # 异常文本可能带地址：只记类型；代理只记脱敏后的形式
        proxy = await context.user_settings.get_proxy_masked(user.id)
        logger.warning("proxy probe failed, user_id=%s, proxy=%s, error=%s", user.id, proxy, type(exc).__name__)
        return _settings_redirect(SettingsNotice.PROXY_TEST_FAILED, SettingsTab.NETWORK)
    if not response.is_success:
        logger.warning("proxy probe got unexpected status, user_id=%s, status=%s", user.id, response.status_code)
        return _settings_redirect(SettingsNotice.PROXY_TEST_FAILED, SettingsTab.NETWORK)
    return _settings_redirect(SettingsNotice.PROXY_TEST_OK, SettingsTab.NETWORK)


router.include_router(protected)
