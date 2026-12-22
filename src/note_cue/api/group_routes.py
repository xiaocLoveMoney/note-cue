"""群分级管理页：全部按当前登录用户取数。"""

from enum import StrEnum
from typing import Annotated

from fastapi import APIRouter, Depends, Form, Path, Query, Request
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
from note_cue.service.quota_service import GroupLimitReachedError

router = APIRouter()
protected = APIRouter(dependencies=[Depends(require_login)])

GROUPS_PATH = "/groups"


class GroupNotice(StrEnum):
    """群分级页操作后的提示（经查询参数传递，取值走白名单）。"""

    LIMIT_REACHED = "limit_reached"


@protected.get(GROUPS_PATH, response_class=HTMLResponse)
async def group_list(
    request: Request, user: CurrentUserDep, notice: Annotated[GroupNotice | None, Query()] = None
) -> HTMLResponse:
    """群分级管理页：当前用户各群分级与近几天消息量、配额，另带今日模型用量与每日预算。"""
    context = get_context(request)
    page_settings = await context.user_settings.get_groups_page_settings(user.id)
    values = {
        "groups": await context.dashboard.list_groups(user.id),
        "tiers": list(GroupTier),
        "stats": await context.dashboard.stats(user.id),
        "daily_budget_usd": page_settings.daily_budget_usd,
        "quota": await context.quotas.get_usage(user.id),
        "is_group_limit_error": notice == GroupNotice.LIMIT_REACHED,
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
    """修改当前用户某个群的分级；别人的群与不存在的群一样返回 404，超过群数上限时带提示跳回。"""
    verify_csrf(request, csrf)
    try:
        await get_context(request).dashboard.update_group_tier(user.id, group_id, tier)
    except InvalidInputError:
        return await render_page(request, "error.html", {"message": "群不存在"}, HTTP_NOT_FOUND)
    except GroupLimitReachedError:
        return redirect(f"{GROUPS_PATH}?notice={GroupNotice.LIMIT_REACHED.value}")
    return redirect(GROUPS_PATH)


router.include_router(protected)
