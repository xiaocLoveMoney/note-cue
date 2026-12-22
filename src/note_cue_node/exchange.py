"""与事务前台交换文件：写状态、读请求。

前台容器只能写请求目录。目录里的内容一律当作不可信输入：以 root 读取时不跟随链接、不等待管道、限长、从严解析，
并且无论合不合法都删除，否则 systemd 的路径单元会反复触发。
"""

import logging
import os
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from note_cue_node.consts import (
    FILE_PROTOCOL,
    MAX_REQUEST_BYTES,
    MAX_STATUS_BYTES,
    MILLIS_PER_DAY,
    PUBLIC_FILE_MODE,
    WITHHELD_NOTICE_DAYS,
    HubStatus,
    NoticeCode,
    RequestAction,
    RunningStep,
    UpdatePolicy,
)
from note_cue_node.files import (
    dump_json,
    parse_object,
    read_descriptor,
    require_enum,
    require_int,
    write_atomic,
)
from note_cue_node.state import NodeState, UpdateRecord
from note_cue_release.consts import MAX_SEQUENCE

STATUS_FILE_NAME = "status.json"
REQUEST_FILE_NAME = "request.json"
_REQUEST_KEYS = ("protocol", "action", "sequence", "policy")
_DISCARDED_PREFIX = ".discarded-"
_DISCARDED_NAME_BYTES = 8
_MAX_DISCARDED_ENTRIES = 20_000
"""清理同名目录时最多处理这么多项，剩下的不管：它们占的是容器自己就能占的空间。"""
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW

_logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class NodeRequest:
    """前台发来的一个请求。"""

    action: RequestAction
    sequence: int | None = None
    policy: UpdatePolicy | None = None


def take_request(directory: Path) -> NodeRequest | None:
    """取走请求文件：读取、删除、解析。

    请求来自前台容器，出任何问题都只记日志，不影响随后的上报与更新。

    Args:
        directory: 请求目录。

    Returns:
        合法的请求；没有请求或请求不合法时返回空值。
    """
    try:
        directory_descriptor = os.open(directory, _DIRECTORY_FLAGS)
    except OSError as error:
        _logger.warning("打不开请求目录：%s", type(error).__name__)
        return None
    try:
        raw = _read_and_remove(directory_descriptor)
        return None if raw is None else _parse_request(raw)
    except OSError as error:
        _logger.warning("请求文件处理不了（%s），已忽略", type(error).__name__)
        return None
    except ValueError:
        _logger.warning("请求文件不合法，已删除")
        return None
    finally:
        os.close(directory_descriptor)


def _read_and_remove(directory_descriptor: int) -> bytes | None:
    """先删再读：读的时候前台又写了新请求，不会被误删。"""
    try:
        descriptor = os.open(
            REQUEST_FILE_NAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_descriptor
        )
    except FileNotFoundError:
        return None
    except OSError as error:
        # 符号链接、套接字等
        _logger.warning("请求文件打不开（%s）", type(error).__name__)
        _remove_request(directory_descriptor)
        return None
    try:
        _remove_request(directory_descriptor)
        return read_descriptor(descriptor, MAX_REQUEST_BYTES)
    finally:
        os.close(descriptor)


def _remove_request(directory_descriptor: int) -> None:
    try:
        os.unlink(REQUEST_FILE_NAME, dir_fd=directory_descriptor)
    except FileNotFoundError:
        return
    except OSError:
        # 有人建了同名目录。先改名：清理不完时，路径单元也不会因为它反复触发
        _discard_tree(directory_descriptor, _move_aside(REQUEST_FILE_NAME, directory_descriptor, directory_descriptor))


def _move_aside(name: str, source_descriptor: int, directory_descriptor: int) -> str:
    """把一项改成随机名，放到请求目录这一层，返回新名字。"""
    discarded = f"{_DISCARDED_PREFIX}{secrets.token_hex(_DISCARDED_NAME_BYTES)}"
    os.rename(name, discarded, src_dir_fd=source_descriptor, dst_dir_fd=directory_descriptor)
    return discarded


def _discard_tree(directory_descriptor: int, root: str) -> None:
    """清理容器建的目录树。

    不能用 ``shutil.rmtree``：Python 3.12 以前它是递归的，嵌套几千层就抛 ``RecursionError``。
    这里把每个子目录先移到请求目录这一层再处理，层数再多也不递归，同时只打开一个目录；不跟随符号链接。

    Raises:
        OSError: 容器同时在改动，或读写失败；没清理完的留着。
    """
    pending = [root]
    budget = _MAX_DISCARDED_ENTRIES
    while pending:
        name = pending.pop()
        descriptor = os.open(name, _DIRECTORY_FLAGS, dir_fd=directory_descriptor)
        try:
            with os.scandir(descriptor) as entries:
                for entry in entries:
                    budget -= 1
                    if budget < 0:
                        _logger.warning("请求目录里的内容太多，没有全部清理")
                        return
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(_move_aside(entry.name, descriptor, directory_descriptor))
                    else:
                        os.unlink(entry.name, dir_fd=descriptor)
        finally:
            os.close(descriptor)
        os.rmdir(name, dir_fd=directory_descriptor)


def _parse_request(raw: bytes) -> NodeRequest:
    fields = parse_object(raw, _REQUEST_KEYS)
    if type(fields["protocol"]) is not int or fields["protocol"] != FILE_PROTOCOL:
        raise ValueError("协议版本不支持")
    action = require_enum(fields["action"], RequestAction)
    sequence, policy = fields["sequence"], fields["policy"]
    if action is RequestAction.APPROVE and policy is None:
        return NodeRequest(action, sequence=require_int(sequence, MAX_SEQUENCE))
    if action is RequestAction.SET_POLICY and sequence is None:
        return NodeRequest(action, policy=require_enum(policy, UpdatePolicy))
    if action is RequestAction.CHECK and sequence is None and policy is None:
        return NodeRequest(action)
    raise ValueError("请求的参数与动作不符")


def build_notices(state: NodeState, now: int) -> list[dict[str, Any]]:
    """算出要在「系统更新」页显示的提示。

    Args:
        state: 当前状态。
        now: 当前毫秒时间戳。

    Returns:
        提示列表，每条含 ``code``、``version``、``days``。
    """
    notices = []
    latest = state.latest
    offered_sequence = state.available.sequence if state.available is not None else 0
    if latest is not None and latest.sequence > max(state.highest_sequence, offered_sequence):
        days = (now - latest.created_at) // MILLIS_PER_DAY
        if days >= WITHHELD_NOTICE_DAYS:
            notices.append(_notice(NoticeCode.WITHHELD, latest.version, days))
    if state.latest_succeeded_at > 0:
        days = (now - state.latest_succeeded_at) // MILLIS_PER_DAY
        if days >= WITHHELD_NOTICE_DAYS:
            notices.append(_notice(NoticeCode.RELEASE_UNREACHABLE, "", days))
    if state.hub_status is HubStatus.REJECTED:
        notices.append(_notice(NoticeCode.HUB_REJECTED, "", 0))
    return notices


def write_status(directory: Path, state: NodeState, running_step: RunningStep, now: int) -> None:
    """写出供前台读取的状态，不含令牌与管理后台地址。

    Args:
        directory: 状态目录。
        state: 当前状态。
        running_step: 正在进行的步骤，没有时为空。
        now: 当前毫秒时间戳。

    Raises:
        OSError: 写不进去。
    """
    available = state.available
    last_update = state.last_update
    document = {
        "protocol": FILE_PROTOCOL,
        "checked_at": now,
        "version": state.current_version,
        "sequence": state.current_sequence,
        "update_policy": state.update_policy,
        "available": None
        if available is None
        else {
            "version": available.version,
            "sequence": available.sequence,
            "notes": available.notes,
            "is_security": available.is_security,
            "created_at": available.created_at,
        },
        "is_blocked": available is not None and available.sequence == state.blocked_sequence,
        "running_step": running_step,
        "last_update": None if last_update is None else _record_document(last_update),
        "notices": build_notices(state, now),
        "history": [{"operation": record.operation, **_record_document(record)} for record in state.history],
    }
    content = dump_json(document)
    if len(content) > MAX_STATUS_BYTES:
        content = dump_json({**document, "history": []})
    write_atomic(directory / STATUS_FILE_NAME, content, PUBLIC_FILE_MODE)


def _notice(code: NoticeCode, version: str, days: int) -> dict[str, Any]:
    return {"code": code, "version": version, "days": days}


def _record_document(record: UpdateRecord) -> dict[str, Any]:
    return {
        "version": record.version,
        "sequence": record.sequence,
        "result": record.result,
        "error_code": record.error_code,
        "finished_at": record.finished_at,
    }
