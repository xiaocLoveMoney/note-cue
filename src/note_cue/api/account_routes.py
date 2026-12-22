"""账号页：资料、改口令、TOTP、导出与注销（``/account*``），以及重发验证邮件。

全部要求登录。两道门（``must_change_password``、staff 及以上必须开 TOTP）放行 ``/account/password`` 与
``/account/totp`` 及其子路径，所以这两个页面各有独立地址。需要当前口令的动作（改口令、改邮箱、关 TOTP、注销）
口令错误按用户计数，连续失败过多暂时锁定。
"""

import json
from collections.abc import Iterator
from enum import StrEnum
from typing import Annotated, Any

from fastapi import APIRouter, BackgroundTasks, Depends, Form, Request
from fastapi.responses import Response, StreamingResponse

from note_cue.api.auth_routes import error_field_of, is_totp_locked, record_totp_failure
from note_cue.api.security import (
    CooldownLimiter,
    CurrentUser,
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
    HTTP_CONFLICT,
    HTTP_FORBIDDEN,
    HTTP_TOO_MANY_REQUESTS,
    HTTP_UNAUTHORIZED,
    CsrfField,
    redirect,
    render_page,
)
from note_cue.api.web_context import get_account_context
from note_cue.consts.auth_consts import (
    MANAGEMENT_ROLES,
    MAX_EMAIL_LENGTH,
    MAX_NICKNAME_LENGTH,
    MAX_PASSWORD_LENGTH,
    MAX_TOTP_CODE_LENGTH,
    VERIFY_RESEND_ACCOUNT_MAX_PER_HOUR,
    VERIFY_RESEND_IP_MAX_PER_HOUR,
    AccountTab,
)
from note_cue.consts.web_consts import (
    ACCOUNT_PASSWORD_PATH,
    ACCOUNT_TOTP_PATH,
    CACHE_CONTROL_HEADER,
    EXPORT_COOLDOWN_SECONDS,
    HTML_CACHE_CONTROL,
    LOGIN_PATH,
    NavKey,
)
from note_cue.service.account_ports import DeleteRequest, DeleteResult
from note_cue.service.auth_service import MailResult, ProfileResult, email_problem, new_plain_problem
from note_cue.service.totp_service import TotpAlreadyEnabledError

ACCOUNT_PATH = "/account"
ACCOUNT_DELETED_LOGIN_PATH = f"{LOGIN_PATH}?notice=deleted"
SESSION_TOTP_SETUP_KEY = "totp_setup"
"""会话里开启 TOTP 流程中尚未确认的密钥（``SecretBox.for_user`` 加密后的密文），确认前不入库。"""
EXPORT_MEDIA_TYPE = "application/json"
EXPORT_COOLDOWN_MESSAGE = "导出太频繁，请过一分钟再试"
JSON_OBJECT_OPEN = "{"
JSON_OBJECT_CLOSE = "\n}\n"
JSON_ARRAY_OPEN = "["
JSON_ARRAY_CLOSE = "\n]"
JSON_MEMBER_SEPARATOR = ","
EXPORT_DISPOSITION_TEMPLATE = 'attachment; filename="note-cue-export-{username}.json"'
"""导出文件的 Content-Disposition；用户名只含 ``[a-z0-9_]``，可以直接放进响应头。"""
CONTENT_DISPOSITION_HEADER = "Content-Disposition"
EMAIL_FIELD_NAME = "email"
CURRENT_FIELD_NAME = "current_password"
CODE_FIELD_NAME = "code"
"""账号页输入框的名字：错误说明写在对应的输入框旁边。"""
WRONG_CURRENT_MESSAGE = "当前口令不正确"
LOCKED_MESSAGE = "失败次数过多，请稍后再试"
TOTP_INVALID_MESSAGE = "验证码错误或已经用过"
TOTP_SETUP_EXPIRED_MESSAGE = "绑定信息已过期，请用下面的新密钥重新添加"
TOTP_ALREADY_ENABLED_MESSAGE = "二步验证已经开启；如需更换认证器，请先用当前口令关闭再重新绑定"
EMAIL_TAKEN_MESSAGE = "这个邮箱已被其他账号使用"
OWNER_DELETE_MESSAGE = "owner 账号不能注销；如需交接请先在管理后台转让 owner"
TAB_PATHS: dict[AccountTab, str] = {
    AccountTab.PASSWORD_TAB: ACCOUNT_PASSWORD_PATH,
    AccountTab.TOTP: ACCOUNT_TOTP_PATH,
}
"""有独立地址的标签（两道门放行的页面）；其余标签用 ``/account?tab=``。"""


class AccountNotice(StrEnum):
    """账号页操作后的提示（经查询参数传递，取值走白名单）。"""

    PROFILE_SAVED = "profile_saved"
    EMAIL_CHANGED = "email_changed"
    CREDENTIAL_CHANGED = "credential_changed"
    """口令已修改。"""
    TOTP_DISABLED = "totp_disabled"
    VERIFY_SENT = "verify_sent"
    VERIFY_UNAVAILABLE = "verify_unavailable"
    ALREADY_VERIFIED = "already_verified"
    VERIFY_LIMITED = "verify_limited"


MAIL_RESULT_NOTICES: dict[MailResult, AccountNotice] = {
    MailResult.SENT: AccountNotice.VERIFY_SENT,
    MailResult.UNAVAILABLE: AccountNotice.VERIFY_UNAVAILABLE,
    MailResult.ALREADY_VERIFIED: AccountNotice.ALREADY_VERIFIED,
    MailResult.FAILED: AccountNotice.VERIFY_UNAVAILABLE,
}

router = APIRouter(dependencies=[Depends(require_login)])

credential_limiter = LoginRateLimiter()
"""需要当前口令的动作里口令错误的次数，按用户 id 计。"""
export_limiter = CooldownLimiter(EXPORT_COOLDOWN_SECONDS)
"""数据导出按用户冷却：每次导出都要读出全部事务与反馈，反复导出会拖住服务。"""
resend_ip_limiter = WindowRateLimiter(VERIFY_RESEND_IP_MAX_PER_HOUR)
resend_account_limiter = WindowRateLimiter(VERIFY_RESEND_ACCOUNT_MAX_PER_HOUR)

CurrentField = Annotated[str, Form(alias="current_password", max_length=MAX_PASSWORD_LENGTH)]
NewPlainField = Annotated[str, Form(alias="password", max_length=MAX_PASSWORD_LENGTH)]
ConfirmField = Annotated[str, Form(alias="password_confirm", max_length=MAX_PASSWORD_LENGTH)]
CodeField = Annotated[str, Form(max_length=MAX_TOTP_CODE_LENGTH)]


def tab_url(tab: AccountTab, notice: AccountNotice | None = None) -> str:
    """标签页地址（站内固定路径），可带一个白名单内的提示。"""
    base = TAB_PATHS.get(tab, f"{ACCOUNT_PATH}?tab={tab.value}")
    if notice is None:
        return base
    separator = "&" if "?" in base else "?"
    return f"{base}{separator}notice={notice.value}"


def _credential_key(user: CurrentUser) -> str:
    return str(user.id)


def _totp_setup(request: Request, user: CurrentUser) -> dict[str, str]:
    """开启 TOTP 的绑定信息：会话里已有未确认的密钥就沿用，否则生成新的。"""
    totp = get_account_context(request).totp
    sealed = request.session.get(SESSION_TOTP_SETUP_KEY)
    seed = totp.open_pending_seed(user.id, sealed) if isinstance(sealed, str) else None
    if seed is None:
        seed = totp.new_seed()
        request.session[SESSION_TOTP_SETUP_KEY] = totp.seal_pending_seed(user.id, seed)
    return {"seed": seed, "uri": totp.provisioning_uri(seed, user.username)}


async def _render_account(
    request: Request,
    user: CurrentUser,
    tab: AccountTab,
    *,
    notice: AccountNotice | None = None,
    extra: dict[str, Any] | None = None,
    status_code: int = 200,
) -> Response:
    """渲染账号页的某个标签；``extra`` 里放错误提示、一次性展示的恢复码等。"""
    context = get_account_context(request)
    row = await context.auth.get_user(user.id)
    if row is None:
        return redirect(LOGIN_PATH)
    is_totp_enabled = row.totp_secret is not None
    values: dict[str, Any] = {
        "nav": NavKey.ACCOUNT.value,
        "tab": tab.value,
        "tab_links": [(item.value, tab_url(item)) for item in AccountTab],
        "account": row,
        "notice": notice.value if notice else None,
        "is_totp_enabled": is_totp_enabled,
        "is_totp_required": user.role in MANAGEMENT_ROLES,
        "is_mail_available": await context.auth.is_mail_available(),
        "remaining_recovery_codes": len(row.recovery_code_hashes or []),
    }
    if tab == AccountTab.TOTP and not is_totp_enabled:
        values["totp_setup"] = _totp_setup(request, user)
    values.update(extra or {})
    return await render_page(request, "account.html", values, status_code)


async def _credential_error(
    request: Request, user: CurrentUser, tab: AccountTab, drafts: dict[str, str] | None = None
) -> Response | None:
    """当前口令错误次数过多时返回 429 页面；否则 None。"""
    if credential_limiter.is_locked(_credential_key(user)):
        extra = {"error": LOCKED_MESSAGE, "drafts": drafts}
        return await _render_account(request, user, tab, extra=extra, status_code=HTTP_TOO_MANY_REQUESTS)
    return None


async def _wrong_credential(
    request: Request, user: CurrentUser, tab: AccountTab, drafts: dict[str, str] | None = None
) -> Response:
    credential_limiter.record_failure(_credential_key(user))
    extra = {"error": WRONG_CURRENT_MESSAGE, "error_field": CURRENT_FIELD_NAME, "drafts": drafts}
    return await _render_account(request, user, tab, extra=extra, status_code=HTTP_UNAUTHORIZED)


# ---------- 页面 ----------


@router.get("/account")
async def account_page(
    request: Request, user: CurrentUserDep, tab: AccountTab = AccountTab.PROFILE, notice: AccountNotice | None = None
) -> Response:
    """账号页；``tab`` 取 ``AccountTab``，非法值 422。"""
    return await _render_account(request, user, tab, notice=notice)


@router.get("/account/password")
async def password_page(request: Request, user: CurrentUserDep, notice: AccountNotice | None = None) -> Response:
    """改口令页（``must_change_password`` 为真时只能进这里）。"""
    return await _render_account(request, user, AccountTab.PASSWORD_TAB, notice=notice)


@router.get("/account/totp")
async def totp_page(request: Request, user: CurrentUserDep, notice: AccountNotice | None = None) -> Response:
    """二步验证页（staff 及以上没开 TOTP 时只能进这里）。"""
    return await _render_account(request, user, AccountTab.TOTP, notice=notice)


# ---------- 资料与邮箱验证 ----------


@router.post("/account/profile")
async def update_profile(
    request: Request,
    background: BackgroundTasks,
    csrf: CsrfField,
    user: CurrentUserDep,
    email: Annotated[str, Form(max_length=MAX_EMAIL_LENGTH)],
    nickname: Annotated[str, Form(max_length=MAX_NICKNAME_LENGTH)] = "",
    current: CurrentField = "",
) -> Response:
    """改昵称与邮箱；改邮箱要当前口令，改后邮箱需重新验证。"""
    verify_csrf(request, csrf)
    tab = AccountTab.PROFILE
    normalized = email.strip().lower()
    drafts = {"email": email, "nickname": nickname}
    problem = email_problem(normalized)
    if problem:
        extra = {"error": problem, "error_field": EMAIL_FIELD_NAME, "drafts": drafts}
        return await _render_account(request, user, tab, extra=extra, status_code=HTTP_BAD_REQUEST)
    locked = await _credential_error(request, user, tab, drafts)
    if locked is not None:
        return locked
    auth = get_account_context(request).auth
    result, mail = await auth.update_profile(
        user, nickname=nickname.strip(), email=normalized, current=current, request=request
    )
    if result == ProfileResult.WRONG_CREDENTIAL:
        return await _wrong_credential(request, user, tab, drafts)
    if result == ProfileResult.EMAIL_TAKEN:
        extra = {"error": EMAIL_TAKEN_MESSAGE, "error_field": EMAIL_FIELD_NAME, "drafts": drafts}
        return await _render_account(request, user, tab, extra=extra, status_code=HTTP_BAD_REQUEST)
    if mail is not None:
        background.add_task(auth.deliver, mail)
        return redirect(tab_url(tab, AccountNotice.EMAIL_CHANGED))
    return redirect(tab_url(tab, AccountNotice.PROFILE_SAVED))


@router.post("/account/verify-email/resend")
async def resend_verification(
    request: Request, background: BackgroundTasks, csrf: CsrfField, user: CurrentUserDep
) -> Response:
    """重发邮箱验证邮件；按来源 IP 与按账号各有每小时上限。"""
    verify_csrf(request, csrf)
    tab = AccountTab.PROFILE
    is_allowed = resend_ip_limiter.try_acquire(client_key(request)) and resend_account_limiter.try_acquire(
        _credential_key(user)
    )
    if not is_allowed:
        return redirect(tab_url(tab, AccountNotice.VERIFY_LIMITED))
    auth = get_account_context(request).auth
    result, mail = await auth.prepare_verification_resend(user.id)
    if mail is not None:
        background.add_task(auth.deliver, mail)
    return redirect(tab_url(tab, MAIL_RESULT_NOTICES[result]))


# ---------- 口令 ----------


@router.post("/account/password")
async def change_password(
    request: Request,
    csrf: CsrfField,
    user: CurrentUserDep,
    current: CurrentField,
    new_plain: NewPlainField,
    confirm: ConfirmField,
) -> Response:
    """改口令：其他设备全部下线，当前设备换一个新会话继续登录。"""
    verify_csrf(request, csrf)
    tab = AccountTab.PASSWORD_TAB
    problem = new_plain_problem(new_plain, confirm)
    if problem:
        extra = {"error": problem, "error_field": error_field_of(problem)}
        return await _render_account(request, user, tab, extra=extra, status_code=HTTP_BAD_REQUEST)
    locked = await _credential_error(request, user, tab)
    if locked is not None:
        return locked
    row = await get_account_context(request).auth.change_password(user, current, new_plain, request)
    if row is None:
        return await _wrong_credential(request, user, tab)
    credential_limiter.reset(_credential_key(user))
    start_session(request, row)
    return redirect(tab_url(tab, AccountNotice.CREDENTIAL_CHANGED))


# ---------- TOTP ----------


@router.post("/account/totp/enable")
async def enable_totp(request: Request, csrf: CsrfField, user: CurrentUserDep, code: CodeField) -> Response:
    """确认绑定并开启 TOTP；恢复码只在这次响应里显示一次。"""
    verify_csrf(request, csrf)
    tab = AccountTab.TOTP
    context = get_account_context(request)
    ip = client_key(request)
    if is_totp_locked(ip, user.id):
        return await _render_account(
            request, user, tab, extra={"error": LOCKED_MESSAGE}, status_code=HTTP_TOO_MANY_REQUESTS
        )
    if user.is_totp_enabled:
        # 已开启时不能用会话里残留的待绑定密钥覆盖（要换认证器先关闭，关闭要当前口令）
        request.session.pop(SESSION_TOTP_SETUP_KEY, None)
        extra = {"error": TOTP_ALREADY_ENABLED_MESSAGE}
        return await _render_account(request, user, tab, extra=extra, status_code=HTTP_CONFLICT)
    sealed = request.session.get(SESSION_TOTP_SETUP_KEY)
    seed = context.totp.open_pending_seed(user.id, sealed) if isinstance(sealed, str) else None
    if seed is None:
        extra = {"error": TOTP_SETUP_EXPIRED_MESSAGE}
        return await _render_account(request, user, tab, extra=extra, status_code=HTTP_BAD_REQUEST)
    try:
        codes = await context.totp.enable(user, seed, code, request)
    except TotpAlreadyEnabledError:
        request.session.pop(SESSION_TOTP_SETUP_KEY, None)
        extra = {"error": TOTP_ALREADY_ENABLED_MESSAGE}
        return await _render_account(request, user, tab, extra=extra, status_code=HTTP_CONFLICT)
    if codes is None:
        record_totp_failure(ip, user.id)
        extra = {"error": TOTP_INVALID_MESSAGE, "error_field": CODE_FIELD_NAME}
        return await _render_account(request, user, tab, extra=extra, status_code=HTTP_UNAUTHORIZED)
    # 开启后其他会话已吊销：当前请求换一个新会话继续登录
    await _restart_session(request, user.id)
    refreshed = await current_user(request)
    return await _render_account(request, refreshed or user, tab, extra={"recovery_codes": codes})


@router.post("/account/totp/disable")
async def disable_totp(request: Request, csrf: CsrfField, user: CurrentUserDep, current: CurrentField) -> Response:
    """关闭 TOTP（要当前口令）。staff 及以上关闭后会被要求重新绑定，可用于更换认证器。"""
    verify_csrf(request, csrf)
    tab = AccountTab.TOTP
    locked = await _credential_error(request, user, tab)
    if locked is not None:
        return locked
    context = get_account_context(request)
    if not await context.auth.check_password(user.id, current):
        return await _wrong_credential(request, user, tab)
    credential_limiter.reset(_credential_key(user))
    await context.totp.disable(user, request)
    await _restart_session(request, user.id)
    return redirect(tab_url(tab, AccountNotice.TOTP_DISABLED))


async def _restart_session(request: Request, user_id: int) -> None:
    """会话版本号变了之后，为当前请求按库里的新版本号重新建会话（其他设备的会话保持失效）。"""
    row = await get_account_context(request).auth.get_user(user_id)
    if row is not None:
        start_session(request, row)


# ---------- 导出与注销 ----------


@router.post("/account/export")
async def export_data(request: Request, csrf: CsrfField, user: CurrentUserDep) -> Response:
    """下载自己的数据（JSON 附件）：事务、反馈、群分级、画像与账号资料，不含任何密钥。

    按用户冷却；正文逐条序列化后分块输出，不在内存里拼一整串带缩进的 JSON。
    """
    verify_csrf(request, csrf)
    if not export_limiter.try_acquire(str(user.id)):
        extra = {"error": EXPORT_COOLDOWN_MESSAGE}
        return await _render_account(request, user, AccountTab.DATA, extra=extra, status_code=HTTP_TOO_MANY_REQUESTS)
    payload = await get_account_context(request).account_data.export(user, request)
    headers = {
        CONTENT_DISPOSITION_HEADER: EXPORT_DISPOSITION_TEMPLATE.format(username=user.username),
        CACHE_CONTROL_HEADER: HTML_CACHE_CONTROL,
    }
    return StreamingResponse(_iter_export_json(payload), media_type=EXPORT_MEDIA_TYPE, headers=headers)


def _iter_export_json(payload: dict[str, Any]) -> Iterator[str]:
    """把导出数据逐段序列化成一个 JSON 对象：列表字段一条一行，其余字段整体输出。"""
    yield JSON_OBJECT_OPEN
    for index, (key, value) in enumerate(payload.items()):
        separator = JSON_MEMBER_SEPARATOR if index else ""
        yield f"{separator}\n{json.dumps(key)}: "
        if not isinstance(value, list):
            yield json.dumps(value, ensure_ascii=False)
            continue
        yield JSON_ARRAY_OPEN
        for position, entry in enumerate(value):
            yield (JSON_MEMBER_SEPARATOR if position else "") + "\n" + json.dumps(entry, ensure_ascii=False)
        yield JSON_ARRAY_CLOSE
    yield JSON_OBJECT_CLOSE


@router.post("/account/delete")
async def delete_account(
    request: Request, csrf: CsrfField, user: CurrentUserDep, current: CurrentField, code: CodeField = ""
) -> Response:
    """自助注销：要当前口令（开了 TOTP 的加验证码）；账号与全部数据一并删除。owner 不可注销。"""
    verify_csrf(request, csrf)
    tab = AccountTab.DATA
    if user.is_owner:
        extra = {"error": OWNER_DELETE_MESSAGE}
        return await _render_account(request, user, tab, extra=extra, status_code=HTTP_FORBIDDEN)
    locked = await _credential_error(request, user, tab)
    if locked is not None:
        return locked
    ip = client_key(request)
    if is_totp_locked(ip, user.id):
        extra = {"error": LOCKED_MESSAGE}
        return await _render_account(request, user, tab, extra=extra, status_code=HTTP_TOO_MANY_REQUESTS)
    result = await get_account_context(request).account_data.delete_account(user, DeleteRequest(current, code), request)
    if result == DeleteResult.WRONG_CREDENTIAL:
        return await _wrong_credential(request, user, tab)
    if result == DeleteResult.TOTP_INVALID:
        record_totp_failure(ip, user.id)
        extra = {"error": TOTP_INVALID_MESSAGE, "error_field": CODE_FIELD_NAME}
        return await _render_account(request, user, tab, extra=extra, status_code=HTTP_UNAUTHORIZED)
    if result == DeleteResult.OWNER_FORBIDDEN:
        extra = {"error": OWNER_DELETE_MESSAGE}
        return await _render_account(request, user, tab, extra=extra, status_code=HTTP_FORBIDDEN)
    request.session.clear()
    return redirect(ACCOUNT_DELETED_LOGIN_PATH)
