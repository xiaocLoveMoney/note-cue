"""账号数据：导出账号资料与服务器清单、自助注销。"""

from typing import Any

from starlette.requests import Request

from note_cue.clock import now_millis
from note_cue.consts.auth_consts import AuditAction
from note_cue.dao import user_dao
from note_cue.dao.database import SessionFactory
from note_cue.manager.password_hasher import PasswordHasher
from note_cue.service.account_ports import (
    AccountDataPort,
    DeleteRequest,
    DeleteResult,
    account_section,
    delete_own_account,
    verify_deletion,
)
from note_cue.service.audit_service import AuditActor, AuditService
from note_cue.service.totp_service import TotpService
from note_cue_hub.dao import node_dao
from note_cue_hub.model.orm import Node

EXPORT_FORMAT_VERSION = 1
"""导出 JSON 的格式版本，结构变了就加一。"""
EXPORT_NODE_FIELDS = (
    "public_id",
    "name",
    "arch",
    "version",
    "sequence",
    "highest_sequence",
    "update_policy",
    "is_healthy",
    "slots_used",
    "slots_total",
    "last_update_sequence",
    "last_update_result",
    "last_update_error",
    "last_update_at",
    "registered_at",
    "last_seen_at",
    "revoked_at",
    "gmt_create",
    "gmt_modified",
)
"""导出的服务器字段（白名单）：不含令牌摘要与内部 id。"""


def _node_section(node: Node) -> dict[str, Any]:
    return {name: getattr(node, name) for name in EXPORT_NODE_FIELDS}


class HubAccountDataService(AccountDataPort):
    """管理后台的账号数据服务（单例）。"""

    def __init__(
        self, session_factory: SessionFactory, hasher: PasswordHasher, audit: AuditService, totp: TotpService
    ) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            hasher: 口令哈希器（注销要校验当前口令）。
            audit: 审计服务。
            totp: 二步验证服务（开了的账号注销时要验证码）。
        """
        self._session_factory = session_factory
        self._hasher = hasher
        self._audit = audit
        self._totp = totp

    async def export(self, actor: AuditActor, request: Request | None = None) -> dict[str, Any]:
        """导出该用户的账号资料与服务器清单，并写审计 ``account.export``。

        Args:
            actor: 当前用户（只导出他自己的数据）。
            request: 用来取来源 IP 写审计。

        Returns:
            ``{format_version, exported_at, account, servers}``，不含任何密钥与摘要。

        Raises:
            DAOError: 读写库失败。
        """
        async with self._session_factory() as session:
            user = await user_dao.get_user(session, actor.id)
            nodes = await node_dao.list_for_user(session, actor.id)
            await self._audit.record_in(session, AuditAction.ACCOUNT_EXPORT, actor=actor, request=request)
            await session.commit()
        return {
            "format_version": EXPORT_FORMAT_VERSION,
            "exported_at": now_millis(),
            "account": account_section(user) if user is not None else {},
            "servers": [_node_section(node) for node in nodes],
        }

    async def delete_account(
        self, actor: AuditActor, form: DeleteRequest, request: Request | None = None
    ) -> DeleteResult:
        """自助注销：校验通过后删除账号，名下的服务器登记一并删除。

        Raises:
            DAOError: 读写库失败。
        """
        refused = await verify_deletion(self._session_factory, self._hasher, self._totp, actor.id, form)
        if refused is not None:
            return refused
        return await delete_own_account(self._session_factory, self._audit, actor, request)
