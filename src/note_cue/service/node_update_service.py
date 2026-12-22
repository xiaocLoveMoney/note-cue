"""「系统更新」页：读更新程序写的状态文件，往请求目录里写请求。只管本机。

前台不直接指挥 root（硬约束 48）：能提的只有「检查」「同意安装某序号」「改更新方式」，装什么、怎么装由更新程序核对。
状态文件缺失、超长、格式不对都当作「更新程序没有在运行」，不抛异常。
"""

import asyncio
import json
import logging
import os
import secrets
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.requests import Request

from note_cue.clock import now_millis
from note_cue.config import Settings
from note_cue.consts.auth_consts import AuditAction, Permission
from note_cue.consts.node_update_consts import (
    FILE_PROTOCOL,
    MAX_HISTORY_ENTRIES,
    MAX_NOTES_LENGTH,
    MAX_NOTICE_DAYS,
    MAX_NOTICE_ENTRIES,
    MAX_SEQUENCE,
    MAX_STATUS_BYTES,
    MAX_TIMESTAMP_MILLIS,
    OPTIONAL_VERSION_REGEX,
    PENDING_REQUEST_MINUTES,
    REQUEST_FILE_NAME,
    REQUEST_TEMP_PREFIX,
    STATUS_FILE_NAME,
    STATUS_STALE_MINUTES,
    VERSION_REGEX,
    NoticeCode,
    RequestAction,
    RunningStep,
    UpdateErrorCode,
    UpdateOperation,
    UpdatePolicy,
    UpdateResult,
)
from note_cue.consts.time_consts import MILLIS_PER_MINUTE, MILLIS_PER_SECOND
from note_cue.dao.database import SessionFactory
from note_cue.manager.password_hasher import PasswordHasher
from note_cue.model.account_orm import AppUser
from note_cue.service.audit_service import AuditService
from note_cue.service.errors import ServiceError
from note_cue.service.totp_service import TotpService
from note_cue.service.user_admin_service import AdminActor, Reauth, ReauthFailedError, load_actor, verify_reauth

logger = logging.getLogger(__name__)

STALE_MILLIS = STATUS_STALE_MINUTES * MILLIS_PER_MINUTE
PENDING_MILLIS = PENDING_REQUEST_MINUTES * MILLIS_PER_MINUTE
TEMP_NAME_BYTES = 8
REQUEST_FILE_MODE = 0o600

VersionText = Annotated[str, Field(pattern=VERSION_REGEX)]
OptionalVersionText = Annotated[str, Field(pattern=OPTIONAL_VERSION_REGEX)]
Sequence = Annotated[int, Field(ge=0, le=MAX_SEQUENCE)]
Millis = Annotated[int, Field(ge=0, le=MAX_TIMESTAMP_MILLIS)]


class UpdateNotOfferedError(ServiceError):
    """同意的序号不是现在提供的那个（页面打开之后换了版本，或根本没有可装的版本）。"""


class UpdateRunningError(ServiceError):
    """正在更新，这时不接受「同意更新」。"""


class RequestPendingError(ServiceError):
    """上一个请求还没被更新程序取走。"""


class RequestWriteError(ServiceError):
    """请求文件写不进去。"""


class _StatusModel(BaseModel):
    """状态文件各部分的公共配置：类型从严，多出来的键一律拒绝。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class AvailableVersion(_StatusModel):
    """可以安装的版本。``notes`` 是不可信的纯文本，展示时转义。"""

    version: VersionText
    sequence: Annotated[int, Field(ge=1, le=MAX_SEQUENCE)]
    notes: Annotated[str, Field(max_length=MAX_NOTES_LENGTH)]
    is_security: bool
    created_at: Millis


class UpdateRecord(_StatusModel):
    """最近一次更新。"""

    version: OptionalVersionText
    sequence: Sequence
    result: UpdateResult
    error_code: UpdateErrorCode
    finished_at: Millis


class HistoryRecord(UpdateRecord):
    """历史记录的一条，更新或回滚。"""

    operation: UpdateOperation


class StatusNotice(_StatusModel):
    """更新程序给出的提示。"""

    code: NoticeCode
    version: OptionalVersionText
    days: Annotated[int, Field(ge=0, le=MAX_NOTICE_DAYS)]


class NodeStatus(_StatusModel):
    """``public/status.json`` 的内容。"""

    protocol: Annotated[int, Field(ge=FILE_PROTOCOL, le=FILE_PROTOCOL)]
    """不用 ``Literal[1]``：它会把 ``true`` 当成 1。"""
    checked_at: Millis
    version: OptionalVersionText
    sequence: Sequence
    update_policy: UpdatePolicy
    available: AvailableVersion | None
    is_blocked: bool
    running_step: RunningStep
    last_update: UpdateRecord | None
    notices: Annotated[list[StatusNotice], Field(max_length=MAX_NOTICE_ENTRIES)]
    history: Annotated[list[HistoryRecord], Field(max_length=MAX_HISTORY_ENTRIES)]


@dataclass(frozen=True, slots=True)
class NodeUpdateView:
    """「系统更新」页的数据。

    Attributes:
        status: 状态文件的内容；缺失或不合法时为 None。
        is_updater_running: 更新程序是否在正常工作：读得到状态，且最近更新过。
        has_pending_request: 是否有请求还没被取走。
    """

    status: NodeStatus | None
    is_updater_running: bool
    has_pending_request: bool

    @property
    def is_updating(self) -> bool:
        """是否正在更新。状态已经过期时不算，那多半是更新程序中途停了。"""
        return self.is_updater_running and self.status is not None and self.status.running_step != RunningStep.NONE


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate key")
    return result


def parse_status(raw: bytes) -> NodeStatus:
    """严格解析状态文件：键必须齐全、没有多余或重复，类型与范围都要对。

    Raises:
        ValueError: 超长，或格式不对（pydantic 的 ``ValidationError`` 是它的子类）。
    """
    if len(raw) > MAX_STATUS_BYTES:
        raise ValueError("status file too large")
    try:
        json.loads(raw, object_pairs_hook=_reject_duplicate_keys)
    except RecursionError as e:
        raise ValueError("status file nested too deeply") from e
    return NodeStatus.model_validate_json(raw)


def _load_status(path: Path) -> NodeStatus | None:
    """读状态文件；读不到或不合法时记一条日志并返回 None。"""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as file:
            if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                raise ValueError("status is not a regular file")
            return parse_status(file.read(MAX_STATUS_BYTES + 1))
    except FileNotFoundError:
        logger.info("node status file is missing")
    except (OSError, ValidationError) as e:
        logger.warning("node status file is unusable: %s", type(e).__name__)
    except ValueError as e:
        logger.warning("node status file is invalid: %s", e)
    return None


def _write_request(directory: Path, content: bytes) -> None:
    """先写临时文件再改名，更新程序不会读到写了一半的请求。

    Raises:
        OSError: 写不进去。
    """
    temporary = directory / f"{REQUEST_TEMP_PREFIX}{secrets.token_hex(TEMP_NAME_BYTES)}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    try:
        with os.fdopen(os.open(temporary, flags, REQUEST_FILE_MODE), "wb") as file:
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, directory / REQUEST_FILE_NAME)
    except OSError:
        temporary.unlink(missing_ok=True)
        raise


class NodeUpdateService:
    """本机的更新状态与请求（单例）。"""

    def __init__(
        self,
        session_factory: SessionFactory,
        settings: Settings,
        hasher: PasswordHasher,
        totp: TotpService,
        audit: AuditService,
    ) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            settings: 配置，取 ``node_status_dir`` 与 ``node_request_dir``。
            hasher: 口令哈希器（二次验证）。
            totp: TOTP 服务（二次验证）。
            audit: 审计服务。
        """
        self._session_factory = session_factory
        self._status_path = settings.node_status_dir / STATUS_FILE_NAME
        self._request_dir = settings.node_request_dir
        self._hasher = hasher
        self._totp = totp
        self._audit = audit
        self._request_lock = asyncio.Lock()
        """「看有没有待处理的请求」与「写请求」之间不能插进另一个请求。"""

    async def get_view(self, actor: AdminActor) -> NodeUpdateView:
        """页面数据。状态文件有任何问题都不抛异常。

        Raises:
            AdminForbiddenError: 没有 ``system.update``。
        """
        await self._load_actor(actor)
        return await self._read_view()

    async def request_check(self, actor: AdminActor) -> None:
        """请更新程序立即检查一次。已有请求在等时不再写：处理任何请求都会顺带检查。

        Raises:
            AdminForbiddenError: 没有 ``system.update``。
            RequestWriteError: 写不进去。
        """
        await self._load_actor(actor)
        async with self._request_lock:
            if not await asyncio.to_thread(self._is_request_pending):
                await self._write(RequestAction.CHECK)

    async def approve(self, actor: AdminActor, sequence: int, reauth: Reauth, request: Request | None = None) -> None:
        """同意安装 ``sequence`` 这一版；它必须就是状态文件里正提供的那个。

        Raises:
            AdminForbiddenError: 没有 ``system.update``。
            UpdateNotOfferedError: 序号不符，或现在没有可装的版本。
            UpdateRunningError: 正在更新。
            RequestPendingError: 上一个请求还没被取走。
            ReauthFailedError: 二次验证没通过。
            RequestWriteError: 写不进去。
        """
        actor_row = await self._load_actor(actor)
        view = await self._read_view()
        offered = view.status.available if view.status is not None else None
        if offered is None or offered.sequence != sequence:
            raise UpdateNotOfferedError(str(sequence))
        if view.is_updating:
            raise UpdateRunningError(str(sequence))
        detail = {"version": offered.version, "sequence": sequence}
        await self._submit(
            AuditAction.SYSTEM_UPDATE_APPROVE,
            actor_row,
            detail,
            reauth,
            request,
            RequestAction.APPROVE,
            sequence=sequence,
        )

    async def set_policy(
        self, actor: AdminActor, policy: UpdatePolicy, reauth: Reauth | None, request: Request | None = None
    ) -> None:
        """改更新方式。改成自动等于预先同意以后的每个版本，所以要二次验证；改成手动不用。

        Raises:
            AdminForbiddenError: 没有 ``system.update``。
            RequestPendingError: 上一个请求还没被取走。
            ReauthFailedError: 改成自动而二次验证没通过。
            RequestWriteError: 写不进去。
        """
        actor_row = await self._load_actor(actor)
        needed = None
        if policy == UpdatePolicy.AUTO:
            if reauth is None:
                raise ReauthFailedError("missing")
            needed = reauth
        detail = {"policy": policy.value}
        await self._submit(
            AuditAction.SYSTEM_UPDATE_POLICY,
            actor_row,
            detail,
            needed,
            request,
            RequestAction.SET_POLICY,
            policy=policy,
        )

    async def _load_actor(self, actor: AdminActor) -> AppUser:
        return await load_actor(self._session_factory, actor.id, Permission.SYSTEM_UPDATE)

    async def _read_view(self) -> NodeUpdateView:
        status, is_pending = await asyncio.to_thread(
            lambda: (_load_status(self._status_path), self._is_request_pending())
        )
        # 时钟被往回调过时 checked_at 会在将来，差得太多同样不可信
        is_running = status is not None and abs(now_millis() - status.checked_at) <= STALE_MILLIS
        return NodeUpdateView(status, is_running, is_pending)

    def _is_request_pending(self) -> bool:
        """是否有刚写下、还没被取走的请求。放了很久的不算，否则更新程序恢复之前谁也改不了主意。"""
        try:
            modified = os.lstat(self._request_dir / REQUEST_FILE_NAME).st_mtime
        except OSError:
            return False
        return abs(now_millis() - int(modified * MILLIS_PER_SECOND)) < PENDING_MILLIS

    async def _submit(
        self,
        audit_action: AuditAction,
        actor_row: AppUser,
        detail: dict[str, Any],
        reauth: Reauth | None,
        request: Request | None,
        action: RequestAction,
        *,
        sequence: int | None = None,
        policy: UpdatePolicy | None = None,
    ) -> None:
        """二次验证、写请求与审计。请求写不进去时审计一并回滚。"""
        async with self._request_lock:
            if await asyncio.to_thread(self._is_request_pending):
                raise RequestPendingError(action.value)
            if reauth is not None:
                await verify_reauth(self._hasher, self._totp, actor_row, reauth)
            async with self._session_factory() as session:
                await self._audit.record_in(session, audit_action, actor=actor_row, detail=detail, request=request)
                await self._write(action, sequence=sequence, policy=policy)
                await session.commit()

    async def _write(
        self, action: RequestAction, *, sequence: int | None = None, policy: UpdatePolicy | None = None
    ) -> None:
        document = {"protocol": FILE_PROTOCOL, "action": action, "sequence": sequence, "policy": policy}
        content = json.dumps(document).encode("utf-8")
        try:
            await asyncio.to_thread(_write_request, self._request_dir, content)
        except OSError as e:
            logger.error("cannot write node request, action=%s: %s", action.value, type(e).__name__)
            raise RequestWriteError(action.value) from e
