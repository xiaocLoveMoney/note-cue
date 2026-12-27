"""管理端：概览（``/admin``）：登录后的第一页，先看到要处理的事。只读。"""

from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse

from note_cue.api.security import CurrentUser, PermissionDeniedError, require_permission
from note_cue.api.web_common import render_page
from note_cue.service.user_admin_service import AdminForbiddenError
from note_cue_hub.api.deps import get_context
from note_cue_hub.api.hub_security import CONSOLE_PERMISSION
from note_cue_hub.consts.web_consts import ADMIN_OVERVIEW_PATH, HubNavKey

router = APIRouter()

OverviewUser = Annotated[CurrentUser, Depends(require_permission(CONSOLE_PERMISSION))]


@router.get(ADMIN_OVERVIEW_PATH, response_class=HTMLResponse)
async def overview_page(request: Request, user: OverviewUser) -> HTMLResponse:
    """概览。显示哪些区块由 ``OverviewService`` 按权限决定，没有权限的为 None。"""
    try:
        overview = await get_context(request).overview.load(user)
    except AdminForbiddenError as e:
        raise PermissionDeniedError(str(e)) from e
    values = {"nav": HubNavKey.ADMIN_OVERVIEW.value, "overview": overview}
    return await render_page(request, "admin/overview.html", values)
