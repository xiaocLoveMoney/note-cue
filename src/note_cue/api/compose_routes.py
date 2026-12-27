"""手动新建事务的页面与提交。

地址 ``/items/new`` 与 ``item_routes`` 的 ``/items/{item_id}`` 同形，``app.create_app`` 里必须先登记这里的路由。
"""

from collections.abc import Mapping
from typing import Annotated, Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import HTMLResponse, Response
from pydantic import ValidationError

from note_cue.api.deps import get_context
from note_cue.api.forms import MANUAL_ITEM_FIELD_MESSAGES, ManualItemForm, invalid_fields
from note_cue.api.qq_board import QqBoardRoute, QqSelectionDep, ReturnQq, resolve_selection
from note_cue.api.render import (
    HTTP_NO_CONTENT,
    HTTP_TOO_MANY_REQUESTS,
    HTTP_UNPROCESSABLE_ENTITY,
    CsrfField,
    redirect,
    render_page,
)
from note_cue.api.return_target import parse_origin
from note_cue.api.security import CurrentUserDep, WindowRateLimiter, require_login, verify_csrf
from note_cue.consts.compose_consts import (
    COMPOSE_MAX_PER_HOUR,
    COMPOSE_PATH,
    DEFAULT_COMPOSE_CATEGORY,
    DEFAULT_COMPOSE_URGENCY,
)
from note_cue.consts.item_consts import MAX_SUMMARY_LENGTH, ItemCategory, Urgency
from note_cue.consts.web_consts import DETAIL_ORIGIN_PARAM, RETURN_PATHS, NavKey, ReturnTo

router = APIRouter(dependencies=[Depends(require_login)], route_class=QqBoardRoute)

COMPOSE_TEMPLATE = "item_new.html"
DEFAULT_CANCEL_PATH = "/"
RATE_LIMITED_MESSAGE = f"新建得太频繁了，每小时最多 {COMPOSE_MAX_PER_HOUR} 条。填写的内容还在，请过一会儿再保存。"
EMPTY_VALUES: dict[str, str] = {"category": DEFAULT_COMPOSE_CATEGORY, "urgency": DEFAULT_COMPOSE_URGENCY}
"""第一次打开时表单里的值；没列出的栏为空。"""
compose_limiter = WindowRateLimiter(COMPOSE_MAX_PER_HOUR)
"""按用户 id 计数，只有内容合格的提交才计一次，填错重试不占次数。"""

ComposeText = Annotated[str, Form()]
"""表单里的一栏。不在这里限长：长度、格式与枚举由 ``ManualItemForm`` 校验，不合格时才能在对应栏说明并保留内容；
请求体总大小另有上限（``MAX_REQUEST_BODY_BYTES``）。"""
ComposeOrigin = Annotated[str | None, Query(alias=DETAIL_ORIGIN_PARAM)]
"""从哪个页面点进来的；与详情页的 ``from`` 一样宽松，非法值按没有来源处理。"""


async def _render_form(
    request: Request,
    return_to: ReturnTo,
    values: Mapping[str, str],
    status_code: int = 200,
    *,
    errors: Mapping[str, str] | None = None,
    form_error: str = "",
) -> HTMLResponse:
    """渲染新建表单。

    Args:
        return_to: 来源页，决定「取消」去哪、侧栏高亮哪一项。
        values: 各栏显示的内容（输入框名 → 值），出错重显时是用户提交的原样。
        errors: 出错的栏（输入框名 → 说明）。
        form_error: 不属于某一栏的错误。
    """
    context: dict[str, Any] = {
        "nav": NavKey(return_to.value) if return_to in NavKey else NavKey.ITEMS,
        "return_to": return_to,
        "cancel_path": RETURN_PATHS.get(return_to, DEFAULT_CANCEL_PATH),
        "values": values,
        "errors": errors or {},
        "form_error": form_error,
        "categories": list(ItemCategory),
        "urgencies": list(Urgency),
        "summary_limit": MAX_SUMMARY_LENGTH,
    }
    return await render_page(request, COMPOSE_TEMPLATE, context, status_code)


@router.get(COMPOSE_PATH, response_class=HTMLResponse)
async def compose_page(request: Request, _qq: QqSelectionDep, origin: ComposeOrigin = None) -> HTMLResponse:
    """新建事务的空表单。``from`` 标明来源页，``qq`` 只用来在离开时带回原来的视图。"""
    return await _render_form(request, parse_origin(origin) or ReturnTo.DETAIL, EMPTY_VALUES)


@router.post(COMPOSE_PATH)
async def create_item(
    request: Request,
    user: CurrentUserDep,
    csrf: CsrfField,
    title: ComposeText = "",
    category: ComposeText = DEFAULT_COMPOSE_CATEGORY,
    urgency: ComposeText = DEFAULT_COMPOSE_URGENCY,
    start_time: ComposeText = "",
    deadline: ComposeText = "",
    location: ComposeText = "",
    action_required: ComposeText = "",
    summary: ComposeText = "",
    return_to: Annotated[ReturnTo, Form()] = ReturnTo.DETAIL,
    return_qq: ReturnQq = [],  # noqa: B006 - FastAPI 每次请求都会复制默认值
    in_place: Annotated[bool, Form()] = False,
) -> Response:
    """新建一条事务，成功后跳到它的详情页（带上来源页与 QQ 筛选，跳转地址只由校验后的值拼出）。

    ``in_place`` 由右下角的小窗（``js/compose.js``）带上：成功时只回 204，人留在原来的页面，不必为他渲染详情页。

    内容不合格返回 422、超过频控返回 429，都重显表单并保留已填内容。``return_to`` 不在白名单里返回 422；
    ``return_qq`` 有编号不属于当前用户时返回 404，不新建。
    """
    verify_csrf(request, csrf)
    qq = await resolve_selection(request, user, return_qq)
    values = {
        "title": title,
        "category": category,
        "urgency": urgency,
        "start_time": start_time,
        "deadline": deadline,
        "location": location,
        "action_required": action_required,
        "summary": summary,
    }
    try:
        form = ManualItemForm.model_validate(values)
    except ValidationError as exc:
        errors = invalid_fields(exc, MANUAL_ITEM_FIELD_MESSAGES)
        return await _render_form(request, return_to, values, HTTP_UNPROCESSABLE_ENTITY, errors=errors)
    if not compose_limiter.try_acquire(str(user.id)):
        return await _render_form(request, return_to, values, HTTP_TOO_MANY_REQUESTS, form_error=RATE_LIMITED_MESSAGE)
    context = get_context(request)
    item_id = await context.manual_items.create(user.id, form.to_draft(context.settings.tz))
    if in_place:
        return Response(status_code=HTTP_NO_CONTENT)
    query: dict[str, str | list[str]] = {**qq.query()}
    if return_to in RETURN_PATHS:
        query[DETAIL_ORIGIN_PARAM] = return_to.value
    target = f"/items/{item_id}"
    return redirect(f"{target}?{urlencode(query, doseq=True)}" if query else target)
