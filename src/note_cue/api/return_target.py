"""表单提交后回到哪里（去向字段）：反馈、已读、星标、延后、批量、阅读窗格共用。

字段名与 ``_macros.html`` 的 ``return_fields`` 对应：``return_to`` 是白名单里的页面，其余 ``return_*`` 是那个页面的
查询参数。跳转地址只由校验后的值重新拼出，不会出现站外地址。
"""

from collections.abc import Awaitable, Callable, Coroutine, Mapping
from dataclasses import dataclass, replace
from datetime import date
from typing import Annotated, Any
from urllib.parse import urlencode

from fastapi import Depends, Form, Request, Response

from note_cue.api.qq_board import QqBoardRoute, QqSelection, ReturnQq, resolve_selection
from note_cue.api.render import HTTP_UNPROCESSABLE_ENTITY, MAX_ITEM_ID, redirect, render_page
from note_cue.api.security import CurrentUser
from note_cue.consts.bulk_consts import BULK_NOTICE_PARAM, BulkNotice
from note_cue.consts.item_consts import ItemStatus, Urgency
from note_cue.consts.web_consts import (
    DETAIL_NEXT_PARAM,
    DETAIL_ORIGIN_PARAM,
    DETAIL_PREVIOUS_PARAM,
    ISO_DATE_LENGTH,
    MAX_PAGE_NUMBER,
    MAX_SEARCH_LENGTH,
    MAX_SORT_FIELD_LENGTH,
    RETURN_ITEM_KEY,
    RETURN_ITEM_TARGETS,
    RETURN_PATHS,
    RETURN_QUERY_KEYS,
    RETURN_SORT_FIELDS,
    CalendarView,
    ReturnTo,
)
from note_cue.service.errors import InvalidInputError

INVALID_SORT_MESSAGE = "排序方式不正确"
INVALID_DATE_MESSAGE = "日期格式不正确"
ITEM_DETAIL_PATH = "/items/{item_id}"
Query = Mapping[str, str | list[str]]


class InvalidReturnError(InvalidInputError):
    """去向字段不合法；消息可直接给用户看。"""


@dataclass(frozen=True, slots=True)
class ReturnFields:
    """表单里的去向字段，类型与范围已校验，取值之间是否相符由 ``resolve_return`` 检查。"""

    return_to: ReturnTo
    status: ItemStatus | None
    sort: str | None
    page: int | None
    urgency: Urgency | None
    keyword: str
    item: int | None
    """右侧分屏里打开的事务。"""
    origin: ReturnTo | None
    """回到详情页时，详情页自己是从哪个列表来的。"""
    view: CalendarView | None
    day: str
    qq_seqs: tuple[int, ...]
    previous_id: int | None = None
    """回到详情页时，提交前显示的上一条；它是不是该用户的由详情页显示时核对。"""
    next_id: int | None = None
    has_notice: bool = False
    """回去的页面要不要写上这次操作的结果；有脚本时由脚本提示，不带这个字段。"""

    def without_item(self) -> "ReturnFields":
        """回去时不再打开任何一条：标为未读后如果仍打开它，又会被自动标为已读。"""
        return replace(self, item=None)


def _return_fields(
    return_to: Annotated[ReturnTo, Form()] = ReturnTo.DETAIL,
    return_status: Annotated[ItemStatus | None, Form()] = None,
    return_sort: Annotated[str | None, Form(max_length=MAX_SORT_FIELD_LENGTH)] = None,
    return_page: Annotated[int | None, Form(ge=1, le=MAX_PAGE_NUMBER)] = None,
    return_urgency: Annotated[Urgency | None, Form()] = None,
    return_q: Annotated[str, Form(max_length=MAX_SEARCH_LENGTH)] = "",
    return_item: Annotated[int | None, Form(ge=1, le=MAX_ITEM_ID)] = None,
    return_from: Annotated[ReturnTo | None, Form()] = None,
    return_view: Annotated[CalendarView | None, Form()] = None,
    return_date: Annotated[str, Form(max_length=ISO_DATE_LENGTH)] = "",
    return_qq: ReturnQq = [],  # noqa: B006 - FastAPI 每次请求都会复制默认值
    return_prev: Annotated[int | None, Form(ge=1, le=MAX_ITEM_ID)] = None,
    return_next: Annotated[int | None, Form(ge=1, le=MAX_ITEM_ID)] = None,
    return_notice: Annotated[bool, Form()] = False,
) -> ReturnFields:
    """从表单收集去向字段；类型、范围、长度不对的由 FastAPI 返回 422。"""
    return ReturnFields(
        return_to=return_to,
        status=return_status,
        sort=return_sort,
        page=return_page,
        urgency=return_urgency,
        keyword=return_q,
        item=return_item,
        origin=return_from,
        view=return_view,
        day=return_date,
        qq_seqs=tuple(return_qq),
        previous_id=return_prev,
        next_id=return_next,
        has_notice=return_notice,
    )


ReturnFieldsDep = Annotated[ReturnFields, Depends(_return_fields)]


def parse_origin(raw: str | None) -> ReturnTo | None:
    """宽松解析地址里的 ``from``：只认有页面地址的取值，其余（没有、``detail``、不认识的）按没有来源处理。"""
    return ReturnTo(raw) if raw in RETURN_PATHS else None


@dataclass(frozen=True, slots=True)
class ReturnTarget:
    """校验过的去向。"""

    return_to: ReturnTo
    query: Query
    qq: QqSelection
    has_notice: bool = False

    def redirect_with_notice(self, item_id: int, notice: BulkNotice) -> Response:
        """单条操作完成后跳转过去；表单要求写出结果时带上 ``notice``。"""
        return self.redirect(item_id, {BULK_NOTICE_PARAM: notice} if self.has_notice else None)

    def redirect(self, item_id: int | None = None, extra: Query | None = None) -> Response:
        """跳转过去。

        Args:
            item_id: 刚处理的事务；``return_to`` 是详情页时回到它的详情页，没有给则回首页。
            extra: 另外带上的参数（批次 id、提示等），由调用方保证来自代码而不是用户输入。
        """
        fallback = ITEM_DETAIL_PATH.format(item_id=item_id) if item_id is not None else "/"
        path = RETURN_PATHS.get(self.return_to, fallback)
        merged = {**self.query, **(extra or {})}
        return redirect(f"{path}?{urlencode(merged, doseq=True)}" if merged else path)


def _is_valid_sort(return_to: ReturnTo, value: str) -> bool:
    """``return_sort`` 是否在去向的排序白名单里；去向不带排序时，只要是任一列表页的合法排序即可（随后被丢弃）。"""
    allowed = RETURN_SORT_FIELDS.get(return_to)
    if allowed is not None:
        return value in allowed
    return any(value in fields for fields in RETURN_SORT_FIELDS.values())


def _calendar_query(fields: ReturnFields) -> dict[str, str]:
    query: dict[str, str] = {}
    if fields.view is not None:
        query["view"] = fields.view.value
    if fields.day:
        try:
            # 用解析后的日期重新格式化，跳转地址里不出现用户原样输入的字符串
            query["date"] = date.fromisoformat(fields.day).isoformat()
        except ValueError as exc:
            raise InvalidReturnError(INVALID_DATE_MESSAGE) from exc
    return query


def _query_keys(fields: ReturnFields) -> tuple[str, ...]:
    """去向可以带的筛选参数。详情页带的是来源列表的那几个和上一条 / 下一条；没有来源时它们没有意义，都不带。"""
    if fields.return_to != ReturnTo.DETAIL:
        return RETURN_QUERY_KEYS.get(fields.return_to, ())
    if fields.origin is None or fields.origin not in RETURN_PATHS:
        return ()
    filters = RETURN_QUERY_KEYS.get(fields.origin, ())
    return (DETAIL_ORIGIN_PARAM, *filters, DETAIL_PREVIOUS_PARAM, DETAIL_NEXT_PARAM)


async def resolve_return(request: Request, user: CurrentUser, fields: ReturnFields) -> ReturnTarget:
    """校验去向并算出要带回去的查询参数：QQ 筛选总是带上，其余只取该去向白名单（``RETURN_QUERY_KEYS``）里的。

    在改数据之前调用：去向不合法时什么都不改。``ReturnRoute`` 把下面两种异常变成错误页。

    Raises:
        InvalidReturnError: 排序不在去向的白名单里，或日历的日期格式不对。
        QqNotFoundError: ``return_qq`` 有编号不属于当前用户。
        DAOError: 读库失败。
    """
    if fields.sort and not _is_valid_sort(fields.return_to, fields.sort):
        raise InvalidReturnError(INVALID_SORT_MESSAGE)
    calendar_query = _calendar_query(fields) if fields.return_to == ReturnTo.CALENDAR else {}
    qq = await resolve_selection(request, user, fields.qq_seqs)
    values: dict[str, object | None] = {
        "status": fields.status,
        "sort": fields.sort,
        "page": fields.page,
        "urgency": fields.urgency,
        "q": fields.keyword,
        DETAIL_ORIGIN_PARAM: fields.origin,
        DETAIL_PREVIOUS_PARAM: fields.previous_id,
        DETAIL_NEXT_PARAM: fields.next_id,
    }
    query: dict[str, str | list[str]] = {key: str(values[key]) for key in _query_keys(fields) if values[key]}
    query.update(calendar_query)
    query.update(qq.query())
    if fields.item is not None and fields.return_to in RETURN_ITEM_TARGETS:
        query[RETURN_ITEM_KEY] = str(fields.item)
    return ReturnTarget(fields.return_to, query, qq, fields.has_notice)


class ReturnRoute(QqBoardRoute):
    """带去向字段的路由：去向不合法时返回 422 页面，QQ 编号不属于当前用户时返回 404。"""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        """在 ``QqBoardRoute`` 的处理函数外面接住 ``InvalidReturnError``。"""
        handler: Callable[[Request], Awaitable[Response]] = super().get_route_handler()

        async def handle(request: Request) -> Response:
            try:
                return await handler(request)
            except InvalidReturnError as exc:
                return await render_page(request, "error.html", {"message": str(exc)}, HTTP_UNPROCESSABLE_ENTITY)

        return handle
