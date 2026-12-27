"""群分级页（全部按当前登录用户取数）：筛选、排序、单个切换与两种批量设置（勾选的群 / 当前筛选出的全部群）。

全部是普通表单提交，无 JS 时完整可用；``static/js/groups.js`` 只做全选与已选数量显示。
操作后重定向回原来的筛选视图，查询参数一律由校验过的值重新拼接，不回显原始输入。
"""

from typing import Annotated
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, Path, Query, Request
from fastapi.responses import HTMLResponse, Response
from pydantic import Field

from note_cue.api.deps import get_context
from note_cue.api.qq_board import GROUPS_PATH, QqBoardRoute, QqField, QqSelection, QqSelectionDep, resolve_selection
from note_cue.api.render import HTTP_NOT_FOUND, CsrfField, redirect, render_page
from note_cue.api.security import CurrentUserDep, require_login, verify_csrf
from note_cue.consts.group_consts import (
    BULK_PREVIEW_NAME_COUNT,
    DEFAULT_GROUP_SORT,
    GROUP_SEARCH_PARAM,
    GROUP_SORT_PARAM,
    GROUP_TIER_PARAM,
    MAX_BULK_FORM_IDS,
    MAX_BULK_GROUPS,
    MAX_GROUP_SEARCH_LENGTH,
    MAX_TIER_FIELD_LENGTH,
    GroupNotice,
    GroupSortField,
    GroupTier,
)
from note_cue.consts.qq_consts import QQ_PARAM
from note_cue.consts.web_consts import NavKey
from note_cue.model.schemas import MAX_GROUP_ID, MIN_GROUP_ID
from note_cue.service.dashboard_service import BulkTierResult, GroupFilter, group_display_name
from note_cue.service.errors import GroupNotFoundError, InvalidInputError, TooManyGroupsError
from note_cue.service.quota_service import GroupLimitReachedError

router = APIRouter(dependencies=[Depends(require_login)], route_class=QqBoardRoute)

DONE_PARAM = "done"
DONE_TIER_PARAM = "done_tier"
NOTICE_PARAM = "notice"
UNNAMED_GROUP = "未命名群"

SearchQuery = Annotated[str, Query(alias=GROUP_SEARCH_PARAM, max_length=MAX_GROUP_SEARCH_LENGTH)]
SearchField = Annotated[str, Form(alias=GROUP_SEARCH_PARAM, max_length=MAX_GROUP_SEARCH_LENGTH)]
TierField = Annotated[str, Form(max_length=MAX_TIER_FIELD_LENGTH)]
SortField = Annotated[str, Form(alias=GROUP_SORT_PARAM, max_length=MAX_TIER_FIELD_LENGTH)]
GroupIdItem = Annotated[int, Field(ge=MIN_GROUP_ID, le=MAX_GROUP_ID)]
ResultCount = Annotated[int, Query(ge=0, le=MAX_BULK_GROUPS)]


def _parse_tier(value: str) -> GroupTier | None:
    """分级参数按白名单解析；空串与白名单外的值都当作未指定（不报错，也不回显）。"""
    return GroupTier(value) if value in GroupTier else None


def _parse_filter(query: str, tier: str, sort: str, qq: QqSelection) -> GroupFilter:
    """把查询参数或隐藏字段里的筛选条件转成 ``GroupFilter``；排序不在白名单内时用默认排序。"""
    sort_field = GroupSortField(sort) if sort in GroupSortField else DEFAULT_GROUP_SORT
    return GroupFilter(query=query.strip(), tier=_parse_tier(tier), sort=sort_field, qq_seqs=qq.seqs)


def _filter_params(group_filter: GroupFilter) -> dict[str, str | list[str]]:
    """筛选条件对应的查询参数，取默认值的不带。"""
    params: dict[str, str | list[str]] = {}
    if group_filter.query:
        params[GROUP_SEARCH_PARAM] = group_filter.query
    if group_filter.tier is not None:
        params[GROUP_TIER_PARAM] = group_filter.tier.value
    if group_filter.sort != DEFAULT_GROUP_SORT:
        params[GROUP_SORT_PARAM] = group_filter.sort.value
    if group_filter.qq_seqs:
        params[QQ_PARAM] = [str(seq) for seq in group_filter.qq_seqs]
    return params


def _groups_url(group_filter: GroupFilter, extra: dict[str, str] | None = None) -> str:
    params = {**_filter_params(group_filter), **(extra or {})}
    return f"{GROUPS_PATH}?{urlencode(params, doseq=True)}" if params else GROUPS_PATH


def _notice_redirect(group_filter: GroupFilter, notice: GroupNotice) -> Response:
    return redirect(_groups_url(group_filter, {NOTICE_PARAM: notice.value}))


def _result_redirect(group_filter: GroupFilter, tier: GroupTier, result: BulkTierResult) -> Response:
    extra = {
        NOTICE_PARAM: GroupNotice.UPDATED.value,
        DONE_PARAM: str(result.updated),
        DONE_TIER_PARAM: tier.value,
    }
    return redirect(_groups_url(group_filter, extra))


@router.get(GROUPS_PATH, response_class=HTMLResponse)
async def group_list(
    request: Request,
    user: CurrentUserDep,
    qq: QqSelectionDep,
    query: SearchQuery = "",
    tier: Annotated[str, Query(max_length=MAX_TIER_FIELD_LENGTH)] = "",
    sort: Annotated[str, Query(max_length=MAX_TIER_FIELD_LENGTH)] = "",
    notice: Annotated[GroupNotice | None, Query()] = None,
    done: ResultCount = 0,
    done_tier: Annotated[GroupTier | None, Query()] = None,
) -> HTMLResponse:
    """群分级页：各群分级与近几天消息量，可按名称 / 备注搜索、按分级与 QQ 筛选、排序。

    另带配额、今日模型用量与每日预算。
    """
    context = get_context(request)
    group_filter = _parse_filter(query, tier, sort, qq)
    page_settings = await context.user_settings.get_groups_page_settings(user.id)
    listing = await context.dashboard.list_group_page(user.id, group_filter)
    values = {
        "groups": listing.all_rows,
        "rows": listing.rows,
        "group_filter": group_filter,
        "clear_url": _groups_url(GroupFilter(sort=group_filter.sort, qq_seqs=group_filter.qq_seqs)),
        "tiers": list(GroupTier),
        "sorts": list(GroupSortField),
        "notice": notice,
        "done": done,
        "done_tier": done_tier,
        "max_bulk_groups": MAX_BULK_GROUPS,
        "max_search_length": MAX_GROUP_SEARCH_LENGTH,
        "stats": await context.dashboard.stats(user.id),
        "daily_budget_usd": page_settings.daily_budget_usd,
        "quota": await context.quotas.get_usage(user.id),
        "is_group_limit_error": notice == GroupNotice.LIMIT_REACHED,
        "nav": NavKey.GROUPS,
    }
    return await render_page(request, "groups.html", values, ui=page_settings.ui)


@router.post("/groups/{group_id}/tier")
async def update_group_tier(
    request: Request,
    user: CurrentUserDep,
    group_id: Annotated[int, Path(ge=MIN_GROUP_ID, le=MAX_GROUP_ID)],
    csrf: CsrfField,
    tier: Annotated[GroupTier, Form()],
    query: SearchField = "",
    filter_tier: TierField = "",
    sort: SortField = "",
    qq_seqs: QqField = [],  # noqa: B006 - FastAPI 每次请求都会复制默认值
) -> Response:
    """修改当前用户某个群的分级，回到原来的筛选视图；别人的群与不存在的群一样返回 404，超过群数上限时带提示。"""
    verify_csrf(request, csrf)
    group_filter = _parse_filter(query, filter_tier, sort, await resolve_selection(request, user, qq_seqs))
    try:
        await get_context(request).dashboard.update_group_tier(user.id, group_id, tier)
    except InvalidInputError:
        return await render_page(request, "error.html", {"message": "群不存在"}, HTTP_NOT_FOUND)
    except GroupLimitReachedError:
        return _notice_redirect(group_filter, GroupNotice.LIMIT_REACHED)
    return redirect(_groups_url(group_filter))


@router.post("/groups/bulk")
async def bulk_update_selected(
    request: Request,
    user: CurrentUserDep,
    csrf: CsrfField,
    group_ids: Annotated[list[GroupIdItem] | None, Form(max_length=MAX_BULK_FORM_IDS)] = None,
    target_tier: TierField = "",
    query: SearchField = "",
    filter_tier: TierField = "",
    sort: SortField = "",
    qq_seqs: QqField = [],  # noqa: B006 - FastAPI 每次请求都会复制默认值
) -> Response:
    """把当前用户勾选的群设为同一分级。群号逐个校验范围，单次数量有上限，一个事务内完成。

    含别人的群或不存在的群时整批不执行，返回 404；会超过关注的群数上限时也整批不执行，带提示跳回。
    """
    verify_csrf(request, csrf)
    group_filter = _parse_filter(query, filter_tier, sort, await resolve_selection(request, user, qq_seqs))
    tier = _parse_tier(target_tier)
    if tier is None:
        return _notice_redirect(group_filter, GroupNotice.NO_TIER)
    if not group_ids:
        return _notice_redirect(group_filter, GroupNotice.EMPTY_SELECTION)
    try:
        result = await get_context(request).dashboard.bulk_update_group_tiers(user.id, group_ids, tier)
    except TooManyGroupsError:
        return _notice_redirect(group_filter, GroupNotice.TOO_MANY)
    except GroupLimitReachedError:
        return _notice_redirect(group_filter, GroupNotice.LIMIT_REACHED)
    except GroupNotFoundError:
        return await render_page(request, "error.html", {"message": "群不存在"}, HTTP_NOT_FOUND)
    return _result_redirect(group_filter, tier, result)


@router.post("/groups/bulk/preview", response_class=HTMLResponse)
async def bulk_filtered_preview(
    request: Request,
    user: CurrentUserDep,
    csrf: CsrfField,
    target_tier: TierField = "",
    query: SearchField = "",
    filter_tier: TierField = "",
    sort: SortField = "",
    qq_seqs: QqField = [],  # noqa: B006 - FastAPI 每次请求都会复制默认值
) -> Response:
    """按筛选批量的确认页：列出将受影响的群数与前几个群名，确认后才真正修改。

    不用 ``confirm()`` 弹窗：严格 CSP 下没有内联脚本，且无 JS 时也要有二次确认。
    """
    verify_csrf(request, csrf)
    group_filter = _parse_filter(query, filter_tier, sort, await resolve_selection(request, user, qq_seqs))
    tier = _parse_tier(target_tier)
    if tier is None:
        return _notice_redirect(group_filter, GroupNotice.NO_TIER)
    listing = await get_context(request).dashboard.list_group_page(user.id, group_filter)
    if not listing.rows:
        return _notice_redirect(group_filter, GroupNotice.EMPTY_FILTER)
    if len(listing.rows) > MAX_BULK_GROUPS:
        return _notice_redirect(group_filter, GroupNotice.TOO_MANY)
    values = {
        "target_tier": tier,
        "group_filter": group_filter,
        "total": len(listing.rows),
        "names": [group_display_name(row.group) or UNNAMED_GROUP for row in listing.rows[:BULK_PREVIEW_NAME_COUNT]],
        "back_url": _groups_url(group_filter),
        "nav": NavKey.GROUPS,
    }
    return await render_page(request, "groups_confirm.html", values, qq_switch_path=GROUPS_PATH)


@router.post("/groups/bulk/filtered")
async def bulk_update_filtered(
    request: Request,
    user: CurrentUserDep,
    csrf: CsrfField,
    target_tier: TierField = "",
    query: SearchField = "",
    filter_tier: TierField = "",
    sort: SortField = "",
    qq_seqs: QqField = [],  # noqa: B006 - FastAPI 每次请求都会复制默认值
) -> Response:
    """确认页提交：按筛选条件在服务端重新算出群集合后批量修改，不信任页面上的旧列表。"""
    verify_csrf(request, csrf)
    group_filter = _parse_filter(query, filter_tier, sort, await resolve_selection(request, user, qq_seqs))
    tier = _parse_tier(target_tier)
    if tier is None:
        return _notice_redirect(group_filter, GroupNotice.NO_TIER)
    try:
        result = await get_context(request).dashboard.bulk_update_filtered_tiers(user.id, group_filter, tier)
    except TooManyGroupsError:
        return _notice_redirect(group_filter, GroupNotice.TOO_MANY)
    except GroupLimitReachedError:
        return _notice_redirect(group_filter, GroupNotice.LIMIT_REACHED)
    if result.updated == 0:
        return _notice_redirect(group_filter, GroupNotice.EMPTY_FILTER)
    return _result_redirect(group_filter, tier, result)
