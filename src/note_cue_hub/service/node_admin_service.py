"""管理端对服务器的操作：吊销登记。用户管理自己的服务器在 ``node_service``。"""

import logging

from starlette.requests import Request

from note_cue.clock import now_millis
from note_cue.consts.auth_consts import Role, outranks
from note_cue.dao import user_dao
from note_cue.dao.database import SessionFactory
from note_cue.manager.password_hasher import PasswordHasher
from note_cue.model.account_orm import AppUser
from note_cue.service.audit_service import AuditService
from note_cue.service.totp_service import TotpService
from note_cue.service.user_admin_service import (
    AdminActor,
    AdminForbiddenError,
    AdminStateConflictError,
    AdminTargetNotFoundError,
    Reauth,
    verify_reauth,
)
from note_cue_hub.api.hub_security import load_hub_actor
from note_cue_hub.consts.auth_consts import HubAuditAction, HubPermission, has_hub_permission
from note_cue_hub.dao import node_dao

logger = logging.getLogger(__name__)


def may_revoke(actor: AppUser, owner: AppUser) -> bool:
    """能不能吊销这位主人的服务器：有权限点，且是自己的，或等级严格高于主人。"""
    if not has_hub_permission(Role(actor.role), HubPermission.NODE_REVOKE):
        return False
    return actor.id == owner.id or outranks(Role(actor.role), Role(owner.role))


class NodeAdminService:
    """管理端的服务器操作（单例）。"""

    def __init__(
        self,
        session_factory: SessionFactory,
        audit: AuditService,
        hasher: PasswordHasher,
        totp: TotpService,
    ) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            audit: 审计服务。
            hasher: 口令哈希器（二次验证）。
            totp: 二步验证服务（二次验证）。
        """
        self._session_factory = session_factory
        self._audit = audit
        self._hasher = hasher
        self._totp = totp

    async def can_revoke(self, actor: AdminActor, owner: AppUser) -> bool:
        """详情页要不要显示吊销按钮；执行时会重新校验。"""
        async with self._session_factory() as session:
            actor_row = await user_dao.get_user(session, actor.id)
        return actor_row is not None and may_revoke(actor_row, owner)

    async def revoke(self, actor: AdminActor, public_id: str, reauth: Reauth, request: Request | None = None) -> None:
        """吊销一台服务器：撤下它的令牌，没用过的安装码一并作废。服务器上现有的版本继续运行。

        Args:
            actor: 操作者。
            public_id: 服务器的公开标识。
            reauth: 操作者的二次验证。
            request: 用来取操作者的来源地址，写进审计。

        Raises:
            AdminForbiddenError: 没有 ``node.revoke``，或主人的等级不低于操作者。
            ReauthFailedError: 二次验证没通过。
            AdminTargetNotFoundError: 服务器不存在。
            AdminStateConflictError: 已经吊销过。
        """
        action = HubAuditAction.NODE_REVOKE
        actor_row = await load_hub_actor(self._session_factory, actor.id, HubPermission.NODE_REVOKE)
        await verify_reauth(self._hasher, self._totp, actor_row, reauth)
        async with self._session_factory() as session:
            node = await node_dao.get_by_public_id(session, public_id)
            owner = await user_dao.get_user(session, node.user_id) if node is not None else None
            if node is None or owner is None:
                raise AdminTargetNotFoundError(public_id)
            if not may_revoke(actor_row, owner):
                raise AdminForbiddenError("rank")
            if not await node_dao.revoke_node(session, node.id, now_millis()):
                raise AdminStateConflictError(action.value)
            await self._audit.record_in(
                session,
                action,
                actor=actor_row,
                target_user_id=owner.id,
                detail={"node": public_id},
                request=request,
            )
            await session.commit()
        logger.info("node revoked by admin: actor=%s node_id=%s", actor_row.id, node.id)
