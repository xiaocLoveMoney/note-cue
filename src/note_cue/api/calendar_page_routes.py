"""看板日历页（周时间线 / 日程）。ICS 订阅在 ``calendar_routes``，与这里无关。"""

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse

from note_cue.api.deps import get_context
from note_cue.api.qq_board import QqBoardRoute, QqSelectionDep
from note_cue.api.render import HTTP_BAD_REQUEST, render_page
from note_cue.api.security import CurrentUserDep, require_login
from note_cue.consts.calendar_view_consts import MAX_CALENDAR_YEAR, MIN_CALENDAR_YEAR
from note_cue.consts.web_consts import ISO_DATE_LENGTH, CalendarView, NavKey
from note_cue.service.calendar_view_service import is_day_in_range

DATE_OUT_OF_RANGE_MESSAGE = f"日期超出范围（{MIN_CALENDAR_YEAR}–{MAX_CALENDAR_YEAR} 年）"

router = APIRouter(dependencies=[Depends(require_login)], route_class=QqBoardRoute)


@router.get("/calendar", response_class=HTMLResponse)
async def calendar_page(
    request: Request,
    user: CurrentUserDep,
    qq: QqSelectionDep,
    view: Annotated[CalendarView, Query()] = CalendarView.WEEK,
    day: Annotated[str, Query(alias="date", max_length=ISO_DATE_LENGTH)] = "",
) -> HTMLResponse:
    """当前用户的日历页：``date`` 所在那一周的事务（缺省为本周），以及待确认面板。

    ``date`` 格式不对或年份超出允许范围时返回 400。``qq`` 只看来自这些 QQ 的事务。
    """
    try:
        anchor = date.fromisoformat(day) if day else None
    except ValueError:
        return await render_page(request, "error.html", {"message": "日期格式不正确"}, HTTP_BAD_REQUEST)
    if anchor is not None and not is_day_in_range(anchor):
        return await render_page(request, "error.html", {"message": DATE_OUT_OF_RANGE_MESSAGE}, HTTP_BAD_REQUEST)
    context = get_context(request)
    ui = await context.user_settings.get_ui_preferences(user.id)
    # 待确认面板与导航计数共用一份看板快照，一次请求只查一次活跃事务
    snapshot = await context.dashboard.snapshot(user.id, qq=qq.filter)
    calendar = await context.calendar_view.page(
        user.id, view, anchor, is_showing_ignored=ui.is_calendar_showing_ignored, snapshot=snapshot, qq=qq.filter
    )
    values = {"calendar": calendar, "views": list(CalendarView), "nav": NavKey.CALENDAR}
    return await render_page(request, "calendar.html", values, ui=ui, snapshot=snapshot)
