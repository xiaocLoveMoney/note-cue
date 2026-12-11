"""看板页面：登录、事务列表、详情与反馈、群分级管理。全部页面服务端渲染，无前端脚本。"""

from typing import Annotated

from fastapi import APIRouter, Depends, Form, Path, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import ValidationError

from note_cue.api.deps import get_context
from note_cue.api.forms import CorrectionForm
from note_cue.api.security import LoginRateLimiter, require_login, secret_equals, start_session, verify_csrf
from note_cue.consts.group_consts import GroupTier
from note_cue.consts.item_consts import FeedbackVerdict, ItemStatus
from note_cue.consts.web_consts import (
    CSRF_FORM_FIELD,
    DEFAULT_PAGE_SIZE,
    MAX_PAGE_NUMBER,
    MAX_PAGE_SIZE,
    MAX_PASSWORD_LENGTH,
    ItemSortField,
)
from note_cue.dao.item_dao import ItemQuery
from note_cue.model.schemas import MAX_GROUP_ID, MIN_GROUP_ID
from note_cue.service.errors import InvalidInputError, ItemNotFoundError

router = APIRouter()
protected = APIRouter(dependencies=[Depends(require_login)])
login_limiter = LoginRateLimiter()

HTTP_SEE_OTHER = 303
HTTP_BAD_REQUEST = 400
HTTP_UNAUTHORIZED = 401
HTTP_NOT_FOUND = 404
HTTP_TOO_MANY_REQUESTS = 429
MAX_ITEM_ID = 2**31 - 1
UNKNOWN_CLIENT = "unknown"
CsrfField = Annotated[str, Form(alias=CSRF_FORM_FIELD, max_length=MAX_PASSWORD_LENGTH)]


def _render(request: Request, name: str, context: dict | None = None, status_code: int = 200) -> HTMLResponse:
    return request.app.state.templates.TemplateResponse(request, name, context or {}, status_code=status_code)


def _redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=HTTP_SEE_OTHER)


@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request) -> HTMLResponse:
    """登录页。"""
    return _render(request, "login.html")


@router.post("/login", response_class=HTMLResponse)
async def login(
    request: Request,
    csrf: CsrfField,
    password: Annotated[str, Form(max_length=MAX_PASSWORD_LENGTH)],
) -> Response:
    """校验口令；同一来源连续失败过多会被暂时锁定。"""
    verify_csrf(request, csrf)
    client = request.client.host if request.client else UNKNOWN_CLIENT
    if login_limiter.is_locked(client):
        return _render(request, "login.html", {"error": "失败次数过多，请稍后再试"}, HTTP_TOO_MANY_REQUESTS)
    expected = get_context(request).settings.dashboard_password.get_secret_value()
    if not secret_equals(password, expected):
        login_limiter.record_failure(client)
        return _render(request, "login.html", {"error": "口令错误"}, HTTP_UNAUTHORIZED)
    login_limiter.reset(client)
    start_session(request)
    return _redirect("/")


@protected.post("/logout")
async def logout(request: Request, csrf: CsrfField) -> RedirectResponse:
    """退出登录。"""
    verify_csrf(request, csrf)
    request.session.clear()
    return _redirect("/login")


@protected.get("/", response_class=HTMLResponse)
async def item_list(
    request: Request,
    status: Annotated[ItemStatus | None, Query()] = None,
    sort: Annotated[ItemSortField, Query()] = ItemSortField.CREATED,
    page: Annotated[int, Query(ge=1, le=MAX_PAGE_NUMBER)] = 1,
    page_size: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = DEFAULT_PAGE_SIZE,
) -> HTMLResponse:
    """事务列表，支持按状态筛选、白名单字段排序与分页。"""
    context = get_context(request)
    items, total = await context.dashboard.list_items(ItemQuery(status, sort, page, page_size))
    page_count = max(1, (total + page_size - 1) // page_size)
    return _render(
        request,
        "items.html",
        {
            "items": items,
            "total": total,
            "page": page,
            "page_count": page_count,
            "page_size": page_size,
            "status": status,
            "sort": sort,
            "statuses": list(ItemStatus),
            "sorts": list(ItemSortField),
            "stats": await context.dashboard.stats(),
            "onebot_connected": context.sync.is_connected,
        },
    )


@protected.get("/items/{item_id}", response_class=HTMLResponse)
async def item_detail(request: Request, item_id: Annotated[int, Path(ge=1, le=MAX_ITEM_ID)]) -> HTMLResponse:
    """事务详情：字段、来源消息溯源、反馈表单、推送记录。"""
    try:
        detail = await get_context(request).dashboard.item_detail(item_id)
    except ItemNotFoundError:
        return _render(request, "error.html", {"message": "事务不存在"}, HTTP_NOT_FOUND)
    return _render(request, "item_detail.html", {"detail": detail, "item": detail.item})


@protected.post("/items/{item_id}/feedback")
async def submit_feedback(
    request: Request,
    item_id: Annotated[int, Path(ge=1, le=MAX_ITEM_ID)],
    csrf: CsrfField,
    verdict: Annotated[FeedbackVerdict, Form()],
    title: Annotated[str, Form(max_length=MAX_PASSWORD_LENGTH)] = "",
    start_time: Annotated[str, Form(max_length=MAX_PASSWORD_LENGTH)] = "",
    deadline: Annotated[str, Form(max_length=MAX_PASSWORD_LENGTH)] = "",
    location: Annotated[str, Form(max_length=MAX_PASSWORD_LENGTH)] = "",
    action_required: Annotated[str, Form(max_length=MAX_PASSWORD_LENGTH)] = "",
) -> Response:
    """提交反馈：相关 / 无关 / 纠正字段。"""
    verify_csrf(request, csrf)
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
            return _render(request, "error.html", {"message": "纠正内容不合法"}, HTTP_BAD_REQUEST)
        correction = form.to_correction(context.settings.tz)
    try:
        await context.feedback.submit(item_id, verdict, correction)
    except ItemNotFoundError:
        return _render(request, "error.html", {"message": "事务不存在"}, HTTP_NOT_FOUND)
    return _redirect(f"/items/{item_id}")


@protected.get("/groups", response_class=HTMLResponse)
async def group_list(request: Request) -> HTMLResponse:
    """群分级管理页。"""
    groups = await get_context(request).dashboard.list_groups()
    return _render(request, "groups.html", {"groups": groups, "tiers": list(GroupTier)})


@protected.post("/groups/{group_id}/tier")
async def update_group_tier(
    request: Request,
    group_id: Annotated[int, Path(ge=MIN_GROUP_ID, le=MAX_GROUP_ID)],
    csrf: CsrfField,
    tier: Annotated[GroupTier, Form()],
) -> Response:
    """修改群分级。"""
    verify_csrf(request, csrf)
    try:
        await get_context(request).dashboard.update_group_tier(group_id, tier)
    except InvalidInputError:
        return _render(request, "error.html", {"message": "群不存在"}, HTTP_NOT_FOUND)
    return _redirect("/groups")


router.include_router(protected)
