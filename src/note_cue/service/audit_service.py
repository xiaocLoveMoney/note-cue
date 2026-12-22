"""审计日志：记录账号与管理动作。

``detail`` 只放非敏感的结构化信息；任何明文口令、令牌、密钥都不进审计。登录失败只记脱敏后的登录标识。
"""

import logging
from collections.abc import Callable
from enum import StrEnum
from typing import Any, Protocol

from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request

from note_cue.clock import now_millis
from note_cue.consts.auth_consts import (
    EMAIL_MASK,
    IDENTIFIER_EMAIL_MARKER,
    MAX_AUDIT_NAME_LENGTH,
    MAX_CLIENT_IP_LENGTH,
)
from note_cue.dao import audit_dao, user_dao
from note_cue.dao.audit_dao import AuditQuery
from note_cue.dao.database import SessionFactory
from note_cue.model.account_orm import AuditLog

logger = logging.getLogger(__name__)

VISIBLE_PREFIX_LENGTH = 1
"""脱敏时保留的开头字符数。"""


class AuditActor(Protocol):
    """操作者：``api.security.CurrentUser`` 满足这个协议。"""

    @property
    def id(self) -> int:
        """用户 id。"""
        ...

    @property
    def username(self) -> str:
        """用户名。"""
        ...


def mask_identifier(identifier: str) -> str:
    """脱敏登录标识：邮箱 ``a***@example.com``，用户名 ``a***``。"""
    text = identifier.strip().lower()
    local, marker, domain = text.partition(IDENTIFIER_EMAIL_MARKER)
    masked = local[:VISIBLE_PREFIX_LENGTH] + EMAIL_MASK
    return f"{masked}{marker}{domain}"[:MAX_AUDIT_NAME_LENGTH]


class AuditService:
    """审计服务（单例）。"""

    def __init__(self, session_factory: SessionFactory, ip_resolver: Callable[[Request], str]) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            ip_resolver: 取客户端 IP 的函数，传 ``api.security.client_ip``（第三期在那里接可信代理）。
        """
        self._session_factory = session_factory
        self._ip_resolver = ip_resolver

    async def record(
        self,
        action: StrEnum,
        *,
        actor: AuditActor | None = None,
        target_user_id: int | None = None,
        detail: dict[str, Any] | None = None,
        request: Request | None = None,
    ) -> None:
        """在独立事务里写一条审计记录（不伴随业务写操作时用，如登录失败）。

        Args:
            action: 动作：前台与共享服务用 ``AuditAction``，管理后台另有自己的枚举；入库的是字符串值。
            actor: 操作者；未登录的动作（登录失败、注册）为 None。
            target_user_id: 被操作的用户。
            detail: 非敏感的结构化信息。
            request: 用来取来源 IP。
        """
        async with self._session_factory() as session:
            await self.record_in(
                session, action, actor=actor, target_user_id=target_user_id, detail=detail, request=request
            )
            await session.commit()

    async def record_in(
        self,
        session: AsyncSession,
        action: StrEnum,
        *,
        actor: AuditActor | None = None,
        target_user_id: int | None = None,
        detail: dict[str, Any] | None = None,
        request: Request | None = None,
    ) -> None:
        """在调用方的事务里写一条审计记录，由调用方与业务写操作一起提交。参数同 ``record``。"""
        target_name = ""
        if target_user_id is not None:
            target = await user_dao.get_user(session, target_user_id)
            target_name = target.username if target is not None else ""
        log = AuditLog(
            actor_id=actor.id if actor is not None else None,
            actor_name=actor.username[:MAX_AUDIT_NAME_LENGTH] if actor is not None else "",
            action=action.value,
            target_user_id=target_user_id,
            target_name=target_name,
            detail=dict(detail or {}),
            client_ip=self._ip_resolver(request)[:MAX_CLIENT_IP_LENGTH] if request is not None else "",
            gmt_create=now_millis(),
        )
        await audit_dao.insert_log(session, log)

    async def list_page(self, query: AuditQuery) -> tuple[list[AuditLog], int]:
        """按条件分页查询审计日志，新的在前。返回（本页记录, 总条数）。"""
        async with self._session_factory() as session:
            return await audit_dao.list_page(session, query)

    async def list_for_target(self, target_user_id: int, limit: int) -> list[AuditLog]:
        """某个用户作为操作目标的最近记录（用户详情页用）。"""
        async with self._session_factory() as session:
            return await audit_dao.list_for_target(session, target_user_id, limit)
