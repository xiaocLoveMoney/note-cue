"""版本与灰度测试共用的构造函数。纯函数的测试直接用内存里的对象，不进数据库。"""

import secrets
from typing import Any

from note_cue.consts.time_consts import MILLIS_PER_HOUR, MILLIS_PER_MINUTE
from note_cue_hub.consts.node_consts import NODE_PUBLIC_ID_LENGTH, UpdatePolicy, UpdateResult
from note_cue_hub.consts.release_consts import SHA256_HEX_LENGTH, ReleaseState
from note_cue_hub.model.orm import Node, Release

NOW = 1_800_000_000_000
MINUTE = MILLIS_PER_MINUTE
HOUR = MILLIS_PER_HOUR
OWNER_ID = 1


def make_release(sequence: int, state: ReleaseState = ReleaseState.COMPLETED, **values: Any) -> Release:
    """一个版本；``version`` 由序号得出。"""
    defaults: dict[str, Any] = {
        "version": f"v0.{sequence}.0",
        "min_sequence": 0,
        "security_sequence": 0,
        "install_sha256": "c" * SHA256_HEX_LENGTH,
        "notes": "",
        "created_at": NOW,
        "pause_reason": "",
        "gmt_create": NOW,
        "gmt_modified": NOW,
    }
    return Release(sequence=sequence, state=state.value, **{**defaults, **values})


def node_values(sequence: int, *, auto: bool = True, **values: Any) -> dict[str, Any]:
    """一台装好了 ``sequence`` 版本、刚上报过的服务器的列值。"""
    defaults: dict[str, Any] = {
        "version": f"v0.{sequence}.0",
        "sequence": sequence,
        "highest_sequence": sequence,
        "update_policy": UpdatePolicy.AUTO.value if auto else UpdatePolicy.MANUAL.value,
        "is_healthy": True,
        "last_seen_at": NOW,
        "last_update_result": "",
        "last_update_error": "",
    }
    return {**defaults, **values}


def memory_node(node_id: int, sequence: int, *, user_id: int = OWNER_ID, auto: bool = True, **values: Any) -> Node:
    """不进数据库的服务器。"""
    defaults = {"public_id": f"{node_id:0{NODE_PUBLIC_ID_LENGTH}x}", "token_hash": secrets.token_hex()}
    return Node(id=node_id, user_id=user_id, **{**defaults, **node_values(sequence, auto=auto, **values)})


def reported(sequence: int, result: UpdateResult, at: int) -> dict[str, Any]:
    """「最近一次更新」的几列。"""
    return {"last_update_sequence": sequence, "last_update_result": result.value, "last_update_at": at}


def offered(sequence: int, at: int) -> dict[str, Any]:
    """「最近一次推荐」的两列。"""
    return {"offered_sequence": sequence, "offered_at": at}
