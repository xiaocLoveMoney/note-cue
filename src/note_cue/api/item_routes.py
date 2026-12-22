"""事务页面：今天、收件箱、全部事务、已归档、详情与反馈、搜索。全部页面服务端渲染，全部按当前登录用户取数。

四个列表页共用一份数据（``ListPage``），按「设置 › 外观」里选的板式渲染成
``lists/focus.html``（聚焦）或 ``lists/triage.html``（分诊）。所有页面都可带 ``qq`` 参数只看某几个 QQ 的事务。
"""

import re
from dataclasses import dataclass
from datetime import date
from typing import Annotated, Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, Path, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import Field, ValidationError

from note_cue.api.deps import get_context
from note_cue.api.forms import CorrectionForm
from note_cue.api.qq_board import (
    DEFAULT_SWITCH_PATH,
    QqBoardRoute,
    QqSelection,
    QqSelectionDep,
    ReturnQq,
    resolve_selection,
)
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
from note_cue.consts.bulk_consts import (
    BULK_BATCH_PARAM,
    BULK_FORM_ID,
    BULK_NOTICE_PARAM,
    BULK_VERDICTS,
    MAX_BULK_ITEMS,
    MAX_SELECT_PARAM_LENGTH,
    SELECT_PARAM,
    BulkNotice,
    SelectMode,
)
from note_cue.consts.calendar_view_consts import MAX_CALENDAR_YEAR, MIN_CALENDAR_YEAR
from note_cue.consts.item_consts import (
    MAX_ACTION_LENGTH,
    MAX_LOCATION_LENGTH,
    MAX_TITLE_LENGTH,
    FeedbackVerdict,
    ItemStatus,
    Urgency,
)
from note_cue.consts.web_consts import (
    DEFAULT_PAGE_SIZE,
    DETAIL_ORIGIN_PARAM,
    HOME_PATHS,
    ISO_DATE_LENGTH,
    LIST_PATHS,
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
from note_cue.service.agenda import ItemView
from note_cue.service.bulk_service import BulkBatchSummary, BulkCriteria
from note_cue.service.dashboard_service import BoardSnapshot, ItemDetail, ListPage
from note_cue.service.errors import (
    BulkBatchNotFoundError,
    BulkLimitError,
    BulkUndoUnavailableError,
    InvalidInputError,
    ItemNotFoundError,
)
from note_cue.service.user_settings_service import UiPreferences

router = APIRouter(dependencies=[Depends(require_login)], route_class=QqBoardRoute)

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
CORRECTION_ERRORS = {
    "title": f"标题没有保存：要填写，最多 {MAX_TITLE_LENGTH} 个字。",
    "start_time": "开始时间没有保存：请选完整的日期和时间，或整个清空。",
    "deadline": "截止时间没有保存：请选完整的日期和时间，或整个清空。",
    "location": f"地点没有保存：最多 {MAX_LOCATION_LENGTH} 个字。",
    "action_required": f"「需要做」没有保存：最多 {MAX_ACTION_LENGTH} 个字。",
}
CORRECTION_ERROR_DEFAULT = "修改没有保存，请检查填写的内容。"
FIRST_MONTH = 1
LAST_MONTH = 12
BulkItemIds = Annotated[list[Annotated[int, Field(ge=1, le=MAX_ITEM_ID)]], Form(alias="item_ids")]
"""批量表单里勾选的事务 id；非数字、0、超出 id 范围的直接 422。条数上限在路由里判断，超出时回到列表页给出提示。"""
ReturnStatus = Annotated[ItemStatus | None, Form()]
ReturnSort = Annotated[str | None, Form(max_length=MAX_SORT_FIELD_LENGTH)]
ReturnPage = Annotated[int | None, Form(ge=1, le=MAX_PAGE_NUMBER)]
ReturnUrgency = Annotated[Urgency | None, Form()]
ReturnKeyword = Annotated[str, Form(alias="return_q", max_length=MAX_SEARCH_LENGTH)]
ReturnItem = Annotated[int | None, Form(ge=1, le=MAX_ITEM_ID)]


@dataclass(frozen=True, slots=True)
class BulkPageState:
    """列表页上批量处理部件要用的数据（模板变量 ``bulk``）。"""

    form_id: str
    select: SelectMode
    """地址里的勾选模式；没有或不合法时为 ``NONE``。"""
    selected_ids: frozenset[int]
    """服务端按勾选模式预先勾上的本页事务。"""
    page_count: int
    """本页列出的事务数。"""
    summary: BulkBatchSummary | None
    """刚完成（或刚撤销）的那次批量操作；地址里没有批次 id、或批次已清理时为 None。"""
    notice: BulkNotice | None

    @property
    def max_items(self) -> int:
        """单次批量操作的上限，提示文案用。"""
        return MAX_BULK_ITEMS

    @property
    def is_matching(self) -> bool:
        """选择了全部符合当前筛选的事务（不止本页）。"""
        return self.select == SelectMode.MATCHING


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


def _parse_enum[E: (SelectMode, BulkNotice)](raw: str | None, enum: type[E]) -> E | None:
    """宽松解析地址里的枚举参数：没有、超长或不在白名单里都按没有处理。"""
    if raw is None or len(raw) > MAX_SELECT_PARAM_LENGTH or raw not in enum:
        return None
    return enum(raw)


def _is_preselected(view: ItemView, mode: SelectMode) -> bool:
    """按勾选模式，这一行是否预先勾上。「已确认」包括已过期但人工确认过相关的。"""
    match mode:
        case SelectMode.ALL | SelectMode.MATCHING:
            return True
        case SelectMode.PENDING:
            return view.item.status == ItemStatus.PENDING
        case SelectMode.CONFIRMED:
            return view.item.status == ItemStatus.CONFIRMED or view.is_confirmed_expired
        case _:
            return False


async def _bulk_state(request: Request, user: CurrentUser, listing: ListPage) -> BulkPageState:
    """读地址里的 ``select`` ``bulk`` ``bulk_notice``（都宽松解析，非法值当作没有），算出批量部件的数据。"""
    params = request.query_params
    mode = _parse_enum(params.get(SELECT_PARAM), SelectMode) or SelectMode.NONE
    selected = frozenset(view.item.id for view in listing.views if _is_preselected(view, mode))
    batch_id = _parse_item_id(params.get(BULK_BATCH_PARAM))
    summary = await get_context(request).bulk.batch_summary(user.id, batch_id) if batch_id is not None else None
    notice = _parse_enum(params.get(BULK_NOTICE_PARAM), BulkNotice)
    return BulkPageState(BULK_FORM_ID, mode, selected, len(listing.views), summary, notice)


def _bulk_carry(request: Request) -> dict[str, object]:
    """页码越界重定向时要带上的批量提示参数（重新校验后的值），免得刚操作完的提示被重定向吞掉。"""
    params = request.query_params
    return {
        BULK_BATCH_PARAM: _parse_item_id(params.get(BULK_BATCH_PARAM)),
        BULK_NOTICE_PARAM: _parse_enum(params.get(BULK_NOTICE_PARAM), BulkNotice),
    }


async def _selected_detail(
    request: Request, user: CurrentUser, listing: ListPage, selected_id: int | None, qq: QqSelection
) -> ItemDetail | None:
    """分诊板式右栏要展开的事务：地址里点名的那条，否则是列表第一条；列表为空则没有。"""
    selected = listing.find(selected_id) or next(iter(listing.views), None)
    if selected is None:
        return None
    try:
        return await get_context(request).dashboard.item_detail(user.id, selected.item.id, qq.filter)
    except ItemNotFoundError:
        # 列表载入之后这条事务被删掉了：右栏留空，列表照常显示
        return None


async def _render_list(
    request: Request,
    user: CurrentUser,
    listing: ListPage,
    selected_id: int | None,
    qq: QqSelection,
    extra: dict[str, Any] | None = None,
    *,
    ui: UiPreferences | None = None,
    snapshot: BoardSnapshot | None = None,
    rail_snapshot: BoardSnapshot | None = None,
    rail_month: str | None = None,
) -> HTMLResponse:
    """按外观偏好里的板式渲染列表页。

    Args:
        qq: 本次请求选了哪些 QQ；传入的快照必须按同样的条件载入。
        ui: 调用方已经读过的外观偏好。
        rail_month: 地址里的 ``month`` 原值，聚焦板式右栏月历显示哪个月；非法或缺省为本月。
        snapshot: 本次请求已载入的任意快照，导航计数直接取它的，省掉计数查询。
        rail_snapshot: 本次请求已载入的全部活跃事务快照，聚焦板式右栏用；没有时聚焦板式现载一份，分诊板式不需要。
    """
    context = get_context(request)
    ui = ui or await context.user_settings.get_ui_preferences(user.id)
    values: dict[str, Any] = {
        "listing": listing,
        "scope": listing.scope,
        "nav": SCOPE_NAV[listing.scope],
        "bulk": await _bulk_state(request, user, listing),
    }
    values.update(extra or {})
    if ui.layout == UiLayout.TRIAGE:
        values["detail"] = await _selected_detail(request, user, listing, selected_id, qq)
        return await render_page(request, TRIAGE_TEMPLATE, values, ui=ui, snapshot=snapshot or rail_snapshot)
    rail_snapshot = rail_snapshot or await context.dashboard.snapshot(user.id, qq=qq.filter)
    values["rail"] = context.dashboard.rail(rail_snapshot, _parse_month(rail_month))
    values["stats"] = await context.dashboard.stats(user.id, qq.filter)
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
    kept = {key: value for key, value in params.items() if value is not None}
    return redirect(f"{path}?{urlencode({**kept, PAGE_PARAM: listing.page_count}, doseq=True)}")


@router.get("/")
async def home(request: Request, user: CurrentUserDep) -> RedirectResponse:
    """进入当前用户在「设置 › 外观」里选的默认首页。"""
    preferences = await get_context(request).user_settings.get_ui_preferences(user.id)
    return redirect(HOME_PATHS[preferences.default_home])


@router.get("/today", response_class=HTMLResponse)
async def today_page(
    request: Request,
    user: CurrentUserDep,
    qq: QqSelectionDep,
    selected: SelectedItem = None,
    month: RailMonth = None,
) -> HTMLResponse:
    """今天：全部活跃事务，按 已逾期 / 今天 / 明天 / 本周 / 之后 / 无日期 分组。"""
    dashboard = get_context(request).dashboard
    snapshot = await dashboard.snapshot(user.id, qq=qq.filter)
    listing = dashboard.agenda(snapshot, ListScope.TODAY)
    return await _render_list(
        request, user, listing, _parse_item_id(selected), qq, rail_snapshot=snapshot, rail_month=month
    )


@router.get("/inbox", response_class=HTMLResponse)
async def inbox_page(
    request: Request,
    user: CurrentUserDep,
    qq: QqSelectionDep,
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
        snapshot, rail_snapshot = await dashboard.snapshot_with_full(
            user.id, statuses=statuses, urgency=urgency, qq=qq.filter
        )
    else:
        snapshot = await dashboard.snapshot(user.id, statuses=statuses, urgency=urgency, qq=qq.filter)
    listing = dashboard.agenda(snapshot, ListScope.INBOX, urgency, sort)
    extra = {"urgency": urgency, "urgencies": list(Urgency), "inbox_sort": sort, "inbox_sorts": list(InboxSortField)}
    return await _render_list(
        request,
        user,
        listing,
        _parse_item_id(selected),
        qq,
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
    qq: QqSelectionDep,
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
        request, user, ListScope.ITEMS, ItemQuery(statuses, sort, page, page_size, qq.filter)
    )
    params = {"status": status, "sort": sort, "page_size": page_size, **qq.query(), **_bulk_carry(request)}
    redirect_response = _last_page_redirect(ITEMS_PATH, listing, params)
    if redirect_response is not None:
        return redirect_response
    extra = {"status": status, "sort": sort, "statuses": list(ItemStatus), "sorts": list(ItemSortField)}
    return await _render_list(
        request, user, listing, _parse_item_id(selected), qq, extra, ui=ui, rail_snapshot=snapshot, rail_month=month
    )


@router.get("/archive", response_class=HTMLResponse, response_model=None)
async def archive_page(
    request: Request,
    user: CurrentUserDep,
    qq: QqSelectionDep,
    page: PageNumber = 1,
    page_size: PageSize = DEFAULT_PAGE_SIZE,
    selected: SelectedItem = None,
    month: RailMonth = None,
) -> HTMLResponse | RedirectResponse:
    """已归档：已忽略与已过期的事务，分页。页码超过总页数时重定向到最后一页。"""
    query = ItemQuery((), ItemSortField.CREATED, page, page_size, qq.filter)
    listing, ui, snapshot = await _paged_list(request, user, ListScope.ARCHIVE, query)
    params = {"page_size": page_size, **qq.query(), **_bulk_carry(request)}
    redirect_response = _last_page_redirect(ARCHIVE_PATH, listing, params)
    if redirect_response is not None:
        return redirect_response
    return await _render_list(
        request, user, listing, _parse_item_id(selected), qq, ui=ui, rail_snapshot=snapshot, rail_month=month
    )


@router.get("/search", response_class=HTMLResponse)
async def search_page(
    request: Request,
    user: CurrentUserDep,
    qq: QqSelectionDep,
    keyword: Annotated[str, Query(alias="q", max_length=MAX_SEARCH_LENGTH)] = "",
    page: PageNumber = 1,
    page_size: PageSize = DEFAULT_PAGE_SIZE,
) -> HTMLResponse:
    """按标题或摘要搜索当前用户的事务。"""
    listing = await get_context(request).dashboard.search(user.id, keyword, page, page_size, qq.filter)
    return await render_page(request, "search.html", {"listing": listing, "keyword": keyword.strip()})


@router.get("/items/{item_id}", response_class=HTMLResponse)
async def item_detail(
    request: Request, user: CurrentUserDep, qq: QqSelectionDep, item_id: ItemId, origin: DetailOrigin = None
) -> HTMLResponse:
    """事务详情：字段、来源消息溯源、反馈表单、推送记录、ICS 同步情况。

    ``from`` 标明从哪个列表点进来（``ReturnTo`` 的值），返回链接回到那里；缺省或不合法时回首页。
    别人的事务与不存在的事务一样返回 404。``qq`` 只记住从哪个视图来的，不限制能看哪条；
    在这里切换 QQ 会回到来源列表：换了 QQ 之后这条事务未必还在那个视图里。
    """
    context = get_context(request)
    try:
        detail = await context.dashboard.item_detail(user.id, item_id, qq.filter)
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
    switch_path = RETURN_PATHS[back_to] if back_to else DEFAULT_SWITCH_PATH
    return await render_page(request, "item_detail.html", values, qq_switch_path=switch_path)


def _correction_error(error: ValidationError) -> str:
    """把纠正表单的校验失败说成人话：指出是哪一栏。"""
    fields = [str(detail["loc"][0]) for detail in error.errors()]
    return next((CORRECTION_ERRORS[field] for field in fields if field in CORRECTION_ERRORS), CORRECTION_ERROR_DEFAULT)


def _is_valid_return_sort(return_to: ReturnTo, value: str) -> bool:
    """``return_sort`` 是否在去向的排序白名单里；去向不带排序时，只要是任一列表页的合法排序即可（随后被丢弃）。"""
    allowed = RETURN_SORT_FIELDS.get(return_to)
    if allowed is not None:
        return value in allowed
    return any(value in fields for fields in RETURN_SORT_FIELDS.values())


def _list_return_query(
    return_to: ReturnTo,
    *,
    status: ItemStatus | None,
    sort: str | None,
    page: int | None,
    urgency: Urgency | None,
    item: int | None,
    qq: QqSelection,
    keyword: str = "",
) -> dict[str, str | list[str]]:
    """回去时带上的查询参数：QQ 筛选总是带上，其余只取去向白名单（``RETURN_QUERY_KEYS``）里的那几个；值都已校验过。"""
    list_values: dict[str, object | None] = {
        "status": status,
        "sort": sort,
        "page": page,
        "urgency": urgency,
        "q": keyword,
    }
    query: dict[str, str | list[str]] = {
        key: str(list_values[key]) for key in RETURN_QUERY_KEYS.get(return_to, ()) if list_values[key]
    }
    query.update(qq.query())
    if item is not None and return_to in RETURN_ITEM_TARGETS:
        query[RETURN_ITEM_KEY] = str(item)
    return query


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
    return_status: ReturnStatus = None,
    return_sort: ReturnSort = None,
    return_page: ReturnPage = None,
    return_urgency: ReturnUrgency = None,
    return_item: ReturnItem = None,
    return_keyword: ReturnKeyword = "",
    return_qq: ReturnQq = [],  # noqa: B006 - FastAPI 每次请求都会复制默认值
) -> Response:
    """提交反馈：相关 / 无关 / 纠正字段。完成后回到 ``return_to`` 指定的页面（白名单）。

    ``return_to`` 为日历时，可带 ``return_view``（日历视图）与 ``return_date``（ISO 日期，同 ``/calendar`` 的
    ``date`` 参数）回到原来那一周；其它去向忽略这两个字段。日期不合法返回 422。

    回到列表页时可带 ``return_status`` ``return_sort`` ``return_page`` ``return_urgency``（按去向取
    ``RETURN_QUERY_KEYS`` 里的那几个）与 ``return_item``（分诊板式选中项），各自按类型与范围校验，
    不合法返回 422；``return_sort`` 按去向各自的排序白名单（``RETURN_SORT_FIELDS``）校验。
    ``return_qq``（可重复）是当前的 QQ 筛选，任何去向都带回去；编号不属于当前用户时返回 404，反馈不执行。
    跳转地址只由校验后的值重新拼出，不会出现站外地址。
    """
    verify_csrf(request, csrf)
    if return_sort and not _is_valid_return_sort(return_to, return_sort):
        return await render_page(request, "error.html", {"message": "排序方式不正确"}, HTTP_UNPROCESSABLE_ENTITY)
    qq = await resolve_selection(request, user, return_qq)
    query = _list_return_query(
        return_to,
        status=return_status,
        sort=return_sort,
        page=return_page,
        urgency=return_urgency,
        item=return_item,
        qq=qq,
        keyword=return_keyword,
    )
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
        except ValidationError as exc:
            message = _correction_error(exc)
            return await render_page(request, "error.html", {"message": message}, HTTP_BAD_REQUEST)
        correction = form.to_correction(context.settings.tz)
    try:
        await context.feedback.submit(user.id, item_id, verdict, correction)
    except ItemNotFoundError:
        return await render_page(request, "error.html", {"message": "事务不存在"}, HTTP_NOT_FOUND)
    target = RETURN_PATHS.get(return_to, f"/items/{item_id}")
    query.update(calendar_query)
    return redirect(f"{target}?{urlencode(query, doseq=True)}" if query else target)


def _list_redirect(scope: ListScope, query: dict[str, str | list[str]], extra: dict[str, str]) -> RedirectResponse:
    """回到列表页；地址只由白名单路径与校验后的参数拼出。"""
    merged = {**query, **extra}
    target = LIST_PATHS[scope]
    return redirect(f"{target}?{urlencode(merged, doseq=True)}" if merged else target)


@router.post("/items/bulk")
async def submit_bulk(
    request: Request,
    user: CurrentUserDep,
    csrf: CsrfField,
    verdict: Annotated[FeedbackVerdict, Form()],
    scope: Annotated[ListScope, Form()],
    item_ids: BulkItemIds = [],  # noqa: B006 - FastAPI 每次请求都会复制默认值，不会被共享改写
    select_all: Annotated[bool, Form()] = False,
    return_status: ReturnStatus = None,
    return_sort: ReturnSort = None,
    return_page: ReturnPage = None,
    return_urgency: ReturnUrgency = None,
    return_item: ReturnItem = None,
    return_qq: ReturnQq = [],  # noqa: B006 - FastAPI 每次请求都会复制默认值
) -> Response:
    """批量确认 / 忽略当前用户的事务：勾选的事务（``item_ids``），或全部符合当前筛选的事务（``select_all``）。

    ``select_all`` 时不看 ``item_ids``，由服务端按 ``scope`` 与 ``return_status`` / ``return_urgency`` /
    ``return_sort`` / ``return_qq``（与列表页同口径）重新计算集合，页面过期也不会改到别的事务。
    完成后回到 ``scope`` 对应的列表页，带上原来的筛选 / 排序 / 页码与批次 id（显示「已忽略 N 条 · 撤销」）；
    没勾选或逐条勾选超过 ``MAX_BULK_ITEMS`` 时不执行，带 ``bulk_notice`` 回去提示。
    勾选里含别人的或不存在的事务时整批不执行，返回 404。verdict 只接受确认相关、忽略；排序不在白名单里返回 422。
    """
    verify_csrf(request, csrf)
    return_to = ReturnTo(scope.value)
    if verdict not in BULK_VERDICTS:
        return await render_page(request, "error.html", {"message": "批量操作只支持确认和忽略"}, HTTP_BAD_REQUEST)
    if return_sort and not _is_valid_return_sort(return_to, return_sort):
        return await render_page(request, "error.html", {"message": "排序方式不正确"}, HTTP_UNPROCESSABLE_ENTITY)
    qq = await resolve_selection(request, user, return_qq)
    query = _list_return_query(
        return_to,
        status=return_status,
        sort=return_sort,
        page=return_page,
        urgency=return_urgency,
        item=return_item,
        qq=qq,
    )
    bulk = get_context(request).bulk
    try:
        if select_all:
            criteria = BulkCriteria(
                scope=scope,
                status=return_status if scope == ListScope.ITEMS else None,
                urgency=return_urgency if scope == ListScope.INBOX else None,
                sort=ItemSortField(return_sort) if scope == ListScope.ITEMS and return_sort else ItemSortField.CREATED,
                qq=qq.filter,
            )
            summary = await bulk.apply_to_matching(user.id, verdict, criteria)
        else:
            summary = await bulk.apply_to_ids(user.id, verdict, item_ids)
    except BulkLimitError:
        return _list_redirect(scope, query, {BULK_NOTICE_PARAM: BulkNotice.TOO_MANY})
    except InvalidInputError:
        return _list_redirect(scope, query, {BULK_NOTICE_PARAM: BulkNotice.EMPTY})
    except ItemNotFoundError:
        return await render_page(request, "error.html", {"message": "事务不存在"}, HTTP_NOT_FOUND)
    return _list_redirect(scope, query, {BULK_BATCH_PARAM: str(summary.batch_id)})


@router.post("/items/bulk/undo")
async def undo_bulk(
    request: Request,
    user: CurrentUserDep,
    csrf: CsrfField,
    batch_id: Annotated[int, Form(ge=1, le=MAX_ITEM_ID)],
    scope: Annotated[ListScope, Form()],
    return_status: ReturnStatus = None,
    return_sort: ReturnSort = None,
    return_page: ReturnPage = None,
    return_urgency: ReturnUrgency = None,
    return_item: ReturnItem = None,
    return_qq: ReturnQq = [],  # noqa: B006 - FastAPI 每次请求都会复制默认值
) -> Response:
    """撤销一次批量操作：只恢复之后没再被改过的事务。

    过了 ``BULK_UNDO_WINDOW_SECONDS`` 或已撤销过时不执行，带 ``bulk_notice`` 回到列表页提示；批次不存在（含已清理）
    或是别人的返回 404。回去的地址规则同 ``submit_bulk``。
    """
    verify_csrf(request, csrf)
    return_to = ReturnTo(scope.value)
    if return_sort and not _is_valid_return_sort(return_to, return_sort):
        return await render_page(request, "error.html", {"message": "排序方式不正确"}, HTTP_UNPROCESSABLE_ENTITY)
    qq = await resolve_selection(request, user, return_qq)
    query = _list_return_query(
        return_to,
        status=return_status,
        sort=return_sort,
        page=return_page,
        urgency=return_urgency,
        item=return_item,
        qq=qq,
    )
    try:
        summary = await get_context(request).bulk.undo(user.id, batch_id)
    except BulkBatchNotFoundError:
        values = {"message": "批量操作不存在或已清理"}
        return await render_page(request, "error.html", values, HTTP_NOT_FOUND)
    except BulkUndoUnavailableError:
        return _list_redirect(scope, query, {BULK_NOTICE_PARAM: BulkNotice.UNDO_EXPIRED})
    return _list_redirect(scope, query, {BULK_BATCH_PARAM: str(summary.batch_id)})
