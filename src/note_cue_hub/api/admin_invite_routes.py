"""管理端：邀请码（``/admin/invites*``）。明文只在生成它的那次响应里显示；协管只能看到、吊销自己生成的。"""

from enum import StrEnum
from typing import Annotated

from fastapi import APIRouter, Depends, Form, Path, Query, Request
from fastapi.responses import HTMLResponse, Response

from note_cue.api.security import CurrentUser, PermissionDeniedError, require_permission, verify_csrf
from note_cue.api.web_common import (
    HTTP_BAD_REQUEST,
    HTTP_TOO_MANY_REQUESTS,
    CsrfField,
    invite_register_link,
    redirect,
    render_page,
)
from note_cue.consts.auth_consts import (
    ADMIN_PAGE_SIZE,
    DEFAULT_INVITE_DAYS,
    DEFAULT_INVITE_USES,
    MAX_INVITE_DAYS,
    MAX_INVITE_NOTE_LENGTH,
    MAX_INVITE_USES,
    Permission,
)
from note_cue.consts.web_consts import MAX_PAGE_NUMBER
from note_cue.service.errors import InvalidInputError
from note_cue.service.invite_service import CreatedInvite, InviteLimitError
from note_cue.service.user_admin_service import AdminForbiddenError, AdminTargetNotFoundError
from note_cue_hub.api.admin_user_routes import MAX_RECORD_ID
from note_cue_hub.api.deps import get_context
from note_cue_hub.api.pages import not_found_page
from note_cue_hub.consts.web_consts import ADMIN_INVITES_PATH, HubNavKey

router = APIRouter()

INVITE_NOT_FOUND_MESSAGE = "邀请码不存在或已吊销"
HTTP_OK = 200


class InviteNotice(StrEnum):
    """邀请码操作后的提示。"""

    INVITE_REVOKED = "invite_revoked"
    INVITE_LIMIT = "invite_limit"
    INVALID = "invalid"


InviteUser = Annotated[CurrentUser, Depends(require_permission(Permission.INVITE_MANAGE))]


async def _render_invites(
    request: Request,
    user: CurrentUser,
    page: int,
    *,
    notice: InviteNotice | None = None,
    created: CreatedInvite | None = None,
    typed: dict[str, int | str] | None = None,
    status_code: int = HTTP_OK,
) -> HTMLResponse:
    context = get_context(request)
    base_url = context.settings.public_base_url
    values = {
        "nav": HubNavKey.ADMIN_INVITES.value,
        "listing": await context.invites.list_page(user, page, ADMIN_PAGE_SIZE),
        "notice": notice,
        "created": created,
        "register_link": invite_register_link(base_url, created.code) if created else "",
        "is_register_link_relative": not base_url,
        "typed": typed,
        "limits": {"max_uses": MAX_INVITE_USES, "max_days": MAX_INVITE_DAYS},
        "defaults": {"uses": DEFAULT_INVITE_USES, "days": DEFAULT_INVITE_DAYS},
    }
    return await render_page(request, "admin/invites.html", values, status_code)


@router.get(ADMIN_INVITES_PATH, response_class=HTMLResponse)
async def invites_page(
    request: Request,
    user: InviteUser,
    page: Annotated[int, Query(ge=1, le=MAX_PAGE_NUMBER)] = 1,
    notice: Annotated[InviteNotice | None, Query()] = None,
) -> HTMLResponse:
    """邀请码列表与生成表单。"""
    return await _render_invites(request, user, page, notice=notice)


@router.post(ADMIN_INVITES_PATH, response_class=HTMLResponse)
async def create_invite(
    request: Request,
    user: InviteUser,
    csrf: CsrfField,
    max_uses: Annotated[int, Form(ge=1, le=MAX_INVITE_USES)] = DEFAULT_INVITE_USES,
    valid_days: Annotated[int, Form(ge=1, le=MAX_INVITE_DAYS)] = DEFAULT_INVITE_DAYS,
    note: Annotated[str, Form(max_length=MAX_INVITE_NOTE_LENGTH)] = "",
) -> HTMLResponse:
    """生成邀请码；明文直接显示在这次响应里，只显示一次。"""
    verify_csrf(request, csrf)
    typed = {"max_uses": max_uses, "valid_days": valid_days, "note": note}
    try:
        created = await get_context(request).invites.create(
            user, max_uses=max_uses, valid_days=valid_days, note=note, request=request
        )
    except InvalidInputError:
        return await _render_invites(
            request, user, 1, notice=InviteNotice.INVALID, typed=typed, status_code=HTTP_BAD_REQUEST
        )
    except InviteLimitError:
        return await _render_invites(
            request, user, 1, notice=InviteNotice.INVITE_LIMIT, typed=typed, status_code=HTTP_TOO_MANY_REQUESTS
        )
    except AdminForbiddenError as e:
        raise PermissionDeniedError(str(e)) from e
    return await _render_invites(request, user, 1, created=created)


@router.post(ADMIN_INVITES_PATH + "/{invite_id}/revoke")
async def revoke_invite(
    request: Request, user: InviteUser, invite_id: Annotated[int, Path(ge=1, le=MAX_RECORD_ID)], csrf: CsrfField
) -> Response:
    """吊销邀请码；协管吊销别人生成的按不存在处理。"""
    verify_csrf(request, csrf)
    try:
        await get_context(request).invites.revoke(user, invite_id, request)
    except AdminTargetNotFoundError:
        return await not_found_page(request, INVITE_NOT_FOUND_MESSAGE)
    except AdminForbiddenError as e:
        raise PermissionDeniedError(str(e)) from e
    return redirect(f"{ADMIN_INVITES_PATH}?notice={InviteNotice.INVITE_REVOKED.value}")
