"""侧边面板：下一件事、未来 14 天与月历。

页面可以单独打开；``js/side-panel.js`` 只取其中带 ``data-panel-body`` 的那块放进右侧面板。
"""

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse

from note_cue.api.deps import get_context
from note_cue.api.qq_board import QqBoardRoute, QqSelectionDep
from note_cue.api.render import render_page
from note_cue.api.security import CurrentUserDep, require_login
from note_cue.consts.calendar_view_consts import MAX_CALENDAR_YEAR, MIN_CALENDAR_YEAR
from note_cue.consts.compose_consts import PANEL_PATH
from note_cue.consts.web_consts import RAIL_MONTH_PARAM, RAIL_MONTH_PATTERN, NavKey

router = APIRouter(dependencies=[Depends(require_login)], route_class=QqBoardRoute)

PANEL_TEMPLATE = "panel.html"
PanelMonth = Annotated[str | None, Query(alias=RAIL_MONTH_PARAM)]
"""月历显示哪个月（``YYYY-MM``）。按原样收下再宽松解析：非法值回落到本月，不报 422。"""


def _parse_month(raw: str | None) -> date | None:
    """解析 ``month``：格式不对、月份不在 1–12、年份超出日历允许范围都按本月处理（返回 None）。"""
    match = RAIL_MONTH_PATTERN.fullmatch(raw or "")
    if match is None:
        return None
    year, month = map(int, match.groups())
    if not MIN_CALENDAR_YEAR <= year <= MAX_CALENDAR_YEAR:
        return None
    try:
        return date(year, month, 1)
    except ValueError:
        # 月份不在 1–12
        return None


@router.get(PANEL_PATH, response_class=HTMLResponse)
async def panel_page(
    request: Request, user: CurrentUserDep, qq: QqSelectionDep, month: PanelMonth = None
) -> HTMLResponse:
    """当前用户的侧边面板；``qq`` 只看来自这些 QQ 的事务，有编号不属于自己时返回 404。"""
    dashboard = get_context(request).dashboard
    snapshot = await dashboard.snapshot(user.id, qq=qq.filter)
    values = {
        "nav": NavKey.CALENDAR,
        "rail": dashboard.rail(snapshot, _parse_month(month)),
        "stats": await dashboard.stats(user.id, qq.filter),
    }
    return await render_page(request, PANEL_TEMPLATE, values, snapshot=snapshot)
