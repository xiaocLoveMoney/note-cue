"""看板按 QQ 切换与筛选（Web 层）：解析并校验地址参数 ``qq``，算出侧栏切换器、筛选控件与来源标注要用的数据。

选择只存在地址里，不写库、不写 Cookie。参数里的编号必须全部属于当前用户，有一个找不到就整体 404。
"""

from collections.abc import Awaitable, Callable, Collection, Coroutine, Mapping
from dataclasses import dataclass
from typing import Annotated, Any
from urllib.parse import urlencode

from fastapi import Depends, Form, Query, Request, Response
from fastapi.routing import APIRoute
from pydantic import Field

from note_cue.api.deps import get_context
from note_cue.api.security import CurrentUser, CurrentUserDep
from note_cue.api.web_common import HTTP_NOT_FOUND, render_page
from note_cue.consts.bulk_consts import BULK_BATCH_PARAM, BULK_NOTICE_PARAM, SELECT_PARAM
from note_cue.consts.qq_consts import MAX_QQ_FILTER_VALUES, MAX_QQ_SEQ, MIN_QQ_SEQ, QQ_PARAM
from note_cue.consts.web_consts import RETURN_ITEM_KEY, RETURN_PATHS, ReturnTo
from note_cue.dao.item_dao import ALL_QQ, QqFilter
from note_cue.service.user_qq_service import QqAccountView, QqNotFoundError

ALL_QQ_LABEL = "全部 QQ"
NAME_SEPARATOR = "、"
QQ_NOT_FOUND_MESSAGE = "QQ 不存在"
GROUPS_PATH = "/groups"
DEFAULT_SWITCH_PATH = RETURN_PATHS[ReturnTo.TODAY]
"""当前页面不支持按 QQ 查看（设置、QQ 接入等）时，切换后去「今天」。"""
BOARD_PATHS = frozenset({*RETURN_PATHS.values(), GROUPS_PATH})
"""支持 ``qq`` 参数的页面，在这些页面上切换时留在原页。"""
VOLATILE_PARAMS = frozenset(
    {
        QQ_PARAM,
        "page",
        RETURN_ITEM_KEY,
        SELECT_PARAM,
        BULK_BATCH_PARAM,
        BULK_NOTICE_PARAM,
        "notice",
        "done",
        "done_tier",
    }
)
"""切换 QQ 时去掉的参数：页码、选中项、勾选状态与上一次操作的提示，换了集合就不再成立。"""
MIN_SWITCHABLE_ACCOUNTS = 2
STATE_ON = "on"
STATE_PARTIAL = "partial"
STATE_OFF = "off"

QqSeq = Annotated[int, Field(ge=MIN_QQ_SEQ, le=MAX_QQ_SEQ)]
QqQuery = Annotated[list[QqSeq], Query(alias=QQ_PARAM, max_length=MAX_QQ_FILTER_VALUES)]
QqField = Annotated[list[QqSeq], Form(alias=QQ_PARAM, max_length=MAX_QQ_FILTER_VALUES)]
"""群分级页表单里带的 QQ 筛选。"""
ReturnQq = Annotated[list[QqSeq], Form(alias=f"return_{QQ_PARAM}", max_length=MAX_QQ_FILTER_VALUES)]
"""反馈与批量表单里带的 QQ 筛选：既决定批量的集合，也决定回到哪个视图。"""


@dataclass(frozen=True, slots=True)
class QqSelection:
    """地址里选了哪些 QQ，已确认都属于当前用户。"""

    seqs: tuple[int, ...] = ()
    """选中的编号，去重、升序；空为全部。"""
    filter: QqFilter = ALL_QQ

    @property
    def is_single(self) -> bool:
        """单独看某一个 QQ。"""
        return len(self.seqs) == 1

    def query(self) -> dict[str, list[str]]:
        """重新拼接地址用的查询参数；全部时为空。"""
        return {QQ_PARAM: [str(seq) for seq in self.seqs]} if self.seqs else {}


ALL_SELECTED = QqSelection()


async def resolve_selection(request: Request, user: CurrentUser, seqs: Collection[int]) -> QqSelection:
    """校验编号全部属于当前用户；结果记在 ``request.state`` 上，渲染外壳时沿用同一份。

    Raises:
        QqNotFoundError: 有编号不存在或属于别人（不区分）；``QqBoardRoute`` 把它变成 404。
        InvalidInputError: 个数或范围越界（Web 层的类型已先挡住）。
        DAOError: 读库失败。
    """
    if not seqs:
        return ALL_SELECTED
    qq_filter = await get_context(request).user_qqs.resolve_filter(user.id, seqs)
    selection = QqSelection(tuple(sorted(set(seqs))), qq_filter)
    request.state.qq_selection = selection
    return selection


async def _page_selection(request: Request, user: CurrentUserDep, seqs: QqQuery = []) -> QqSelection:  # noqa: B006
    """GET 页面的 ``qq`` 参数。"""
    return await resolve_selection(request, user, seqs)


QqSelectionDep = Annotated[QqSelection, Depends(_page_selection)]


def current_selection(request: Request) -> QqSelection:
    """本次请求已校验过的选择；页面不支持筛选、或校验没通过时为全部。"""
    return getattr(request.state, "qq_selection", ALL_SELECTED)


class QqBoardRoute(APIRoute):
    """支持 ``qq`` 参数的路由：编号不存在或属于别人时返回 404 页面。"""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        """在 FastAPI 生成的处理函数外面接住 ``QqNotFoundError``。"""
        handler: Callable[[Request], Awaitable[Response]] = super().get_route_handler()

        async def handle(request: Request) -> Response:
            try:
                return await handler(request)
            except QqNotFoundError:
                return await render_page(request, "error.html", {"message": QQ_NOT_FOUND_MESSAGE}, HTTP_NOT_FOUND)

        return handle


@dataclass(frozen=True, slots=True)
class QqEntry:
    """切换器里的一行。"""

    account: QqAccountView
    pending_count: int
    href: str
    is_selected: bool


@dataclass(frozen=True, slots=True)
class QqBoard:
    """外壳与列表模板用的数据（模板变量 ``qq_board``）。"""

    selection: QqSelection
    accounts: Mapping[int, QqAccountView]
    """编号 → QQ，含全部历史 QQ。"""
    active: tuple[QqEntry, ...]
    retired: tuple[QqEntry, ...]
    """已停用、但还有事务的 QQ。"""
    all_href: str
    switch_path: str
    kept_params: tuple[tuple[str, str], ...]
    """切换与筛选时保留的其他查询参数。"""

    @property
    def entries(self) -> tuple[QqEntry, ...]:
        """可以选择的全部 QQ。"""
        return self.active + self.retired

    @property
    def is_visible(self) -> bool:
        """是否显示切换器、筛选与来源标注；只有一个 QQ 时不显示，页面与单 QQ 时一致。"""
        return len(self.entries) >= MIN_SWITCHABLE_ACCOUNTS

    @property
    def label(self) -> str:
        """当前视图的名字。"""
        names = [self.accounts[seq].name for seq in self.selection.seqs if seq in self.accounts]
        return NAME_SEPARATOR.join(names) or ALL_QQ_LABEL

    @property
    def online_text(self) -> str:
        """侧栏连接状态；只接入一个 QQ 时为空串，沿用「已连接 / 未连接」。"""
        bound = [account for account in self.accounts.values() if not account.is_retired]
        if len(bound) < MIN_SWITCHABLE_ACCOUNTS:
            return ""
        return f"{sum(account.is_online for account in bound)}/{len(bound)} 个 QQ 在线"

    @property
    def online_state(self) -> str:
        """连接状态圆点：全部在线、部分在线、都不在线。"""
        states = [account.is_online for account in self.accounts.values() if not account.is_retired]
        if states and all(states):
            return STATE_ON
        return STATE_PARTIAL if any(states) else STATE_OFF

    def sources(self, seqs: Collection[int]) -> tuple[QqAccountView, ...]:
        """一条事务（或消息、群）要标注的来源 QQ：单独视图下只列另外的来源，不显示切换器时为空。"""
        if not self.is_visible:
            return ()
        hidden = self.selection.seqs if self.selection.is_single else ()
        return tuple(self.accounts[seq] for seq in seqs if seq in self.accounts and seq not in hidden)

    def url(self, path: str) -> str:
        """给站内地址带上当前选择。``path`` 由模板写定，可以已经带查询串。"""
        if not self.selection.seqs:
            return path
        separator = "&" if "?" in path else "?"
        return f"{path}{separator}{urlencode(self.selection.query(), doseq=True)}"


def _switch_url(path: str, params: Collection[tuple[str, str]], seq: int | None = None) -> str:
    pairs = [*params, *([(QQ_PARAM, str(seq))] if seq is not None else [])]
    return f"{path}?{urlencode(pairs)}" if pairs else path


async def load_qq_board(request: Request, user_id: int, switch_path: str | None = None) -> QqBoard:
    """载入当前用户的 QQ 与各自的待确认数。只有一个 QQ 时不查数量。

    Args:
        switch_path: 切换后去哪个页面；缺省留在当前页，当前页不支持筛选时去「今天」。

    Raises:
        DAOError: 读库失败。
    """
    context = get_context(request)
    selection = current_selection(request)
    accounts = await context.user_qqs.list_accounts(user_id)
    is_board_page = switch_path is None and request.url.path in BOARD_PATHS
    path = switch_path or (request.url.path if is_board_page else DEFAULT_SWITCH_PATH)
    params = dict(request.query_params) if is_board_page else {}
    kept = tuple((key, value) for key, value in params.items() if key not in VOLATILE_PARAMS)
    active: list[QqEntry] = []
    retired: list[QqEntry] = []
    if len(accounts) >= MIN_SWITCHABLE_ACCOUNTS:
        retired_seqs = [account.seq for account in accounts if account.is_retired]
        counts = await context.dashboard.count_items_by_qq(user_id, retired_seqs)
        for account in accounts:
            seq = account.seq
            is_selected = seq in selection.seqs
            entry = QqEntry(account, counts.pending.get(seq, 0), _switch_url(path, kept, seq), is_selected)
            if not account.is_retired:
                active.append(entry)
            elif seq in counts.retired_with_items or is_selected:
                retired.append(entry)
    by_seq = {account.seq: account for account in accounts}
    return QqBoard(selection, by_seq, tuple(active), tuple(retired), _switch_url(path, kept), path, kept)


def board_page_url(request: Request, selection: QqSelection) -> Callable[..., str]:
    """模板里 ``page_url`` 的看板版：签名与 ``web_common.page_url`` 相同，但 ``qq`` 可以有多个值，不会只剩最后一个。"""

    def page_url(_request: Request, **changes: object) -> str:
        params: dict[str, object] = {**request.query_params}
        # 上一次操作的提示只显示一次，页面里的链接不带着它
        params.pop(BULK_NOTICE_PARAM, None)
        if QQ_PARAM in params:
            params.pop(QQ_PARAM)
            params |= selection.query()
        for key, value in changes.items():
            if value is None:
                params.pop(key, None)
            else:
                params[key] = str(value)
        query = urlencode(params, doseq=True)
        return f"{request.url.path}?{query}" if query else request.url.path

    return page_url
