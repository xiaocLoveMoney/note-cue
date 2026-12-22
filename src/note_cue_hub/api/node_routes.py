"""用户自己的服务器：首页、列表、接入向导、详情与各项操作。

业务规则在 ``NodeService``；这里做参数校验、频控提示与页面。别人的服务器、不存在的服务器与格式不对的编号
都返回同一个 404 页面。安装码的明文只出现在生成它的那次响应里，不进重定向地址。
"""

import logging
from collections.abc import Awaitable
from enum import StrEnum
from typing import Annotated, Any

from fastapi import APIRouter, Form, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from note_cue.api.security import CurrentUser, CurrentUserDep, client_ip, verify_csrf
from note_cue.api.web_common import (
    HTTP_BAD_REQUEST,
    HTTP_CONFLICT,
    HTTP_NOT_FOUND,
    HTTP_TOO_MANY_REQUESTS,
    CsrfField,
    redirect,
    render_page,
)
from note_cue.clock import now_millis
from note_cue.consts.auth_consts import MAX_PASSWORD_LENGTH, MAX_TOTP_CODE_LENGTH
from note_cue.consts.web_consts import CACHE_CONTROL_HEADER
from note_cue.service.user_admin_service import Reauth, ReauthFailedError
from note_cue_hub.api import admin_user_routes
from note_cue_hub.api.deps import get_context
from note_cue_hub.consts.node_consts import (
    INSTALL_TOKEN_TTL_MINUTES,
    MAX_NODE_NAME_INPUT_LENGTH,
    MAX_NODE_NAME_LENGTH,
    MAX_NODES_PER_USER,
    WIZARD_POLL_SECONDS,
)
from note_cue_hub.consts.web_consts import NODES_PATH, HubNavKey
from note_cue_hub.model.orm import Node
from note_cue_hub.service.node_errors import InstallCommandLimitedError, NodeNotFoundError
from note_cue_hub.service.node_service import (
    HubAddressMissingError,
    NodeCommand,
    NodeLimitError,
    NodeNameCharacterError,
    NodeNameLengthError,
    ReleaseUnavailableError,
)
from note_cue_hub.service.wizard import WizardState, WizardStep, node_status, resolve_step

logger = logging.getLogger(__name__)

router = APIRouter()

NEW_NODE_PATH = NODES_PATH + "/new"
NODE_PATH = NODES_PATH + "/{public_id}"
NODE_NOT_FOUND_MESSAGE = "服务器不存在"
NO_STORE = "no-store"
STEP_TEMPLATES: dict[WizardStep, str] = {
    WizardStep.NAME: "nodes/step_name.html",
    WizardStep.COMMAND: "nodes/step_command.html",
    WizardStep.WAIT: "nodes/step_wait.html",
    WizardStep.DOMAIN: "nodes/step_domain.html",
    WizardStep.ACCOUNT: "nodes/step_account.html",
}

NameField = Annotated[str, Form(max_length=MAX_NODE_NAME_INPUT_LENGTH)]
ReauthPasswordField = Annotated[str, Form(alias="current_password", max_length=MAX_PASSWORD_LENGTH)]
TotpField = Annotated[str, Form(max_length=MAX_TOTP_CODE_LENGTH)]


class NodeNotice(StrEnum):
    """操作后的提示（经查询参数传递，取值走白名单）；文案在 ``nodes/_nodes.html``。"""

    RENAMED = "renamed"
    NAME_LENGTH = "name_length"
    NAME_CHARACTER = "name_character"
    REVOKED = "revoked"
    DELETED = "deleted"
    REAUTH_FAILED = "reauth_failed"
    REAUTH_LOCKED = "reauth_locked"


class SetupError(StrEnum):
    """向导前两屏没有做成的原因；文案在 ``nodes/_nodes.html``。"""

    NAME_LENGTH = "name_length"
    NAME_CHARACTER = "name_character"
    NODE_LIMIT = "node_limit"
    COMMAND_LIMITED = "command_limited"
    NO_RELEASE = "no_release"
    NO_ADDRESS = "no_address"


NoticeParam = Annotated[NodeNotice | None, Query()]


async def _not_found(request: Request) -> HTMLResponse:
    return await render_page(request, "error.html", {"message": NODE_NOT_FOUND_MESSAGE}, HTTP_NOT_FOUND)


def _node_url(public_id: str) -> str:
    return f"{NODES_PATH}/{public_id}"


def _setup_url(public_id: str) -> str:
    return f"{_node_url(public_id)}/setup"


async def _render_step(
    request: Request, step: WizardStep, status_code: int = 200, *, error: SetupError | None = None, **values: Any
) -> HTMLResponse:
    """渲染向导的一屏。"""
    context: dict[str, Any] = {
        "nav": HubNavKey.NODES.value,
        "step": step.value,
        "error": error,
        "max_name_length": MAX_NODE_NAME_LENGTH,
        "max_nodes": MAX_NODES_PER_USER,
        "node": None,
        "state": None,
        "command": None,
        **values,
    }
    return await render_page(request, STEP_TEMPLATES[step], context, status_code)


async def _render_node_step(
    request: Request,
    step: WizardStep,
    node: Node,
    state: WizardState,
    status_code: int = 200,
    *,
    error: SetupError | None = None,
    command: NodeCommand | None = None,
) -> HTMLResponse:
    return await _render_step(
        request,
        step,
        status_code,
        error=error,
        node=node,
        state=state,
        command=command,
        code_minutes=INSTALL_TOKEN_TTL_MINUTES,
        poll_seconds=WIZARD_POLL_SECONDS,
        download_prefix=get_context(request).nodes.download_prefix,
    )


@router.get("/")
async def home(_user: CurrentUserDep) -> RedirectResponse:
    """首页就是「我的服务器」。"""
    return redirect(NODES_PATH)


@router.get(NODES_PATH, response_class=HTMLResponse)
async def nodes_page(request: Request, user: CurrentUserDep, notice: NoticeParam = None) -> HTMLResponse:
    """自己的服务器列表；只查当前用户名下的。"""
    nodes = await get_context(request).nodes.list_nodes(user.id)
    now = now_millis()
    values = {
        "nav": HubNavKey.NODES.value,
        "entries": [(node, node_status(node, now)) for node in nodes],
        "can_add": len(nodes) < MAX_NODES_PER_USER,
        "max_nodes": MAX_NODES_PER_USER,
        "notice": notice,
    }
    return await render_page(request, "nodes/index.html", values)


@router.get(NEW_NODE_PATH, response_class=HTMLResponse)
async def new_node_page(request: Request, user: CurrentUserDep) -> HTMLResponse:
    """向导第 1 步：起名字。已经到上限时直接说明，不让人白填。"""
    nodes = await get_context(request).nodes.list_nodes(user.id)
    error = SetupError.NODE_LIMIT if len(nodes) >= MAX_NODES_PER_USER else None
    return await _render_step(request, WizardStep.NAME, error=error, name="")


@router.post(NODES_PATH)
async def create_node(request: Request, user: CurrentUserDep, csrf: CsrfField, name: NameField = "") -> Response:
    """登记一台服务器，成功后进入第 2 步；失败时留在第 1 步，保留填过的名字。"""
    verify_csrf(request, csrf)
    status_code = HTTP_BAD_REQUEST
    try:
        public_id = await get_context(request).nodes.create(user, name, request)
    except NodeNameLengthError:
        error = SetupError.NAME_LENGTH
    except NodeNameCharacterError:
        error = SetupError.NAME_CHARACTER
    except NodeLimitError:
        error, status_code = SetupError.NODE_LIMIT, HTTP_CONFLICT
    except NodeNotFoundError:
        return await _not_found(request)
    else:
        return redirect(_setup_url(public_id))
    return await _render_step(request, WizardStep.NAME, status_code, error=error, name=name)


@router.get(NODE_PATH, response_class=HTMLResponse)
async def node_page(request: Request, user: CurrentUserDep, public_id: str, notice: NoticeParam = None) -> HTMLResponse:
    """服务器详情：最近一次消息、版本、是否正常、上次更新结果，以及各项操作。"""
    try:
        node = await get_context(request).nodes.get_node(user.id, public_id)
    except NodeNotFoundError:
        return await _not_found(request)
    values = {
        "nav": HubNavKey.NODES.value,
        "node": node,
        "status": node_status(node, now_millis()),
        "notice": notice,
        "max_name_length": MAX_NODE_NAME_LENGTH,
    }
    return await render_page(request, "nodes/detail.html", values)


@router.get(NODE_PATH + "/setup", response_class=HTMLResponse)
async def setup_page(
    request: Request,
    user: CurrentUserDep,
    public_id: str,
    step: Annotated[int | None, Query()] = None,
) -> Response:
    """接入向导的当前屏；``step`` 指向别的屏时带回当前屏，只允许退回第 2 步重新生成安装命令。"""
    try:
        node, state = await get_context(request).nodes.get_wizard(user.id, public_id)
    except NodeNotFoundError:
        return await _not_found(request)
    shown = resolve_step(state, step)
    if shown is None:
        return redirect(_setup_url(public_id))
    return await _render_node_step(request, shown, node, state)


@router.get(NODE_PATH + "/progress")
async def setup_progress(request: Request, user: CurrentUserDep, public_id: str) -> JSONResponse:
    """向导轮询用的进度：``{"step", "status", "error"}``；查不到时 404 ``{"error": "not_found"}``。"""
    headers = {CACHE_CONTROL_HEADER: NO_STORE}
    try:
        _, state = await get_context(request).nodes.get_wizard(user.id, public_id)
    except NodeNotFoundError:
        return JSONResponse({"error": "not_found"}, HTTP_NOT_FOUND, headers)
    return JSONResponse({"step": state.step.value, "status": state.status.value, "error": state.error}, headers=headers)


@router.post(NODE_PATH + "/command", response_class=HTMLResponse)
async def issue_command(request: Request, user: CurrentUserDep, public_id: str, csrf: CsrfField) -> HTMLResponse:
    """生成安装命令与安装码，直接在这次响应里显示；以前没用过的安装码作废。"""
    verify_csrf(request, csrf)
    service = get_context(request).nodes
    command, error, status_code = None, None, 200
    try:
        try:
            command = await service.issue_command(user.id, public_id, request)
        except InstallCommandLimitedError:
            error, status_code = SetupError.COMMAND_LIMITED, HTTP_TOO_MANY_REQUESTS
        except ReleaseUnavailableError:
            error, status_code = SetupError.NO_RELEASE, HTTP_CONFLICT
        except HubAddressMissingError:
            logger.error("install command unavailable: PUBLIC_BASE_URL is not set")
            error, status_code = SetupError.NO_ADDRESS, HTTP_CONFLICT
        node, state = await service.get_wizard(user.id, public_id)
    except NodeNotFoundError:
        return await _not_found(request)
    return await _render_node_step(request, WizardStep.COMMAND, node, state, status_code, error=error, command=command)


@router.post(NODE_PATH + "/rename")
async def rename_node(
    request: Request, user: CurrentUserDep, public_id: str, csrf: CsrfField, name: NameField = ""
) -> Response:
    """改名。"""
    verify_csrf(request, csrf)
    notice = NodeNotice.RENAMED
    try:
        await get_context(request).nodes.rename(user, public_id, name, request)
    except NodeNotFoundError:
        return await _not_found(request)
    except NodeNameLengthError:
        notice = NodeNotice.NAME_LENGTH
    except NodeNameCharacterError:
        notice = NodeNotice.NAME_CHARACTER
    return redirect(f"{_node_url(public_id)}?notice={notice.value}")


async def _run_sensitive(
    request: Request, user: CurrentUser, public_id: str, action: Awaitable[None], done_url: str
) -> Response:
    """执行要求二次验证的动作。失败计数与用户管理共用一份，换个页面猜口令不会多出次数。"""
    try:
        await action
    except NodeNotFoundError:
        return await _not_found(request)
    except ReauthFailedError:
        admin_user_routes.reauth_limiter.record_failure(str(user.id))
        logger.warning("node reauth failed: user=%s ip=%s", user.id, client_ip(request))
        return redirect(f"{_node_url(public_id)}?notice={NodeNotice.REAUTH_FAILED.value}")
    admin_user_routes.reauth_limiter.reset(str(user.id))
    return redirect(done_url)


async def _refuse_if_locked(request: Request, user: CurrentUser, public_id: str) -> Response | None:
    """验证失败次数过多时拒绝；先确认服务器是自己的，免得锁定期间的响应能区分别人的与自己的。"""
    if not admin_user_routes.reauth_limiter.is_locked(str(user.id)):
        return None
    try:
        await get_context(request).nodes.get_node(user.id, public_id)
    except NodeNotFoundError:
        return await _not_found(request)
    return redirect(f"{_node_url(public_id)}?notice={NodeNotice.REAUTH_LOCKED.value}")


@router.post(NODE_PATH + "/revoke")
async def revoke_node(
    request: Request,
    user: CurrentUserDep,
    public_id: str,
    csrf: CsrfField,
    reauth_code: ReauthPasswordField = "",
    totp_code: TotpField = "",
) -> Response:
    """断开服务器（二次验证）：立即不再接受它的消息，服务器上的程序继续运行。"""
    verify_csrf(request, csrf)
    async with admin_user_routes.reauth_limiter.exclusive(str(user.id)):
        refused = await _refuse_if_locked(request, user, public_id)
        if refused is not None:
            return refused
        reauth = Reauth(reauth_code, totp_code.strip())
        action = get_context(request).nodes.revoke(user, public_id, reauth, request)
        done_url = f"{_node_url(public_id)}?notice={NodeNotice.REVOKED.value}"
        return await _run_sensitive(request, user, public_id, action, done_url)


@router.post(NODE_PATH + "/delete")
async def delete_node(
    request: Request,
    user: CurrentUserDep,
    public_id: str,
    csrf: CsrfField,
    reauth_code: ReauthPasswordField = "",
    totp_code: TotpField = "",
) -> Response:
    """从列表里删除服务器（二次验证）。"""
    verify_csrf(request, csrf)
    async with admin_user_routes.reauth_limiter.exclusive(str(user.id)):
        refused = await _refuse_if_locked(request, user, public_id)
        if refused is not None:
            return refused
        reauth = Reauth(reauth_code, totp_code.strip())
        action = get_context(request).nodes.delete(user, public_id, reauth, request)
        return await _run_sensitive(request, user, public_id, action, f"{NODES_PATH}?notice={NodeNotice.DELETED.value}")
