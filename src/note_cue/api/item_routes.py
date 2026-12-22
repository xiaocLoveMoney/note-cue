"""事务页面：今天、收件箱、全部事务、已归档、详情与反馈、搜索。全部页面服务端渲染，全部按当前登录用户取数。

四个列表页共用一份数据（``ListPage``），按「设置 › 外观」里选的板式渲染成
``lists/focus.html``（聚焦）或 ``lists/triage.html``（分诊）。
"""

import re
from datetime import date
from typing import Annotated, Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, Path, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import ValidationError

from note_cue.api.deps import get_context
from note_cue.api.forms import CorrectionForm
from note_cue.api.render import (
    HTTP_BAD_REQUEST,
    HTTP_NOT_FOUND,
    HTTP_UNPROCESSABLE_ENTITY,
    MAX_ITEM_ID,
    CsrfField,
    redirect,
    render_page,
)
from note_cue.api.security import CurrentUser, CurrentUserDep, require_login, verify_csrf
from note_cue.consts.calendar_view_consts import MAX_CALENDAR_YEAR, MIN_CALENDAR_YEAR
from note_cue.consts.item_consts import FeedbackVerdict, ItemStatus, Urgency
from note_cue.consts.web_consts import (
    DEFAULT_PAGE_SIZE,
    DETAIL_ORIGIN_PARAM,
    HOME_PATHS,
    ISO_DATE_LENGTH,
    MAX_DETAIL_ORIGIN_LENGTH,
    MAX_FEEDBACK_FIELD_LENGTH,
    MAX_PAGE_NUMBER,
    MAX_PAGE_SIZE,
    MAX_SEARCH_LENGTH,
    MAX_SORT_FIELD_LENGTH,
    RAIL_MONTH_LENGTH,
    RAIL_MONTH_PARAM,
    RAIL_MONTH_PATTERN,
    RETURN_ITEM_KEY,
    RETURN_ITEM_TARGETS,
    RETURN_PATHS,
    RETURN_QUERY_KEYS,
    RETURN_SORT_FIELDS,
    CalendarView,
    InboxSortField,
    ItemSortField,
    ListScope,
    NavKey,
    ReturnTo,
    UiLayout,
)
from note_cue.dao.item_dao import ItemQuery
from note_cue.labels import ORIGIN_LABELS
from note_cue.service.dashboard_service import BoardSnapshot, ItemDetail, ListPage
from note_cue.service.errors import ItemNotFoundError
from note_cue.service.user_settings_service import UiPreferences

router = APIRouter(dependencies=[Depends(require_login)])

FOCUS_TEMPLATE = "lists/focus.html"
TRIAGE_TEMPLATE = "lists/triage.html"
SCOPE_NAV: dict[ListScope, NavKey] = {
    ListScope.TODAY: NavKey.TODAY,
    ListScope.INBOX: NavKey.INBOX,
    ListScope.ITEMS: NavKey.ITEMS,
    ListScope.ARCHIVE: NavKey.ARCHIVE,
}
SelectedItem = Annotated[str | None, Query(alias="item")]
"""分诊板式选中的事务 id。按原样收下再由 ``_parse_item_id`` 宽松解析：非法值当作没有选中，不报 422。"""
ITEM_ID_PATTERN = re.compile(r"[1-9][0-9]{0,9}")
"""合法事务 id 的写法：不以 0 开头的十位以内数字（再与 ``MAX_ITEM_ID`` 比较）。"""
ITEMS_PATH = RETURN_PATHS[ReturnTo.ITEMS]
ARCHIVE_PATH = RETURN_PATHS[ReturnTo.ARCHIVE]
PAGE_PARAM = "page"
PageNumber = Annotated[int, Query(ge=1, le=MAX_PAGE_NUMBER)]
PageSize = Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)]
ItemId = Annotated[int, Path(ge=1, le=MAX_ITEM_ID)]
FeedbackText = Annotated[str, Form(max_length=MAX_FEEDBACK_FIELD_LENGTH)]
RailMonth = Annotated[str | None, Query(alias=RAIL_MONTH_PARAM)]
"""聚焦板式右栏月历的月份。按原样收下再由 ``_parse_month`` 宽松解析：非法值回落到本月，不报 422。"""
DetailOrigin = Annotated[str | None, Query(alias=DETAIL_ORIGIN_PARAM)]
"""详情页的来源列表。按原样收下再由 ``_parse_origin`` 宽松解析：非法值按没有来源处理。"""
DEFAULT_BACK_PATH = "/"
DEFAULT_BACK_LABEL = "返回"
ORIGIN_NAV: dict[ReturnTo, NavKey] = {
    ReturnTo.TODAY: NavKey.TODAY,
    ReturnTo.INBOX: NavKey.INBOX,
    ReturnTo.ITEMS: NavKey.ITEMS,
    ReturnTo.ARCHIVE: NavKey.ARCHIVE,
    ReturnTo.CALENDAR: NavKey.CALENDAR,
}
"""详情页侧栏高亮跟着来源走；来源是搜索或没有来源时高亮「全部事务」。"""
FIRST_MONTH = 1
LAST_MONTH = 12


def _parse_item_id(raw: str | None) -> int | None:
    """解析地址里的 ``item``：非数字、0、负数、超出 id 范围都按没有选中处理。"""
    if raw is None or ITEM_ID_PATTERN.fullmatch(raw) is None:
        return None
    item_id = int(raw)
    return item_id if item_id <= MAX_ITEM_ID else None


def _parse_month(raw: str | None) -> date | None:
    """解析地址里的 ``month``（``YYYY-MM``）：格式不对、月份不在 1–12、年份超出日历允许范围都按本月处理。"""
    if raw is None or len(raw) != RAIL_MONTH_LENGTH:
        return None
    match = RAIL_MONTH_PATTERN.fullmatch(raw)
    if match is None:
        return None
    year, month = int(match.group(1)), int(match.group(2))
    is_valid = MIN_CALENDAR_YEAR <= year <= MAX_CALENDAR_YEAR and FIRST_MONTH <= month <= LAST_MONTH
    return date(year, month, 1) if is_valid else None


def _parse_origin(raw: str | None) -> ReturnTo | None:
    """解析详情页的 ``from``：只认 ``ReturnTo`` 里有列表页地址的取值，其余（含 ``detail``、超长）按没有来源处理。"""
    if raw is None or len(raw) > MAX_DETAIL_ORIGIN_LENGTH or raw not in RETURN_PATHS:
        return None
    return ReturnTo(raw)


async def _selected_detail(
    request: Request, user: CurrentUser, listing: ListPage, selected_id: int | None
) -> ItemDetail | None:
    """分诊板式右栏要展开的事务：地址里点名的那条，否则是列表第一条；列表为空则没有。"""
    selected = listing.find(selected_id) or next(iter(listing.views), None)
    if selected is None:
        return None
    try:
        return await get_context(request).dashboard.item_detail(user.id, selected.item.id)
    except ItemNotFoundError:
        # 列表载入之后这条事务被删掉了：右栏留空，列表照常显示
        return None


async def _render_list(
    request: Request,
    user: CurrentUser,
    listing: ListPage,
    selected_id: int | None,
    extra: dict[str, Any] | None = None,
    *,
    ui: UiPreferences | None = None,
    snapshot: BoardSnapshot | None = None,
    rail_snapshot: BoardSnapshot | None = None,
    rail_month: str | None = None,
) -> HTMLResponse:
    """按外观偏好里的板式渲染列表页。

    Args:
        ui: 调用方已经读过的外观偏好。
        rail_month: 地址里的 ``month`` 原值，聚焦板式右栏月历显示哪个月；非法或缺省为本月。
        snapshot: 本次请求已载入的任意快照，导航计数直接取它的，省掉计数查询。
        rail_snapshot: 本次请求已载入的全部活跃事务快照，聚焦板式右栏用；没有时聚焦板式现载一份，分诊板式不需要。
    """
    context = get_context(request)
    ui = ui or await context.user_settings.get_ui_preferences(user.id)
    values: dict[str, Any] = {"listing": listing, "scope": listing.scope, "nav": SCOPE_NAV[listing.scope]}
    values.update(extra or {})
    if ui.layout == UiLayout.TRIAGE:
        values["detail"] = await _selected_detail(request, user, listing, selected_id)
        return await render_page(request, TRIAGE_TEMPLATE, values, ui=ui, snapshot=snapshot or rail_snapshot)
    rail_snapshot = rail_snapshot or await context.dashboard.snapshot(user.id)
    values["rail"] = context.dashboard.rail(rail_snapshot, _parse_month(rail_month))
    values["stats"] = await context.dashboard.stats(user.id)
    return await render_page(request, FOCUS_TEMPLATE, values, ui=ui, snapshot=rail_snapshot)


async def _paged_list(
    request: Request, user: CurrentUser, scope: ListScope, query: ItemQuery
) -> tuple[ListPage, UiPreferences, BoardSnapshot | None]:
    """分页列表页的数据；聚焦板式顺带载入右栏快照（同一次会话），分诊板式不载入。"""
    context = get_context(request)
    ui = await context.user_settings.get_ui_preferences(user.id)
    if ui.layout == UiLayout.FOCUS:
        listing, snapshot = await context.dashboard.paged_with_snapshot(user.id, scope, query)
        return listing, ui, snapshot
    return await context.dashboard.paged(user.id, scope, query), ui, None


def _last_page_redirect(path: str, listing: ListPage, params: dict[str, object]) -> RedirectResponse | None:
    """页码超过总页数时重定向到最后一页；查询串只由校验过的参数重新拼出。"""
    if listing.page <= listing.page_count:
        return None
    kept = {key: str(value) for key, value in params.items() if value is not None}
    return redirect(f"{path}?{urlencode({**kept, PAGE_PARAM: listing.page_count})}")


@router.get("/")
async def home(request: Request, user: CurrentUserDep) -> RedirectResponse:
    """进入当前用户在「设置 › 外观」里选的默认首页。"""
    preferences = await get_context(request).user_settings.get_ui_preferences(user.id)
    return redirect(HOME_PATHS[preferences.default_home])


@router.get("/today", response_class=HTMLResponse)
async def today_page(
    request: Request, user: CurrentUserDep, selected: SelectedItem = None, month: RailMonth = None
) -> HTMLResponse:
    """今天：全部活跃事务，按 已逾期 / 今天 / 明天 / 本周 / 之后 / 无日期 分组。"""
    dashboard = get_context(request).dashboard
    snapshot = await dashboard.snapshot(user.id)
    listing = dashboard.agenda(snapshot, ListScope.TODAY)
    return await _render_list(
        request, user, listing, _parse_item_id(selected), rail_snapshot=snapshot, rail_month=month
    )


@router.get("/inbox", response_class=HTMLResponse)
async def inbox_page(
    request: Request,
    user: CurrentUserDep,
    urgency: Annotated[Urgency | None, Query()] = None,
    sort: Annotated[InboxSortField, Query()] = InboxSortField.URGENCY,
    selected: SelectedItem = None,
    month: RailMonth = None,
) -> HTMLResponse:
    """收件箱：待确认的事务，默认按时间分组；可按紧急度筛选，可改按截止时间或创建时间平铺排序。"""
    context = get_context(request)
    dashboard = context.dashboard
    ui = await context.user_settings.get_ui_preferences(user.id)
    # 只载入待确认（和所选紧急度）的事务，截断与总数都按收件箱自己的口径；聚焦板式右栏另要全部活跃事务
    statuses = (ItemStatus.PENDING,)
    rail_snapshot = None
    if ui.layout == UiLayout.FOCUS:
        snapshot, rail_snapshot = await dashboard.snapshot_with_full(user.id, statuses=statuses, urgency=urgency)
    else:
        snapshot = await dashboard.snapshot(user.id, statuses=statuses, urgency=urgency)
    listing = dashboard.agenda(snapshot, ListScope.INBOX, urgency, sort)
    extra = {"urgency": urgency, "urgencies": list(Urgency), "inbox_sort": sort, "inbox_sorts": list(InboxSortField)}
    return await _render_list(
        request,
        user,
        listing,
        _parse_item_id(selected),
        extra,
        ui=ui,
        snapshot=snapshot,
        rail_snapshot=rail_snapshot,
        rail_month=month,
    )


@router.get("/items", response_class=HTMLResponse, response_model=None)
async def item_list(
    request: Request,
    user: CurrentUserDep,
    status: Annotated[ItemStatus | None, Query()] = None,
    sort: Annotated[ItemSortField, Query()] = ItemSortField.CREATED,
    page: PageNumber = 1,
    page_size: PageSize = DEFAULT_PAGE_SIZE,
    selected: SelectedItem = None,
    month: RailMonth = None,
) -> HTMLResponse | RedirectResponse:
    """全部事务：按状态筛选、白名单字段排序、分页。页码超过总页数时重定向到最后一页。"""
    statuses = (status,) if status is not None else ()
    listing, ui, snapshot = await _paged_list(
        request, user, ListScope.ITEMS, ItemQuery(statuses, sort, page, page_size)
    )
    params = {"status": status, "sort": sort, "page_size": page_size}
    redirect_response = _last_page_redirect(ITEMS_PATH, listing, params)
    if redirect_response is not None:
        return redirect_response
    extra = {"status": status, "sort": sort, "statuses": list(ItemStatus), "sorts": list(ItemSortField)}
    return await _render_list(
        request, user, listing, _parse_item_id(selected), extra, ui=ui, rail_snapshot=snapshot, rail_month=month
    )


@router.get("/archive", response_class=HTMLResponse, response_model=None)
async def archive_page(
    request: Request,
    user: CurrentUserDep,
    page: PageNumber = 1,
    page_size: PageSize = DEFAULT_PAGE_SIZE,
    selected: SelectedItem = None,
    month: RailMonth = None,
) -> HTMLResponse | RedirectResponse:
    """已归档：已忽略与已过期的事务，分页。页码超过总页数时重定向到最后一页。"""
    query = ItemQuery((), ItemSortField.CREATED, page, page_size)
    listing, ui, snapshot = await _paged_list(request, user, ListScope.ARCHIVE, query)
    redirect_response = _last_page_redirect(ARCHIVE_PATH, listing, {"page_size": page_size})
    if redirect_response is not None:
        return redirect_response
    return await _render_list(
        request, user, listing, _parse_item_id(selected), ui=ui, rail_snapshot=snapshot, rail_month=month
    )


@router.get("/search", response_class=HTMLResponse)
async def search_page(
    request: Request,
    user: CurrentUserDep,
    keyword: Annotated[str, Query(alias="q", max_length=MAX_SEARCH_LENGTH)] = "",
    page: PageNumber = 1,
    page_size: PageSize = DEFAULT_PAGE_SIZE,
) -> HTMLResponse:
    """按标题或摘要搜索当前用户的事务。"""
    listing = await get_context(request).dashboard.search(user.id, keyword, page, page_size)
    return await render_page(request, "search.html", {"listing": listing, "keyword": keyword.strip()})


@router.get("/items/{item_id}", response_class=HTMLResponse)
async def item_detail(
    request: Request, user: CurrentUserDep, item_id: ItemId, origin: DetailOrigin = None
) -> HTMLResponse:
    """事务详情：字段、来源消息溯源、反馈表单、推送记录、ICS 同步情况。

    ``from`` 标明从哪个列表点进来（``ReturnTo`` 的值），返回链接回到那里；缺省或不合法时回首页。
    别人的事务与不存在的事务一样返回 404。
    """
    context = get_context(request)
    try:
        detail = await context.dashboard.item_detail(user.id, item_id)
    except ItemNotFoundError:
        return await render_page(request, "error.html", {"message": "事务不存在"}, HTTP_NOT_FOUND)
    calendar_sync = await context.calendar.sync_state(user.id, detail.item)
    back_to = _parse_origin(origin)
    values = {
        "detail": detail,
        "nav": ORIGIN_NAV.get(back_to, NavKey.ITEMS) if back_to else NavKey.ITEMS,
        "calendar_sync": calendar_sync,
        "back_href": RETURN_PATHS[back_to] if back_to else DEFAULT_BACK_PATH,
        "back_label": ORIGIN_LABELS[back_to] if back_to else DEFAULT_BACK_LABEL,
    }
    return await render_page(request, "item_detail.html", values)


def _is_valid_return_sort(return_to: ReturnTo, value: str) -> bool:
    """``return_sort`` 是否在去向的排序白名单里；去向不带排序时，只要是任一列表页的合法排序即可（随后被丢弃）。"""
    allowed = RETURN_SORT_FIELDS.get(return_to)
    if allowed is not None:
        return value in allowed
    return any(value in fields for fields in RETURN_SORT_FIELDS.values())


@router.post("/items/{item_id}/feedback")
async def submit_feedback(
    request: Request,
    user: CurrentUserDep,
    item_id: ItemId,
    csrf: CsrfField,
    verdict: Annotated[FeedbackVerdict, Form()],
    return_to: Annotated[ReturnTo, Form()] = ReturnTo.DETAIL,
    title: FeedbackText = "",
    start_time: FeedbackText = "",
    deadline: FeedbackText = "",
    location: FeedbackText = "",
    action_required: FeedbackText = "",
    return_view: Annotated[CalendarView | None, Form()] = None,
    return_date: Annotated[str, Form(max_length=ISO_DATE_LENGTH)] = "",
    return_status: Annotated[ItemStatus | None, Form()] = None,
    return_sort: Annotated[str | None, Form(max_length=MAX_SORT_FIELD_LENGTH)] = None,
    return_page: Annotated[int | None, Form(ge=1, le=MAX_PAGE_NUMBER)] = None,
    return_urgency: Annotated[Urgency | None, Form()] = None,
    return_item: Annotated[int | None, Form(ge=1, le=MAX_ITEM_ID)] = None,
) -> Response:
    """提交反馈：相关 / 无关 / 纠正字段。完成后回到 ``return_to`` 指定的页面（白名单）。

    ``return_to`` 为日历时，可带 ``return_view``（日历视图）与 ``return_date``（ISO 日期，同 ``/calendar`` 的
    ``date`` 参数）回到原来那一周；其它去向忽略这两个字段。日期不合法返回 422。

    回到列表页时可带 ``return_status`` ``return_sort`` ``return_page`` ``return_urgency``（按去向取
    ``RETURN_QUERY_KEYS`` 里的那几个）与 ``return_item``（分诊板式选中项），各自按类型与范围校验，
    不合法返回 422；``return_sort`` 按去向各自的排序白名单（``RETURN_SORT_FIELDS``）校验。
    跳转地址只由校验后的值重新拼出，不会出现站外地址。
    """
    verify_csrf(request, csrf)
    if return_sort and not _is_valid_return_sort(return_to, return_sort):
        return await render_page(request, "error.html", {"message": "排序方式不正确"}, HTTP_UNPROCESSABLE_ENTITY)
    list_values: dict[str, object | None] = {
        "status": return_status,
        "sort": return_sort,
        "page": return_page,
        "urgency": return_urgency,
    }
    query = {key: str(list_values[key]) for key in RETURN_QUERY_KEYS.get(return_to, ()) if list_values[key]}
    if return_item is not None and return_to in RETURN_ITEM_TARGETS:
        query[RETURN_ITEM_KEY] = str(return_item)
    calendar_query: dict[str, str] = {}
    if return_to == ReturnTo.CALENDAR:
        if return_view is not None:
            calendar_query["view"] = return_view.value
        if return_date:
            try:
                # 用解析后的日期重新格式化，跳转地址里不出现用户原样输入的字符串
                calendar_query["date"] = date.fromisoformat(return_date).isoformat()
            except ValueError:
                return await render_page(
                    request, "error.html", {"message": "日期格式不正确"}, HTTP_UNPROCESSABLE_ENTITY
                )
    context = get_context(request)
    correction = None
    if verdict == FeedbackVerdict.CORRECTED:
        try:
            form = CorrectionForm(
                title=title,
                start_time=start_time,
                deadline=deadline,
                location=location,
                action_required=action_required,
            )
        except ValidationError:
            return await render_page(request, "error.html", {"message": "纠正内容不合法"}, HTTP_BAD_REQUEST)
        correction = form.to_correction(context.settings.tz)
    try:
        await context.feedback.submit(user.id, item_id, verdict, correction)
    except ItemNotFoundError:
        return await render_page(request, "error.html", {"message": "事务不存在"}, HTTP_NOT_FOUND)
    target = RETURN_PATHS.get(return_to, f"/items/{item_id}")
    query.update(calendar_query)
    return redirect(f"{target}?{urlencode(query)}" if query else target)
