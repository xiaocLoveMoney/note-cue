"""给节点上的更新程序用的接口：登记与上报状态。

不看 Cookie，也不需要 CSRF token：凭证在正文或 ``Authorization`` 头里，浏览器不会自动带上。
响应一律是 JSON 且不缓存。来源地址只用作内存里的频控键，不写日志、审计与数据库。
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from note_cue.api.security import WindowRateLimiter, client_key
from note_cue.api.web_common import (
    HTTP_FORBIDDEN,
    HTTP_TOO_MANY_REQUESTS,
    HTTP_UNAUTHORIZED,
    HTTP_UNPROCESSABLE_ENTITY,
)
from note_cue.consts.web_consts import CACHE_CONTROL_HEADER, NO_STORE
from note_cue_hub.api.deps import get_context
from note_cue_hub.consts.node_consts import (
    HEARTBEAT_MAX_PER_SOURCE_PER_HOUR,
    INVALID_TOKEN_MAX_PER_HOUR,
    NODE_API_PROTOCOL,
    NODE_REQUEST_MAX_BYTES,
    NODE_TOKEN_REGEX,
    REGISTER_MAX_PER_HOUR,
)
from note_cue_hub.model.node_schemas import (
    NodeReport,
    NodeRequestInvalidError,
    RegisterForm,
    parse_node_request,
)
from note_cue_hub.service.node_errors import HeartbeatLimitedError, NodeTokenInvalidError

router = APIRouter()

NODE_REGISTER_PATH = "/api/node/register"
NODE_HEARTBEAT_PATH = "/api/node/heartbeat"
HTTP_CONTENT_TOO_LARGE = 413
HTTP_UNSUPPORTED_MEDIA_TYPE = 415
JSON_MEDIA_TYPE = "application/json"
MEDIA_TYPE_SEPARATOR = ";"
CONTENT_TYPE_HEADER = "Content-Type"
AUTHORIZATION_HEADER = "Authorization"
CHALLENGE_HEADERS = {"WWW-Authenticate": "Bearer"}
_BEARER_PATTERN = re.compile(rf"(?i:bearer) +({NODE_TOKEN_REGEX})")


class NodeApiError(StrEnum):
    """节点接口的错误码，放在响应的 ``error`` 字段。"""

    TOKEN_INVALID = "token_invalid"  # noqa: S105 -- 错误码，不是口令
    REQUEST_INVALID = "request_invalid"
    REQUEST_TOO_LARGE = "request_too_large"
    CONTENT_TYPE_UNSUPPORTED = "content_type_unsupported"
    RATE_LIMITED = "rate_limited"


@dataclass(frozen=True, slots=True)
class NodeApiLimiters:
    """按来源计数的频控器，每个应用实例一份，只在内存里。"""

    register: WindowRateLimiter = field(default_factory=lambda: WindowRateLimiter(REGISTER_MAX_PER_HOUR))
    invalid_token: WindowRateLimiter = field(default_factory=lambda: WindowRateLimiter(INVALID_TOKEN_MAX_PER_HOUR))
    heartbeat: WindowRateLimiter = field(default_factory=lambda: WindowRateLimiter(HEARTBEAT_MAX_PER_SOURCE_PER_HOUR))
    """上报的总次数，不分令牌对不对。"""


class _RequestRefusedError(Exception):
    """正文在解析之前就被拒绝。"""

    def __init__(self, status_code: int, error: NodeApiError) -> None:
        super().__init__(error.value)
        self.status_code = status_code
        self.error = error


def _json(content: dict[str, Any], status_code: int = 200, headers: Mapping[str, str] | None = None) -> JSONResponse:
    return JSONResponse(content, status_code, {CACHE_CONTROL_HEADER: NO_STORE, **(headers or {})})


def _error(status_code: int, error: NodeApiError, headers: Mapping[str, str] | None = None) -> JSONResponse:
    return _json({"error": error.value}, status_code, headers)


def _rate_limited() -> JSONResponse:
    return _error(HTTP_TOO_MANY_REQUESTS, NodeApiError.RATE_LIMITED)


def _limiters(request: Request) -> NodeApiLimiters:
    return request.app.state.node_api_limiters


async def _read_json_body(request: Request) -> bytes:
    """读出正文，超过 ``NODE_REQUEST_MAX_BYTES`` 就停止读取。

    Raises:
        _RequestRefusedError: 类型不是 JSON，或正文太长。
    """
    media_type = request.headers.get(CONTENT_TYPE_HEADER, "").partition(MEDIA_TYPE_SEPARATOR)[0]
    if media_type.strip().lower() != JSON_MEDIA_TYPE:
        raise _RequestRefusedError(HTTP_UNSUPPORTED_MEDIA_TYPE, NodeApiError.CONTENT_TYPE_UNSUPPORTED)
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > NODE_REQUEST_MAX_BYTES:
            raise _RequestRefusedError(HTTP_CONTENT_TOO_LARGE, NodeApiError.REQUEST_TOO_LARGE)
    return bytes(body)


def _bearer_token(request: Request) -> str | None:
    """取出节点令牌；没有、多于一个或格式不对时返回 None。"""
    values = request.headers.getlist(AUTHORIZATION_HEADER)
    if len(values) != 1:
        return None
    match = _BEARER_PATTERN.fullmatch(values[0])
    return match.group(1) if match is not None else None


@router.post(NODE_REGISTER_PATH)
async def register_node(request: Request) -> JSONResponse:
    """用安装令牌换节点令牌。

    200 ``{"node_token"}``；令牌无效、过期、用过都是 403；正文太长 413、类型不对 415、格式不对 422；频控 429。

    Raises:
        DAOError: 读写库失败。
    """
    try:
        form = parse_node_request(RegisterForm, await _read_json_body(request))
    except _RequestRefusedError as e:
        return _error(e.status_code, e.error)
    except NodeRequestInvalidError:
        return _error(HTTP_UNPROCESSABLE_ENTITY, NodeApiError.REQUEST_INVALID)
    if not _limiters(request).register.try_acquire(client_key(request)):
        return _rate_limited()
    try:
        node_token = await get_context(request).node_enroll.register(form)
    except NodeTokenInvalidError:
        return _error(HTTP_FORBIDDEN, NodeApiError.TOKEN_INVALID)
    return _json({"node_token": node_token})


def _refuse_token(request: Request) -> JSONResponse:
    """令牌不对：同一来源次数太多后改回 429。

    只限制不对的令牌：同一出口地址后面可能有别人的服务器，不能因为有人乱发就拒绝它们。令牌有 256 位随机数，猜不中。
    """
    if not _limiters(request).invalid_token.try_acquire(client_key(request)):
        return _rate_limited()
    return _error(HTTP_UNAUTHORIZED, NodeApiError.TOKEN_INVALID, CHALLENGE_HEADERS)


@router.post(NODE_HEARTBEAT_PATH)
async def node_heartbeat(request: Request) -> JSONResponse:
    """记下节点上报的状态，返回推荐版本。

    200 ``{"protocol", "recommended"}``；令牌缺失、无效或已吊销都是 401，不区分；其余状态码同登记接口。

    Raises:
        DAOError: 读写库失败。
    """
    token = _bearer_token(request)
    if token is None:
        return _refuse_token(request)
    if not _limiters(request).heartbeat.try_acquire(client_key(request)):
        return _rate_limited()
    try:
        report = parse_node_request(NodeReport, await _read_json_body(request))
        recommendation = await get_context(request).heartbeats.handle(token, report)
    except _RequestRefusedError as e:
        return _error(e.status_code, e.error)
    except NodeRequestInvalidError:
        return _error(HTTP_UNPROCESSABLE_ENTITY, NodeApiError.REQUEST_INVALID)
    except NodeTokenInvalidError:
        return _refuse_token(request)
    except HeartbeatLimitedError:
        return _rate_limited()
    recommended = None
    if recommendation is not None:
        recommended = {"version": recommendation.version, "sequence": recommendation.sequence}
    return _json({"protocol": NODE_API_PROTOCOL, "recommended": recommended})
