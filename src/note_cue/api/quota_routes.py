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
)
from note_cue.api.deps import get_context
from note_cue.api.render import HTTP_NOT_FOUND, CsrfField, redirect, render_page
from note_cue.api.security import PermissionDeniedError, verify_csrf
from note_cue.consts.quota_consts import QUOTA_FIELD_LENGTH
from note_cue.service.errors import InvalidInputError
from note_cue.service.quota_service import QuotaOverride, QuotaValues
from note_cue.service.user_admin_service import AdminForbiddenError, AdminTargetNotFoundError

router = APIRouter()

QuotaField = Annotated[str, Form(max_length=QUOTA_FIELD_LENGTH)]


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


def _required_number(raw: str) -> int:
    """解析必填的配额字段。

    Raises:
        InvalidInputError: 留空或不是非负整数。
    """
    value = _optional_number(raw)
    if value is None:
        raise InvalidInputError("quota is required")
    return value


@router.post(SYSTEM_PATH + "/quota")
async def update_default_quota(
    request: Request,
    user: SystemUser,
    csrf: CsrfField,
    group_limit: QuotaField = "",
    retention_days: QuotaField = "",
    slot_limit: QuotaField = "",
) -> Response:
    """保存系统默认配额。群数与保留天数必填，0 表示不限制；QQ 数量不能填 0，留空按部署模式取默认值。"""
    verify_csrf(request, csrf)
    notice = AdminNotice.SAVED
    try:
        quota = QuotaValues(
            _required_number(group_limit), _required_number(retention_days), _optional_number(slot_limit)
        )
        await get_context(request).quota_admin.update_defaults(user, quota, request)
    except InvalidInputError:
        notice = AdminNotice.INVALID
    except AdminForbiddenError as e:
        raise PermissionDeniedError(str(e)) from e
    return redirect(f"{SYSTEM_PATH}?notice={notice.value}")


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
