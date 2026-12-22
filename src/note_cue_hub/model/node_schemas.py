"""节点接口的请求结构。全部字段必填、不做类型转换，未知字段与重复字段一律拒绝。

内容来自用户自己的服务器，不可信。解析失败只抛 ``NodeRequestInvalidError``，不带原始内容：正文里可能有安装令牌。
"""

import json
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from note_cue.clock import MAX_LOCAL_MILLIS
from note_cue_hub.consts.node_consts import (
    MAX_REPORTED_SLOTS,
    NODE_API_PROTOCOL,
    NODE_REPORT_VERSION_REGEX,
    NODE_TOKEN_REGEX,
    NodeArch,
    UpdateErrorCode,
    UpdatePolicy,
    UpdateResult,
)
from note_cue_hub.consts.release_consts import RELEASE_VERSION_LENGTH
from note_cue_release.consts import MAX_SEQUENCE

NO_ERROR_CODE = ""


class NodeRequestInvalidError(Exception):
    """请求正文不是合法的 JSON，或不符合结构。"""


class _DuplicateKeyError(ValueError):
    """JSON 对象里有重复的键。"""


Sequence = Annotated[int, Field(ge=0, le=MAX_SEQUENCE)]
SlotCount = Annotated[int, Field(ge=0, le=MAX_REPORTED_SLOTS)]


class _NodeRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, hide_input_in_errors=True)


class RegisterForm(_NodeRequest):
    """登记请求。"""

    token: str = Field(pattern=f"^{NODE_TOKEN_REGEX}$", repr=False)
    """安装令牌明文。"""
    arch: NodeArch


class LastUpdateReport(_NodeRequest):
    """节点最近一次更新。"""

    sequence: Sequence
    result: UpdateResult
    error_code: UpdateErrorCode | Annotated[str, Field(max_length=len(NO_ERROR_CODE))]
    """没有错误时为空串。"""
    finished_at: int = Field(ge=0, le=MAX_LOCAL_MILLIS)
    """结束时间，毫秒时间戳，取自节点自己的时钟。"""


class NodeReport(_NodeRequest):
    """节点上报的状态。"""

    protocol: int = Field(ge=NODE_API_PROTOCOL, le=NODE_API_PROTOCOL)
    arch: NodeArch
    version: str = Field(max_length=RELEASE_VERSION_LENGTH, pattern=f"^({NODE_REPORT_VERSION_REGEX})?$")
    """空串表示还没装好。"""
    sequence: Sequence
    highest_sequence: Sequence
    update_policy: UpdatePolicy
    is_healthy: bool
    slots_total: SlotCount | None
    slots_used: SlotCount | None
    last_update: LastUpdateReport | None


def _reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise _DuplicateKeyError("duplicate key")
    return fields


def parse_node_request[T: _NodeRequest](model: type[T], raw: bytes) -> T:
    """按结构解析请求正文；调用方先限制长度。

    Args:
        model: ``RegisterForm`` 或 ``NodeReport``。
        raw: 请求正文。

    Raises:
        NodeRequestInvalidError: 不是合法 JSON、有重复字段，或不符合结构。
    """
    try:
        # pydantic 先解析：它限制嵌套深度，通过之后再用标准库查重复键不会撑爆调用栈
        parsed = model.model_validate_json(raw)
        json.loads(raw, object_pairs_hook=_reject_duplicates)
    except (ValidationError, ValueError):
        # 不保留原异常：它可能带着正文里的令牌
        raise NodeRequestInvalidError(model.__name__) from None
    return parsed
