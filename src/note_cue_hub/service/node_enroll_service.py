"""节点登记：发放一次性安装令牌，用它换长期的节点令牌。

两种令牌的明文只在返回值里出现一次，库里存摘要，日志与审计都不记。轮换就是重新走一遍这两步：
新令牌登记成功的那一刻旧的才失效，中途放弃不影响现有的令牌。
"""

import logging
from dataclasses import dataclass, field
from typing import Protocol

from starlette.requests import Request

from note_cue.clock import now_millis
from note_cue.consts.time_consts import MILLIS_PER_MINUTE
from note_cue.dao.database import SessionFactory
from note_cue.manager.password_hasher import new_token, token_digest
from note_cue.service.audit_service import AuditService
from note_cue_hub.consts.auth_consts import HubAuditAction
from note_cue_hub.consts.node_consts import INSTALL_TOKEN_TTL_MINUTES, NODE_TOKEN_BYTES
from note_cue_hub.dao import node_dao, node_token_dao
from note_cue_hub.model.node_schemas import RegisterForm
from note_cue_hub.model.orm import NodeInstallToken
from note_cue_hub.service.node_errors import InstallCommandLimitedError, NodeNotFoundError, NodeTokenInvalidError

logger = logging.getLogger(__name__)


class RateLimiter(Protocol):
    """按键计数的频控器：``api.security.WindowRateLimiter`` 满足这个协议。"""

    def try_acquire(self, key: str) -> bool:
        """计一次；已用满时返回 False。"""
        ...


@dataclass(frozen=True, slots=True)
class InstallToken:
    """刚生成的安装令牌。"""

    plain: str = field(repr=False)
    """安装码明文，只有这一次机会拿到。"""
    expires_at: int
    """过期时间，毫秒时间戳。"""


class NodeEnrollService:
    """节点登记服务（单例）。"""

    def __init__(self, session_factory: SessionFactory, audit: AuditService, issue_limiter: RateLimiter) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            audit: 审计服务。
            issue_limiter: 生成安装命令的频控，按用户计数。
        """
        self._session_factory = session_factory
        self._audit = audit
        self._issue_limiter = issue_limiter

    async def issue_token(self, user_id: int, public_id: str, request: Request | None = None) -> InstallToken:
        """给自己的某个节点生成安装令牌，以前没用过的作废，并写审计 ``node.command_issue``。

        现有的节点令牌不受影响，直到新的安装令牌被用掉。

        Args:
            user_id: 当前登录用户。
            public_id: 节点的公开标识。
            request: 用户在网页上发起的请求，用来取来源 IP 写审计。

        Raises:
            NodeNotFoundError: 节点不存在，或属于别人。
            InstallCommandLimitedError: 这个用户生成得太频繁。
            DAOError: 读写库失败。
        """
        now = now_millis()
        async with self._session_factory() as session:
            user = await node_token_dao.lock_user(session, user_id)
            node = await node_dao.get_for_user(session, user_id, public_id)
            if user is None or node is None:
                raise NodeNotFoundError("node not found")
            if not self._issue_limiter.try_acquire(str(user_id)):
                raise InstallCommandLimitedError("too many install commands")
            plain = new_token(NODE_TOKEN_BYTES)
            expires_at = now + INSTALL_TOKEN_TTL_MINUTES * MILLIS_PER_MINUTE
            token = NodeInstallToken(
                node_id=node.id, token_hash=token_digest(plain), expires_at=expires_at, gmt_create=now
            )
            await node_token_dao.replace_install_token(session, token)
            await self._audit.record_in(
                session,
                HubAuditAction.NODE_COMMAND_ISSUE,
                actor=user,
                target_user_id=user_id,
                detail={"node": public_id},
                request=request,
            )
            await session.commit()
        logger.info("install token issued, node=%s", public_id)
        return InstallToken(plain, expires_at)

    async def register(self, form: RegisterForm) -> str:
        """用安装令牌换节点令牌。消耗安装令牌、写入新令牌与审计在同一个事务里，失败时什么都不变。

        审计不传 ``request``，因此不记来源地址。

        Args:
            form: 已校验的登记请求。

        Returns:
            节点令牌明文，只有这一次机会拿到。

        Raises:
            NodeTokenInvalidError: 安装令牌不存在、过期、用过，或主人不是启用状态。
            DAOError: 读写库失败。
        """
        now = now_millis()
        digest = token_digest(form.token)
        plain = new_token(NODE_TOKEN_BYTES)
        async with self._session_factory() as session:
            node = await node_token_dao.find_install_node(session, digest)
            # 先锁用户再动令牌：与禁用用户的事务互斥，禁用之后不会再冒出有效的节点令牌
            if node is None or await node_token_dao.lock_user(session, node.user_id) is None:
                raise NodeTokenInvalidError("install token rejected")
            node_id = await node_token_dao.consume_install_token(session, digest, now)
            if node_id is None:
                raise NodeTokenInvalidError("install token rejected")
            await node_token_dao.set_node_token(
                session, node_id, token_hash=token_digest(plain), arch=form.arch.value, now=now
            )
            await self._audit.record_in(
                session,
                HubAuditAction.NODE_REGISTER,
                target_user_id=node.user_id,
                detail={"node": node.public_id, "arch": form.arch.value},
            )
            await session.commit()
        logger.info("node registered, node=%s", node.public_id)
        return plain
