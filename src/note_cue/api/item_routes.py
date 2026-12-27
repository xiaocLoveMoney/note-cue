"""事务页面：今天、收件箱、已加星标、已延后、全部事务、已归档、详情与反馈、搜索。全部页面服务端渲染，按当前登录用户取数。

六个列表页共用一份数据（``ListPage``）和一个模板 ``lists/list.html``。所有页面都可带 ``qq`` 参数只看某几个 QQ 的事务。
"""

import re
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Annotated, Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, Path, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import Field, ValidationError

from note_cue.api.deps import get_context, get_item_state
from note_cue.api.forms import CorrectionForm
from note_cue.api.qq_board import DEFAULT_SWITCH_PATH, QqSelection, QqSelectionDep
from note_cue.api.render import (
    HTTP_BAD_REQUEST,
    HTTP_NOT_FOUND,
    HTTP_TOO_MANY_REQUESTS,
    HTTP_UNPROCESSABLE_ENTITY,
    MAX_ITEM_ID,
    CsrfField,
    redirect,
    render_page,
    return_query,
)
from note_cue.api.return_target import ReturnFields, ReturnFieldsDep, ReturnRoute, parse_origin, resolve_return
from note_cue.api.security import CurrentUser, CurrentUserDep, WindowRateLimiter, require_login, verify_csrf
from note_cue.clock import now_millis
from note_cue.consts.bulk_consts import (
    BULK_BATCH_PARAM,
    BULK_FORM_ID,
    BULK_MAX_PER_HOUR,
    BULK_NOTICE_PARAM,
    BULK_STATE_NOTICES,
    BULK_VERDICTS,
    MAX_BULK_ITEMS,
    MAX_SELECT_PARAM_LENGTH,
    SELECT_PARAM,
    VERDICT_NOTICES,
    BulkAction,
    BulkNotice,
    SelectMode,
)
from note_cue.consts.item_consts import (
    MAX_ACTION_LENGTH,
    MAX_LOCATION_LENGTH,
    MAX_TITLE_LENGTH,
    FeedbackVerdict,
    ItemStatus,
    Urgency,
)
from note_cue.consts.snooze_consts import (
    MAX_SNOOZE_DAYS,
    MAX_SNOOZE_UNTIL_LENGTH,
    MAX_UTC_OFFSET_MINUTES,
    MIN_UTC_OFFSET_MINUTES,
    SnoozePreset,
)
from note_cue.consts.web_consts import (
    DEFAULT_PAGE_SIZE,
    DETAIL_NEXT_PARAM,
    DETAIL_ORIGIN_PARAM,
    DETAIL_PREVIOUS_PARAM,
    HOME_PATHS,
    LIST_PATHS,
    MAX_FEEDBACK_FIELD_LENGTH,
    MAX_PAGE_NUMBER,
    MAX_PAGE_SIZE,
    MAX_SEARCH_LENGTH,
    NUL,
    NUL_FREE_PATTERN,
    RETURN_PATHS,
    RETURN_QUERY_KEYS,
    RETURN_SORT_FIELDS,
    InboxSortField,
    ItemSortField,
    ListScope,
    NavKey,
    ReadingPane,
    ReturnTo,
)
from note_cue.dao.item_dao import ItemQuery, Neighbors
from note_cue.labels import ORIGIN_LABELS
from note_cue.service.agenda import ItemView
from note_cue.service.bulk_service import BulkBatchSummary, BulkCriteria, BulkStateChange
from note_cue.service.dashboard_service import AGENDA_SCOPES, BoardSnapshot, ItemDetail, ListPage, agenda_statuses
from note_cue.service.errors import (
    BulkBatchNotFoundError,
    BulkLimitError,
    BulkUndoUnavailableError,
    InvalidInputError,
    ItemNotFoundError,
)
from note_cue.service.item_state_service import ItemNotSnoozableError, resolve_snooze_time

router = APIRouter(dependencies=[Depends(require_login)], route_class=ReturnRoute)

LIST_TEMPLATE = "lists/list.html"
SCOPE_NAV: dict[ListScope, NavKey] = {scope: NavKey(scope.value) for scope in ListScope}
SelectedItem = Annotated[str | None, Query(alias="item")]
"""右侧分屏里打开的事务 id。按原样收下再由 ``_parse_item_id`` 宽松解析：非法值当作没有选中，不报 422。"""
ITEM_ID_PATTERN = re.compile(r"[1-9][0-9]{0,9}")
"""合法事务 id 的写法：不以 0 开头的十位以内数字（再与 ``MAX_ITEM_ID`` 比较）。"""
PAGE_PARAM = "page"
PageNumber = Annotated[int, Query(ge=1, le=MAX_PAGE_NUMBER)]
PageSize = Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)]
ItemId = Annotated[int, Path(ge=1, le=MAX_ITEM_ID)]
FeedbackText = Annotated[str, Form(max_length=MAX_FEEDBACK_FIELD_LENGTH)]
DetailOrigin = Annotated[str | None, Query(alias=DETAIL_ORIGIN_PARAM)]
"""详情页的来源列表。按原样收下再由 ``parse_origin`` 宽松解析：非法值按没有来源处理。"""
DEFAULT_BACK_PATH = "/"
DEFAULT_BACK_LABEL = "返回"
ORIGIN_NAV: dict[ReturnTo | None, NavKey] = {
    origin: NavKey(origin.value) for origin in RETURN_PATHS if origin in NavKey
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
ITEM_NOT_FOUND_MESSAGE = "事务不存在"
SNOOZE_TIME_MESSAGE = f"延后没有保存：请选一个晚于现在、不超过 {MAX_SNOOZE_DAYS} 天的时间。"
BULK_RATE_LIMITED_MESSAGE = f"批量操作太频繁了，每小时最多 {BULK_MAX_PER_HOUR} 次。这次没有执行，请过一会儿再试。"
bulk_limiter = WindowRateLimiter(BULK_MAX_PER_HOUR)
"""按用户 id 计数，批量操作与它的撤销共用；校验没通过的提交不占次数。"""
NOT_SNOOZABLE_MESSAGE = "延后没有保存：已忽略或已过期的事务不能延后。"
BulkItemIds = Annotated[list[Annotated[int, Field(ge=1, le=MAX_ITEM_ID)]], Form(alias="item_ids")]
"""批量表单里勾选的事务 id；非数字、0、超出 id 范围的直接 422。条数上限在路由里判断，超出时回到列表页给出提示。"""
SnoozeUntil = Annotated[str, Form(max_length=MAX_SNOOZE_UNTIL_LENGTH)]
UtcOffset = Annotated[int | None, Form(ge=MIN_UTC_OFFSET_MINUTES, le=MAX_UTC_OFFSET_MINUTES)]
"""浏览器所在时区的偏移（分钟），由 ``js/snooze.js`` 附上；没有时延后时间按服务端时区解释。"""


@dataclass(frozen=True, slots=True)
class BulkPageState:
    """列表页上批量处理部件要用的数据（模板变量 ``bulk``）。"""

    select: SelectMode
    """地址里的勾选模式；没有或不合法时为 ``NONE``。"""
    selected_ids: frozenset[int]
    """服务端按勾选模式预先勾上的本页事务。"""
    summary: BulkBatchSummary | None
    """刚完成（或刚撤销）的那次批量操作；地址里没有批次 id、或批次已清理时为 None。"""
    notice: BulkNotice | None

    @property
    def form_id(self) -> str:
        """批量表单的 id，行内复选框按它挂上去。"""
        return BULK_FORM_ID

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


def _parse_enum[E: StrEnum](raw: str | None, enum: type[E]) -> E | None:
    """宽松解析地址里的枚举参数：没有、超长或不在白名单里都按没有处理。"""
    if raw is None or len(raw) > MAX_SELECT_PARAM_LENGTH or raw not in enum:
        return None
    return enum(raw)


def _parse_page(raw: str | None) -> int | None:
    page = _parse_item_id(raw)
    return page if page is not None and page <= MAX_PAGE_NUMBER else None


def _is_preselected(view: ItemView, mode: SelectMode) -> bool:
    """按勾选模式，这一行是否预先勾上。「已确认」包括已过期但人工确认过相关的。"""
    match mode:
        case SelectMode.ALL | SelectMode.MATCHING:
            return True
        case SelectMode.PENDING:
            return view.item.status == ItemStatus.PENDING
        case SelectMode.CONFIRMED:
            return view.item.status == ItemStatus.CONFIRMED or view.is_confirmed_expired
        case SelectMode.READ:
            return not view.is_unread
        case SelectMode.UNREAD:
            return view.is_unread
        case SelectMode.STARRED:
            return view.item.is_starred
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
    return BulkPageState(mode, selected, summary, notice)


def _bulk_carry(request: Request) -> dict[str, object]:
    """页码越界重定向时要带上的批量提示参数（重新校验后的值），免得刚操作完的提示被重定向吞掉。"""
    params = request.query_params
    return {
        BULK_BATCH_PARAM: _parse_item_id(params.get(BULK_BATCH_PARAM)),
        BULK_NOTICE_PARAM: _parse_enum(params.get(BULK_NOTICE_PARAM), BulkNotice),
    }


async def _open_selected(
    request: Request, user: CurrentUser, listing: ListPage, selected_id: int, qq: QqSelection
) -> tuple[ListPage, ItemDetail | None, bool]:
    """右侧分屏打开地址里点名的那条：未读的标为已读，再载入详情。

    Returns:
        (标记之后的列表, 详情, 是否刚标为已读)。点名的不在这一页、或刚被删掉时没有详情，列表照常显示。
    """
    if listing.find(selected_id) is None:
        return listing, None, False
    is_newly_read = await get_item_state(request).mark_opened(user.id, selected_id)
    if is_newly_read:
        listing = listing.with_read(selected_id)
    try:
        detail = await get_context(request).dashboard.item_detail(user.id, selected_id, qq.filter)
    except ItemNotFoundError:
        # 列表载入之后这条事务被删掉了
        return listing, None, is_newly_read
    return listing, detail, is_newly_read


async def _render_list(
    request: Request,
    user: CurrentUser,
    listing: ListPage,
    selected: str | None,
    qq: QqSelection,
    extra: dict[str, Any] | None = None,
    *,
    snapshot: BoardSnapshot | None = None,
) -> HTMLResponse:
    """渲染列表页。

    Args:
        selected: 地址里的 ``item`` 原值；只有阅读窗格开在右侧时才打开它，不分屏时不显示详情，也就不算读过。
        qq: 本次请求选了哪些 QQ；传入的快照必须按同样的条件载入。
        snapshot: 本次请求已载入的快照，导航计数直接取它的，省掉计数查询。
    """
    ui = await get_context(request).user_settings.get_ui_preferences(user.id)
    selected_id = _parse_item_id(selected)
    detail = None
    if ui.reading_pane == ReadingPane.RIGHT and selected_id is not None:
        listing, detail, is_newly_read = await _open_selected(request, user, listing, selected_id, qq)
        if is_newly_read:
            # 快照里的未读数是标记之前数的，让 render_page 重新数
            snapshot = None
    values: dict[str, Any] = {
        "listing": listing,
        "scope": listing.scope,
        "nav": SCOPE_NAV[listing.scope],
        "bulk": await _bulk_state(request, user, listing),
        "detail": detail,
    }
    values.update(extra or {})
    return await render_page(request, LIST_TEMPLATE, values, ui=ui, snapshot=snapshot)


async def _render_paged(
    request: Request,
    user: CurrentUser,
    scope: ListScope,
    query: ItemQuery,
    qq: QqSelection,
    selected: str | None,
    *,
    params: dict[str, object] | None = None,
    extra: dict[str, Any] | None = None,
) -> HTMLResponse | RedirectResponse:
    """分页的列表页；页码超过总页数时重定向到最后一页。

    Args:
        params: 重定向时要保留的筛选参数（已校验）；每页条数、QQ 与批量提示总是保留。
        extra: 这一页另外的模板变量。
    """
    listing = await get_context(request).dashboard.paged(user.id, scope, query)
    kept = {**(params or {}), "page_size": query.page_size, **qq.query(), **_bulk_carry(request)}
    redirect_response = _last_page_redirect(LIST_PATHS[scope], listing, kept)
    if redirect_response is not None:
        return redirect_response
    return await _render_list(request, user, listing, selected, qq, extra)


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


async def _load_agenda(
    request: Request,
    user: CurrentUser,
    scope: ListScope,
    qq: QqSelection,
    urgency: Urgency | None = None,
    sort: InboxSortField = InboxSortField.URGENCY,
) -> tuple[ListPage, BoardSnapshot]:
    """日程类列表页的数据。只载入这一页要的状态（和所选紧急度），截断与总数都按它自己的口径。"""
    dashboard = get_context(request).dashboard
    snapshot = await dashboard.snapshot(
        user.id, statuses=agenda_statuses(scope), urgency=urgency, qq=qq.filter, is_hiding_snoozed=True
    )
    return dashboard.agenda(snapshot, scope, urgency, sort), snapshot


@router.get("/today", response_class=HTMLResponse)
async def today_page(
    request: Request, user: CurrentUserDep, qq: QqSelectionDep, selected: SelectedItem = None
) -> HTMLResponse:
    """今天：全部活跃事务（不含延后中的），按 延后到点 / 已逾期 / 今天 / 明天 / 本周 / 之后 / 无日期 分组。"""
    listing, snapshot = await _load_agenda(request, user, ListScope.TODAY, qq)
    return await _render_list(request, user, listing, selected, qq, snapshot=snapshot)


@router.get("/inbox", response_class=HTMLResponse)
async def inbox_page(
    request: Request,
    user: CurrentUserDep,
    qq: QqSelectionDep,
    urgency: Annotated[Urgency | None, Query()] = None,
    sort: Annotated[InboxSortField, Query()] = InboxSortField.URGENCY,
    selected: SelectedItem = None,
) -> HTMLResponse:
    """收件箱：待确认的事务（不含延后中的），默认按时间分组；可按紧急度筛选，可改按截止时间或创建时间平铺排序。"""
    listing, snapshot = await _load_agenda(request, user, ListScope.INBOX, qq, urgency, sort)
    extra = {"urgency": urgency, "urgencies": list(Urgency), "inbox_sort": sort, "inbox_sorts": list(InboxSortField)}
    return await _render_list(request, user, listing, selected, qq, extra, snapshot=snapshot)


@router.get("/starred", response_class=HTMLResponse, response_model=None)
async def starred_page(
    request: Request,
    user: CurrentUserDep,
    qq: QqSelectionDep,
    page: PageNumber = 1,
    page_size: PageSize = DEFAULT_PAGE_SIZE,
    selected: SelectedItem = None,
) -> HTMLResponse | RedirectResponse:
    """已加星标：不论状态，新建的在前，分页。"""
    query = ItemQuery((), ItemSortField.CREATED, page, page_size, qq.filter)
    return await _render_paged(request, user, ListScope.STARRED, query, qq, selected)


@router.get("/snoozed", response_class=HTMLResponse, response_model=None)
async def snoozed_page(
    request: Request,
    user: CurrentUserDep,
    qq: QqSelectionDep,
    page: PageNumber = 1,
    page_size: PageSize = DEFAULT_PAGE_SIZE,
    selected: SelectedItem = None,
) -> HTMLResponse | RedirectResponse:
    """已延后：还没到点的，先到点的在前，分页。"""
    query = ItemQuery((), ItemSortField.CREATED, page, page_size, qq.filter)
    return await _render_paged(request, user, ListScope.SNOOZED, query, qq, selected)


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
) -> HTMLResponse | RedirectResponse:
    """全部事务：按状态筛选、白名单字段排序、分页。页码超过总页数时重定向到最后一页。"""
    query = ItemQuery((status,) if status is not None else (), sort, page, page_size, qq.filter)
    extra = {"status": status, "sort": sort, "statuses": list(ItemStatus), "sorts": list(ItemSortField)}
    params: dict[str, object] = {"status": status, "sort": sort}
    return await _render_paged(request, user, ListScope.ITEMS, query, qq, selected, params=params, extra=extra)


@router.get("/archive", response_class=HTMLResponse, response_model=None)
async def archive_page(
    request: Request,
    user: CurrentUserDep,
    qq: QqSelectionDep,
    page: PageNumber = 1,
    page_size: PageSize = DEFAULT_PAGE_SIZE,
    selected: SelectedItem = None,
) -> HTMLResponse | RedirectResponse:
    """已归档：已忽略与已过期的事务，分页。页码超过总页数时重定向到最后一页。"""
    query = ItemQuery((), ItemSortField.CREATED, page, page_size, qq.filter)
    return await _render_paged(request, user, ListScope.ARCHIVE, query, qq, selected)


@router.get("/search", response_class=HTMLResponse)
async def search_page(
    request: Request,
    user: CurrentUserDep,
    qq: QqSelectionDep,
    keyword: Annotated[str, Query(alias="q", max_length=MAX_SEARCH_LENGTH, pattern=NUL_FREE_PATTERN)] = "",
    page: PageNumber = 1,
    page_size: PageSize = DEFAULT_PAGE_SIZE,
) -> HTMLResponse:
    """按标题或摘要搜索当前用户的事务。"""
    listing = await get_context(request).dashboard.search(user.id, keyword, page, page_size, qq.filter)
    return await render_page(request, "search.html", {"listing": listing, "keyword": keyword.strip()})


def _origin_filters(request: Request, origin: ReturnTo | None) -> dict[str, str]:
    """详情页地址里带着的来源列表筛选条件：只取该列表白名单里的，逐个宽松校验，不合法的丢掉。"""
    if origin is None:
        return {}
    params = request.query_params
    sort_fields = RETURN_SORT_FIELDS.get(origin)
    parsed: dict[str, object | None] = {
        "status": _parse_enum(params.get("status"), ItemStatus),
        "sort": _parse_enum(params.get("sort"), sort_fields) if sort_fields is not None else None,
        "urgency": _parse_enum(params.get("urgency"), Urgency),
        "q": params.get("q", "").replace(NUL, "").strip()[:MAX_SEARCH_LENGTH],
        PAGE_PARAM: _parse_page(params.get(PAGE_PARAM)),
    }
    return {key: str(parsed[key]) for key in RETURN_QUERY_KEYS.get(origin, ()) if parsed[key]}


async def _neighbor_ids(
    request: Request, user: CurrentUser, origin: ReturnTo | None, filters: dict[str, str], item_id: int, qq: QqSelection
) -> tuple[Neighbors | None, BoardSnapshot | None]:
    """来源列表（同样的筛选与排序）里的上一条与下一条。

    Returns:
        (相邻两条, 为此载入的快照)。没有来源、来源是日历或这条已不在列表里时，相邻两条为 None；
        只有日程类列表页会载入快照，导航计数可以直接取它的。
    """
    dashboard = get_context(request).dashboard
    if origin == ReturnTo.SEARCH:
        return await dashboard.search_neighbors(user.id, filters.get("q", ""), item_id, qq.filter), None
    scope = _parse_enum(origin, ListScope)
    if scope is None:
        return None, None
    if scope in AGENDA_SCOPES:
        urgency = _parse_enum(filters.get("urgency"), Urgency)
        sort = _parse_enum(filters.get("sort"), InboxSortField) or InboxSortField.URGENCY
        listing, snapshot = await _load_agenda(request, user, scope, qq, urgency, sort)
        return listing.neighbor_ids(item_id), snapshot
    status = _parse_enum(filters.get("status"), ItemStatus)
    sort_field = _parse_enum(filters.get("sort"), ItemSortField) or ItemSortField.CREATED
    query = ItemQuery((status,) if status is not None else (), sort_field, 1, DEFAULT_PAGE_SIZE, qq.filter)
    return await dashboard.neighbors(user.id, scope, query, item_id), None


async def _remembered_neighbor_ids(request: Request, user: CurrentUser) -> Neighbors:
    """地址里记着的上一条与下一条（提交前那一刻的）；写法不对、不存在或不是该用户的都是 None。"""
    params = request.query_params
    previous_id, next_id = (_parse_item_id(params.get(key)) for key in (DETAIL_PREVIOUS_PARAM, DETAIL_NEXT_PARAM))
    wanted = [item_id for item_id in (previous_id, next_id) if item_id is not None]
    if not wanted:
        return None, None
    owned = await get_context(request).dashboard.owned_item_ids(user.id, wanted)
    return previous_id if previous_id in owned else None, next_id if next_id in owned else None


@router.get("/items/{item_id}", response_class=HTMLResponse)
async def item_detail(
    request: Request, user: CurrentUserDep, qq: QqSelectionDep, item_id: ItemId, origin: DetailOrigin = None
) -> HTMLResponse:
    """事务详情：字段、来源消息溯源、反馈表单、推送记录、ICS 同步情况。打开即标为已读。

    ``from`` 标明从哪个列表点进来（``ReturnTo`` 的值），返回链接回到那里；缺省或不合法时回首页。地址里还可带着
    那个列表的筛选参数（``RETURN_QUERY_KEYS`` 里的那几个），返回链接与上一条 / 下一条都按它们算；
    不合法的丢掉，表单带回去的也是校验过的值。
    在这里确认、忽略或延后之后，这条事务可能已不在来源列表里，上一条 / 下一条改用提交前记下的（``prev`` ``next``）。
    别人的事务与不存在的事务一样返回 404。``qq`` 只记住从哪个视图来的，不限制能看哪条；
    在这里切换 QQ 会回到来源列表：换了 QQ 之后这条事务未必还在那个视图里。
    """
    context = get_context(request)
    await get_item_state(request).mark_opened(user.id, item_id)
    try:
        detail = await context.dashboard.item_detail(user.id, item_id, qq.filter)
    except ItemNotFoundError:
        return await _item_not_found(request)
    back_to = parse_origin(origin)
    filters = _origin_filters(request, back_to)
    origin_query = {DETAIL_ORIGIN_PARAM: back_to.value, **filters} if back_to else {}
    neighbor_ids, snapshot = await _neighbor_ids(request, user, back_to, filters, item_id, qq)
    if neighbor_ids is None:
        neighbor_ids = await _remembered_neighbor_ids(request, user) if back_to else (None, None)
    previous_id, next_id = neighbor_ids
    remembered = {DETAIL_PREVIOUS_PARAM: previous_id, DETAIL_NEXT_PARAM: next_id}
    detail_query = {**origin_query, **{key: str(value) for key, value in remembered.items() if value is not None}}

    def detail_return_query(return_to: str) -> dict[str, str]:
        return detail_query if return_to == ReturnTo.DETAIL else return_query(request, return_to)

    def neighbor_href(neighbor_id: int | None) -> str | None:
        if neighbor_id is None:
            return None
        return f"/items/{neighbor_id}?{urlencode({**origin_query, **qq.query()}, doseq=True)}"

    back_path = RETURN_PATHS[back_to] if back_to else DEFAULT_BACK_PATH
    values = {
        "detail": detail,
        "nav": ORIGIN_NAV.get(back_to, NavKey.ITEMS),
        "calendar_sync": await context.calendar.sync_state(user.id, detail.item),
        "back_href": f"{back_path}?{urlencode(filters)}" if filters else back_path,
        "back_label": ORIGIN_LABELS[back_to] if back_to else DEFAULT_BACK_LABEL,
        "previous_href": neighbor_href(previous_id),
        "next_href": neighbor_href(next_id),
        "return_query": detail_return_query,
    }
    switch_path = RETURN_PATHS[back_to] if back_to else DEFAULT_SWITCH_PATH
    return await render_page(request, "item_detail.html", values, snapshot=snapshot, qq_switch_path=switch_path)


async def _item_not_found(request: Request) -> HTMLResponse:
    return await render_page(request, "error.html", {"message": ITEM_NOT_FOUND_MESSAGE}, HTTP_NOT_FOUND)


def _correction_error(error: ValidationError) -> str:
    """把纠正表单的校验失败说成人话：指出是哪一栏。"""
    fields = [str(detail["loc"][0]) for detail in error.errors()]
    return next((CORRECTION_ERRORS[field] for field in fields if field in CORRECTION_ERRORS), CORRECTION_ERROR_DEFAULT)


@router.post("/items/{item_id}/feedback")
async def submit_feedback(
    request: Request,
    user: CurrentUserDep,
    item_id: ItemId,
    csrf: CsrfField,
    verdict: Annotated[FeedbackVerdict, Form()],
    fields: ReturnFieldsDep,
    title: FeedbackText = "",
    start_time: FeedbackText = "",
    deadline: FeedbackText = "",
    location: FeedbackText = "",
    action_required: FeedbackText = "",
) -> Response:
    """提交反馈：相关 / 无关 / 纠正字段。完成后回到去向字段指定的页面（见 ``return_target``）。"""
    verify_csrf(request, csrf)
    target = await resolve_return(request, user, fields)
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
        return await _item_not_found(request)
    return target.redirect_with_notice(item_id, VERDICT_NOTICES[verdict])


@router.post("/items/{item_id}/star")
async def submit_star(
    request: Request,
    user: CurrentUserDep,
    item_id: ItemId,
    csrf: CsrfField,
    is_starred: Annotated[bool, Form()],
    fields: ReturnFieldsDep,
) -> Response:
    """加上或去掉星标，完成后回到去向字段指定的页面。"""
    verify_csrf(request, csrf)
    target = await resolve_return(request, user, fields)
    try:
        await get_item_state(request).set_starred(user.id, item_id, is_starred=is_starred)
    except ItemNotFoundError:
        return await _item_not_found(request)
    return target.redirect_with_notice(item_id, BulkNotice.STARRED if is_starred else BulkNotice.UNSTARRED)


@router.post("/items/{item_id}/read")
async def submit_read(
    request: Request,
    user: CurrentUserDep,
    item_id: ItemId,
    csrf: CsrfField,
    is_read: Annotated[bool, Form()],
    fields: ReturnFieldsDep,
) -> Response:
    """标为已读或未读，完成后回到去向字段指定的页面。

    标为未读后不能再打开这条，否则马上又被自动标为已读：去列表页时不带 ``item``；去向是详情页时改回它的来源列表，
    没有来源则去收件箱。
    """
    verify_csrf(request, csrf)
    if not is_read:
        fields = fields.without_item()
        if fields.return_to == ReturnTo.DETAIL:
            fields = replace(fields, return_to=_list_origin(fields.origin))
    target = await resolve_return(request, user, fields)
    try:
        await get_item_state(request).set_read(user.id, item_id, is_read=is_read)
    except ItemNotFoundError:
        return await _item_not_found(request)
    return target.redirect_with_notice(item_id, BulkNotice.MARKED_READ if is_read else BulkNotice.MARKED_UNREAD)


def _list_origin(origin: ReturnTo | None) -> ReturnTo:
    return origin if origin is not None and origin in RETURN_PATHS else ReturnTo.INBOX


def _snooze_at(request: Request, preset: SnoozePreset, until: str, utc_offset: int | None) -> int | None:
    """表单里选的延后时间；取消延后时为 None。

    Raises:
        InvalidInputError: 时间不合法，或预设现在不适用；路由用 ``_snooze_time_error`` 说明。
    """
    return resolve_snooze_time(preset, until, now_millis(), get_context(request).settings.tz, utc_offset)


async def _snooze_time_error(request: Request) -> HTMLResponse:
    return await render_page(request, "error.html", {"message": SNOOZE_TIME_MESSAGE}, HTTP_UNPROCESSABLE_ENTITY)


@router.post("/items/{item_id}/snooze")
async def submit_snooze(
    request: Request,
    user: CurrentUserDep,
    item_id: ItemId,
    csrf: CsrfField,
    preset: Annotated[SnoozePreset, Form()],
    fields: ReturnFieldsDep,
    until: SnoozeUntil = "",
    utc_offset: UtcOffset = None,
) -> Response:
    """延后一条事务，或取消延后（``preset=none``），完成后回到去向字段指定的页面。

    时间不合法、预设现在不适用、事务已忽略或已过期时返回 422，什么都不改。
    """
    verify_csrf(request, csrf)
    target = await resolve_return(request, user, fields)
    try:
        at = _snooze_at(request, preset, until, utc_offset)
        await get_item_state(request).snooze(user.id, item_id, at)
    except ItemNotFoundError:
        return await _item_not_found(request)
    except ItemNotSnoozableError:
        return await render_page(request, "error.html", {"message": NOT_SNOOZABLE_MESSAGE}, HTTP_UNPROCESSABLE_ENTITY)
    except InvalidInputError:
        return await _snooze_time_error(request)
    notice = BulkNotice.SNOOZED if at is not None else BulkNotice.UNSNOOZED
    if preset == SnoozePreset.DISMISS:
        notice = BulkNotice.DISMISSED
    return target.redirect_with_notice(item_id, notice)


def _bulk_criteria(scope: ListScope, fields: ReturnFields, qq: QqSelection) -> BulkCriteria:
    """「选择全部符合条件的」的筛选条件，与列表页的查询参数同口径；对该列表无效的条件不取。"""
    is_items = scope == ListScope.ITEMS
    return BulkCriteria(
        scope=scope,
        status=fields.status if is_items else None,
        urgency=fields.urgency if scope == ListScope.INBOX else None,
        sort=ItemSortField(fields.sort) if is_items and fields.sort else ItemSortField.CREATED,
        qq=qq.filter,
    )


async def _apply_bulk(
    request: Request, user: CurrentUser, action: BulkAction, criteria: BulkCriteria | None, item_ids: list[int]
) -> dict[str, str]:
    """确认 / 忽略：建批次，返回带批次 id 的提示参数。"""
    bulk, verdict = get_context(request).bulk, BULK_VERDICTS[action]
    if criteria is not None:
        summary = await bulk.apply_to_matching(user.id, verdict, criteria)
    else:
        summary = await bulk.apply_to_ids(user.id, verdict, item_ids)
    return {BULK_BATCH_PARAM: str(summary.batch_id)}


async def _change_bulk_state(
    request: Request, user: CurrentUser, change: BulkStateChange, criteria: BulkCriteria | None, item_ids: list[int]
) -> dict[str, str]:
    """已读 / 星标 / 延后：不建批次，返回说明结果的提示参数。"""
    bulk = get_context(request).bulk
    if criteria is not None:
        changed = await bulk.change_state_of_matching(user.id, change, criteria)
    else:
        changed = await bulk.change_state_of_ids(user.id, change, item_ids)
    notice = BULK_STATE_NOTICES[change.action]
    if change.action == BulkAction.SNOOZE:
        if not changed:
            notice = BulkNotice.NOT_SNOOZABLE
        elif change.snooze_until is None:
            notice = BulkNotice.UNSNOOZED
    return {BULK_NOTICE_PARAM: notice}


async def _bulk_rate_limited(request: Request) -> HTMLResponse:
    return await render_page(request, "error.html", {"message": BULK_RATE_LIMITED_MESSAGE}, HTTP_TOO_MANY_REQUESTS)


@router.post("/items/bulk")
async def submit_bulk(
    request: Request,
    user: CurrentUserDep,
    csrf: CsrfField,
    action: Annotated[BulkAction, Form()],
    scope: Annotated[ListScope, Form()],
    fields: ReturnFieldsDep,
    item_ids: BulkItemIds = [],  # noqa: B006 - FastAPI 每次请求都会复制默认值，不会被共享改写
    select_all: Annotated[bool, Form()] = False,
    preset: Annotated[SnoozePreset, Form()] = SnoozePreset.CUSTOM,
    until: SnoozeUntil = "",
    utc_offset: UtcOffset = None,
) -> Response:
    """批量处理当前用户的事务：勾选的（``item_ids``），或全部符合当前筛选的（``select_all``）。

    ``select_all`` 时不看 ``item_ids``，由服务端按 ``scope`` 与去向字段里的状态 / 紧急度 / 排序 / QQ
    （与列表页同口径）重新计算集合，页面过期也不会改到别的事务。
    完成后回到 ``scope`` 对应的列表页，带上原来的筛选 / 排序 / 页码。确认与忽略另带批次 id（显示
    「已忽略 N 条 · 撤销」），其余操作带 ``bulk_notice`` 说明结果；没勾选或逐条勾选超过
    ``MAX_BULK_ITEMS`` 时不执行，也这样提示。
    勾选里含别人的或不存在的事务时整批不执行，返回 404。操作种类、排序或延后时间不合法返回 422；
    超过频控（``BULK_MAX_PER_HOUR``）时不执行，返回 429。
    """
    verify_csrf(request, csrf)
    if action == BulkAction.UNREAD:
        fields = fields.without_item()
    target = await resolve_return(request, user, replace(fields, return_to=ReturnTo(scope.value)))
    snooze_until = None
    if action == BulkAction.SNOOZE:
        try:
            snooze_until = _snooze_at(request, preset, until, utc_offset)
        except InvalidInputError:
            return await _snooze_time_error(request)
    if not bulk_limiter.try_acquire(str(user.id)):
        return await _bulk_rate_limited(request)
    criteria = _bulk_criteria(scope, fields, target.qq) if select_all else None
    try:
        if action in BULK_VERDICTS:
            result = await _apply_bulk(request, user, action, criteria, item_ids)
        else:
            change = BulkStateChange(action, snooze_until)
            result = await _change_bulk_state(request, user, change, criteria, item_ids)
    except BulkLimitError:
        result = {BULK_NOTICE_PARAM: BulkNotice.TOO_MANY}
    except InvalidInputError:
        result = {BULK_NOTICE_PARAM: BulkNotice.EMPTY}
    except ItemNotFoundError:
        return await _item_not_found(request)
    return target.redirect(extra=result)


@router.post("/items/bulk/undo")
async def undo_bulk(
    request: Request,
    user: CurrentUserDep,
    csrf: CsrfField,
    batch_id: Annotated[int, Form(ge=1, le=MAX_ITEM_ID)],
    scope: Annotated[ListScope, Form()],
    fields: ReturnFieldsDep,
) -> Response:
    """撤销一次批量操作：只恢复之后没再被改过的事务。

    过了 ``BULK_UNDO_WINDOW_SECONDS`` 或已撤销过时不执行，带 ``bulk_notice`` 回到列表页提示；批次不存在（含已清理）
    或是别人的返回 404。回去的地址规则与频控同 ``submit_bulk``。
    """
    verify_csrf(request, csrf)
    target = await resolve_return(request, user, replace(fields, return_to=ReturnTo(scope.value)))
    if not bulk_limiter.try_acquire(str(user.id)):
        return await _bulk_rate_limited(request)
    try:
        summary = await get_context(request).bulk.undo(user.id, batch_id)
    except BulkBatchNotFoundError:
        values = {"message": "批量操作不存在或已清理"}
        return await render_page(request, "error.html", values, HTTP_NOT_FOUND)
    except BulkUndoUnavailableError:
        return target.redirect(extra={BULK_NOTICE_PARAM: BulkNotice.UNDO_EXPIRED})
    return target.redirect(extra={BULK_BATCH_PARAM: str(summary.batch_id)})
