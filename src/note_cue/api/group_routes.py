"""群分级管理页：全部按当前登录用户取数。"""

from typing import Annotated

from fastapi import APIRouter, Depends, Form, Path, Request
from fastapi.responses import HTMLResponse, Response

from note_cue.api.deps import get_context
from note_cue.api.render import (
    HTTP_NOT_FOUND,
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
from note_cue.consts.web_consts import (
    NavKey,
)
from note_cue.model.schemas import MAX_GROUP_ID, MIN_GROUP_ID
from note_cue.service.errors import InvalidInputError

router = APIRouter()
protected = APIRouter(dependencies=[Depends(require_login)])


@protected.get("/groups", response_class=HTMLResponse)
async def group_list(request: Request, user: CurrentUserDep) -> HTMLResponse:
    """群分级管理页：当前用户各群分级与近几天消息量，另带今日模型用量与每日预算。"""
    context = get_context(request)
    page_settings = await context.user_settings.get_groups_page_settings(user.id)
    values = {
        "groups": await context.dashboard.list_groups(user.id),
        "tiers": list(GroupTier),
        "stats": await context.dashboard.stats(user.id),
        "daily_budget_usd": page_settings.daily_budget_usd,
        "nav": NavKey.GROUPS,
    }
    return await render_page(request, "groups.html", values, ui=page_settings.ui)


@protected.post("/groups/{group_id}/tier")
async def update_group_tier(
    request: Request,
    user: CurrentUserDep,
    group_id: Annotated[int, Path(ge=MIN_GROUP_ID, le=MAX_GROUP_ID)],
    csrf: CsrfField,
    tier: Annotated[GroupTier, Form()],
) -> Response:
    """修改当前用户某个群的分级；别人的群与不存在的群一样返回 404。"""
    verify_csrf(request, csrf)
    try:
        await get_context(request).dashboard.update_group_tier(user.id, group_id, tier)
    except InvalidInputError:
        return await render_page(request, "error.html", {"message": "群不存在"}, HTTP_NOT_FOUND)
    return redirect("/groups")


router.include_router(protected)
