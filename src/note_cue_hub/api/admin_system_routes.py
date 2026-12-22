"""管理端：系统设置（``/admin/system*``）：注册开关，以及只有 ``system.smtp`` 能看能改的系统发件服务器，
以及只有 ``release.manage`` 能看能改的灰度设置。"""

import re
from enum import StrEnum
from typing import Annotated

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import BaseModel, Field, ValidationError, field_validator

from note_cue.api.security import (
    CurrentUser,
    PermissionDeniedError,
    WindowRateLimiter,
    client_key,
    require_permission,
    verify_csrf,
)
from note_cue.api.web_common import HTTP_BAD_REQUEST, CsrfField, redirect, render_page
from note_cue.config_base import MAX_PORT
from note_cue.consts.auth_consts import SMTP_TEST_ACCOUNT_MAX_PER_HOUR, Permission
from note_cue.consts.notify_consts import SmtpSecurity
from note_cue.consts.setting_consts import (
    MAX_EMAIL_LENGTH,
    MAX_HOSTNAME_LENGTH,
    MAX_MAIL_FROM_NAME_LENGTH,
    MAX_SECRET_LENGTH,
)
from note_cue.consts.web_consts import CHECKBOX_ON
from note_cue.service.errors import InvalidInputError
from note_cue.service.setting_values import SecretReentryRequiredError, SecretUpdate, SmtpSettingsUpdate
from note_cue.service.user_admin_service import AdminForbiddenError, SmtpTestResult
from note_cue_hub.api.deps import get_context
from note_cue_hub.api.hub_security import require_hub_permission
from note_cue_hub.consts.auth_consts import HubPermission
from note_cue_hub.consts.setting_consts import MAX_CANARY_HOURS, MIN_CANARY_HOURS
from note_cue_hub.consts.web_consts import ADMIN_SYSTEM_PATH, HubNavKey
from note_cue_hub.service.release_service import RolloutSettings

router = APIRouter()

SMTP_PATH = f"{ADMIN_SYSTEM_PATH}/smtp"
ROLLOUT_PATH = f"{ADMIN_SYSTEM_PATH}/rollout"
SMTP_TEST_PATH = f"{SMTP_PATH}/test"
HOSTNAME_PATTERN = re.compile(r"[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63}){0,8}")
"""主机名，用 ``fullmatch``：两段字符类被点号隔开、重复次数有上限，不会回溯爆炸。"""
VISIBLE_ASCII_PATTERN = re.compile(r"[\x21-\x7e]+")
"""发件账号与授权码：可见 ASCII，不含空白与换行。"""
REENTER_MESSAGE = "发件服务器的地址或加密方式变了，请重新填写授权码"
HTTP_OK = 200
CHECKBOX_LENGTH = len(CHECKBOX_ON)
NUMBER_FIELD_LENGTH = 16
SECURITY_FIELD_LENGTH = 16

smtp_test_account_limiter = WindowRateLimiter(SMTP_TEST_ACCOUNT_MAX_PER_HOUR)
smtp_test_ip_limiter = WindowRateLimiter(SMTP_TEST_ACCOUNT_MAX_PER_HOUR)


class SystemNotice(StrEnum):
    """系统设置操作后的提示。"""

    SAVED = "saved"
    INVALID = "invalid"
    SMTP_TEST_SENT = "smtp_test_sent"
    SMTP_TEST_SKIPPED = "smtp_test_skipped"
    SMTP_TEST_FAILED = "smtp_test_failed"
    RATE_LIMITED = "rate_limited"


SMTP_TEST_NOTICES = {
    SmtpTestResult.SENT: SystemNotice.SMTP_TEST_SENT,
    SmtpTestResult.NOT_CONFIGURED: SystemNotice.SMTP_TEST_SKIPPED,
    SmtpTestResult.FAILED: SystemNotice.SMTP_TEST_FAILED,
}

SystemUser = Annotated[CurrentUser, Depends(require_permission(Permission.SYSTEM_SETTINGS))]
SmtpUser = Annotated[CurrentUser, Depends(require_permission(Permission.SYSTEM_SMTP))]
RolloutUser = Annotated[CurrentUser, Depends(require_hub_permission(HubPermission.RELEASE_MANAGE))]
CheckboxField = Annotated[str, Form(max_length=CHECKBOX_LENGTH)]
SmtpCodeField = Annotated[str, Form(alias="smtp_password", max_length=MAX_SECRET_LENGTH)]
ClearSmtpCodeField = Annotated[str, Form(alias="clear_smtp_password", max_length=CHECKBOX_LENGTH)]


class SmtpForm(BaseModel):
    """系统发件服务器表单。主机留空表示不发邮件；授权码留空表示保持不变。"""

    host: str = Field(max_length=MAX_HOSTNAME_LENGTH)
    port: int = Field(ge=1, le=MAX_PORT)
    security: SmtpSecurity
    user: str = Field(max_length=MAX_EMAIL_LENGTH)
    auth_code: str = Field(max_length=MAX_SECRET_LENGTH, repr=False)
    should_clear_auth_code: bool
    from_name: str = Field(max_length=MAX_MAIL_FROM_NAME_LENGTH)

    @field_validator("host")
    @classmethod
    def _check_host(cls, value: str) -> str:
        return _check_pattern(value, HOSTNAME_PATTERN)

    @field_validator("user", "auth_code")
    @classmethod
    def _check_visible_ascii(cls, value: str) -> str:
        return _check_pattern(value, VISIBLE_ASCII_PATTERN)

    @field_validator("from_name")
    @classmethod
    def _check_from_name(cls, value: str) -> str:
        text = value.strip()
        if not text.isprintable():
            # 控制字符（尤其是换行）会注入邮件头
            raise ValueError("control characters are not allowed")
        return text

    def to_update(self) -> SmtpSettingsUpdate:
        """转为 Service 层的修改对象。"""
        return SmtpSettingsUpdate(
            host=self.host,
            port=self.port,
            security=self.security,
            user=self.user,
            password=SecretUpdate(self.auth_code, self.should_clear_auth_code),
        )


def _check_pattern(value: str, pattern: re.Pattern[str]) -> str:
    """去掉首尾空白后必须整串匹配；空串放行，含义由字段决定。"""
    text = value.strip()
    if text and pattern.fullmatch(text) is None:
        raise ValueError("invalid format")
    return text


def _system_redirect(notice: SystemNotice) -> RedirectResponse:
    return redirect(f"{ADMIN_SYSTEM_PATH}?notice={notice.value}")


async def _render_system(
    request: Request,
    user: CurrentUser,
    *,
    notice: SystemNotice | None = None,
    reentry_error: str = "",
    status_code: int = HTTP_OK,
) -> HTMLResponse:
    values = {
        "nav": HubNavKey.ADMIN_SYSTEM.value,
        "overview": await get_context(request).user_admin.system_overview(user),
        "can_manage_smtp": user.can(Permission.SYSTEM_SMTP),
        "rollout": await get_context(request).releases.settings_for(user),
        "notice": notice,
        "reentry_error": reentry_error,
        "smtp_securities": list(SmtpSecurity),
        "limits": {
            "hostname": MAX_HOSTNAME_LENGTH,
            "email": MAX_EMAIL_LENGTH,
            "auth_code": MAX_SECRET_LENGTH,
            "from_name": MAX_MAIL_FROM_NAME_LENGTH,
            "port": MAX_PORT,
            "min_canary_hours": MIN_CANARY_HOURS,
            "max_canary_hours": MAX_CANARY_HOURS,
        },
    }
    return await render_page(request, "admin/system.html", values, status_code)


@router.get(ADMIN_SYSTEM_PATH, response_class=HTMLResponse)
async def system_page(
    request: Request, user: SystemUser, notice: Annotated[SystemNotice | None, Query()] = None
) -> HTMLResponse:
    """系统设置页；授权码只显示来源，不回显内容。"""
    return await _render_system(request, user, notice=notice)


@router.post(ADMIN_SYSTEM_PATH)
async def update_system(
    request: Request, user: SystemUser, csrf: CsrfField, registration_open: CheckboxField = ""
) -> Response:
    """保存注册开关。"""
    verify_csrf(request, csrf)
    try:
        await get_context(request).user_admin.update_system_settings(user, registration_open == CHECKBOX_ON, request)
    except AdminForbiddenError as e:
        raise PermissionDeniedError(str(e)) from e
    return _system_redirect(SystemNotice.SAVED)


@router.post(ROLLOUT_PATH)
async def update_rollout_settings(
    request: Request,
    user: RolloutUser,
    csrf: CsrfField,
    canary_hours: Annotated[str, Form(max_length=NUMBER_FIELD_LENGTH)] = "",
    rollout_enabled: CheckboxField = "",
) -> Response:
    """保存两个灰度设置。"""
    verify_csrf(request, csrf)
    # isdecimal 还认全角与其他文字的数字，int 也都能转换；范围由 Service 层校验
    if not canary_hours.isdecimal():
        return _system_redirect(SystemNotice.INVALID)
    settings = RolloutSettings(is_enabled=rollout_enabled == CHECKBOX_ON, canary_hours=int(canary_hours))
    try:
        await get_context(request).releases.update_settings(user, settings, request)
    except InvalidInputError:
        return _system_redirect(SystemNotice.INVALID)
    except AdminForbiddenError as e:
        raise PermissionDeniedError(str(e)) from e
    return _system_redirect(SystemNotice.SAVED)


@router.post(SMTP_PATH)
async def update_system_smtp(
    request: Request,
    user: SmtpUser,
    csrf: CsrfField,
    smtp_host: Annotated[str, Form(max_length=MAX_HOSTNAME_LENGTH)] = "",
    smtp_port: Annotated[str, Form(max_length=NUMBER_FIELD_LENGTH)] = "",
    smtp_security: Annotated[str, Form(max_length=SECURITY_FIELD_LENGTH)] = "",
    smtp_user: Annotated[str, Form(max_length=MAX_EMAIL_LENGTH)] = "",
    smtp_auth_code: SmtpCodeField = "",
    clear_smtp_auth_code: ClearSmtpCodeField = "",
    mail_from_name: Annotated[str, Form(max_length=MAX_MAIL_FROM_NAME_LENGTH)] = "",
) -> Response:
    """保存系统发件服务器与发件人显示名。授权码留空保持不变；换了服务器地址则必须重新填写。"""
    verify_csrf(request, csrf)
    try:
        form = SmtpForm.model_validate(
            {
                "host": smtp_host,
                "port": smtp_port,
                "security": smtp_security,
                "user": smtp_user,
                "auth_code": smtp_auth_code,
                "should_clear_auth_code": clear_smtp_auth_code == CHECKBOX_ON,
                "from_name": mail_from_name,
            }
        )
    except ValidationError:
        # 不记录校验错误的内容：里面带着提交的授权码
        return _system_redirect(SystemNotice.INVALID)
    try:
        await get_context(request).user_admin.update_system_smtp(user, form.to_update(), form.from_name, request)
    except SecretReentryRequiredError:
        return await _render_system(request, user, reentry_error=REENTER_MESSAGE, status_code=HTTP_BAD_REQUEST)
    except AdminForbiddenError as e:
        raise PermissionDeniedError(str(e)) from e
    return _system_redirect(SystemNotice.SAVED)


@router.post(SMTP_TEST_PATH)
async def send_smtp_test(request: Request, user: SmtpUser, csrf: CsrfField) -> Response:
    """给自己的邮箱发一封测试邮件；按账号与按来源地址各有每小时上限。"""
    verify_csrf(request, csrf)
    is_ip_allowed = smtp_test_ip_limiter.try_acquire(client_key(request))
    if not is_ip_allowed or not smtp_test_account_limiter.try_acquire(str(user.id)):
        return _system_redirect(SystemNotice.RATE_LIMITED)
    try:
        result = await get_context(request).user_admin.send_smtp_test(user)
    except AdminForbiddenError as e:
        raise PermissionDeniedError(str(e)) from e
    return _system_redirect(SMTP_TEST_NOTICES[result])
