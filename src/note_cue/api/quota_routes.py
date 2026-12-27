"""管理后台的配额表单：系统默认值（系统设置页）与按用户覆盖（用户详情页）。展示由 ``admin_routes`` 的两个页面负责。"""

from typing import Annotated, Any

from fastapi import APIRouter, Form, Request
from fastapi.responses import Response

from note_cue.api.admin_routes import (
    NOT_FOUND_MESSAGE,
    SYSTEM_PATH,
    USERS_PATH,
    AdminNotice,
    SystemUser,
    UserId,
    render_system,
)
from note_cue.api.deps import get_context
from note_cue.api.render import HTTP_NOT_FOUND, CsrfField, redirect, render_page
from note_cue.api.security import PermissionDeniedError, verify_csrf
from note_cue.consts.quota_consts import (
    QUOTA_FIELD_LENGTH,
    QUOTA_RANGES,
    QUOTA_UNLIMITED,
    QUOTAS_WITHOUT_UNLIMITED,
    QuotaKey,
)
from note_cue.service.errors import InvalidInputError
from note_cue.service.quota_service import QuotaOverride, QuotaValues, is_valid_quota
from note_cue.service.user_admin_service import AdminForbiddenError, AdminTargetNotFoundError

router = APIRouter()

QuotaField = Annotated[str, Form(max_length=QUOTA_FIELD_LENGTH)]
DEFAULT_QUOTA_INPUTS = {
    "group_limit": QuotaKey.GROUP_LIMIT,
    "retention_days": QuotaKey.RETENTION_DAYS,
    "slot_limit": QuotaKey.SLOT_LIMIT,
}
"""系统默认配额表单的输入框名 → 配额。"""


def _optional_number(raw: str) -> int | None:
    """解析配额字段；留空返回 None。范围由 Service 层校验。

    Raises:
        InvalidInputError: 不是非负整数。
    """
    text = raw.strip()
    if not text:
        return None
    if not text.isdecimal():
        raise InvalidInputError("quota is not a number")
    return int(text)


def _quota_message(key: QuotaKey) -> str:
    """某一项填得不对时写在那一栏下面的说明。"""
    low, high = QUOTA_RANGES[key]
    if key in QUOTAS_WITHOUT_UNLIMITED:
        return f"请留空，或填 {low} 到 {high} 之间的整数"
    return f"请填 {QUOTA_UNLIMITED}，或 {low} 到 {high} 之间的整数"


def _is_valid_default(key: QuotaKey, raw: str) -> bool:
    """系统默认配额里的一项填得对不对；只有不能填 0 的那一项可以留空。"""
    text = raw.strip()
    if not text:
        return key in QUOTAS_WITHOUT_UNLIMITED
    return text.isdecimal() and is_valid_quota(key, int(text))


@router.post(SYSTEM_PATH + "/quota")
async def update_default_quota(
    request: Request,
    user: SystemUser,
    csrf: CsrfField,
    group_limit: QuotaField = "",
    retention_days: QuotaField = "",
    slot_limit: QuotaField = "",
) -> Response:
    """保存系统默认配额。群数与保留天数必填，0 表示不限制；QQ 数量不能填 0，留空按部署模式取默认值。

    有一项不对时什么都不保存，留在页面上，保留填过的内容。
    """
    verify_csrf(request, csrf)
    typed = {"group_limit": group_limit, "retention_days": retention_days, "slot_limit": slot_limit}
    errors = {
        name: _quota_message(key)
        for name, key in DEFAULT_QUOTA_INPUTS.items()
        if not _is_valid_default(key, typed[name])
    }
    if errors:
        return await render_system(request, user, field_errors=errors, typed=typed)
    quota = QuotaValues(int(group_limit), int(retention_days), _optional_number(slot_limit))
    try:
        await get_context(request).quota_admin.update_defaults(user, quota, request)
    except AdminForbiddenError as e:
        raise PermissionDeniedError(str(e)) from e
    return redirect(f"{SYSTEM_PATH}?notice={AdminNotice.SAVED.value}")


@router.post(USERS_PATH + "/{user_id}/quota")
async def update_user_quota(
    request: Request,
    user: SystemUser,
    user_id: UserId,
    csrf: CsrfField,
    group_limit: QuotaField = "",
    retention_days: QuotaField = "",
    slot_limit: QuotaField = "",
) -> Response:
    """保存某个用户的配额覆盖；留空跟随系统默认值，0 表示不限制（QQ 数量不能填 0）。"""
    verify_csrf(request, csrf)
    notice = AdminNotice.SAVED
    try:
        override = QuotaOverride(
            _optional_number(group_limit), _optional_number(retention_days), _optional_number(slot_limit)
        )
        await get_context(request).quota_admin.update_user_quota(user, user_id, override, request)
    except InvalidInputError:
        notice = AdminNotice.INVALID
    except AdminTargetNotFoundError:
        values: dict[str, Any] = {"message": NOT_FOUND_MESSAGE}
        return await render_page(request, "error.html", values, HTTP_NOT_FOUND)
    except AdminForbiddenError as e:
        raise PermissionDeniedError(str(e)) from e
    return redirect(f"{USERS_PATH}/{user_id}?notice={notice.value}")
