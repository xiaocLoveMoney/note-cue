"""邀请码：生成、吊销、列表。明文只在生成时显示一次，库里只存摘要（``token_digest``）。

staff 只能看到、吊销自己建的邀请码；admin 与 owner 看到全部。注册出的账号一律是 ``user``，角色只能在注册之后
由 admin / owner 提升。注册时消耗邀请码用 ``invite_dao.consume``（A 负责，带条件的 UPDATE，并发安全）。
"""

import logging
from dataclasses import dataclass
from enum import StrEnum

from starlette.requests import Request

from note_cue.clock import now_millis
from note_cue.consts.auth_consts import (
    INVITE_CODE_BYTES,
    MAX_INVITE_DAYS,
    MAX_INVITE_NOTE_LENGTH,
    MAX_INVITE_USES,
    MAX_USABLE_INVITES_PER_CREATOR,
    AuditAction,
    Permission,
    Role,
    outranks,
)
from note_cue.consts.time_consts import MILLIS_PER_DAY
from note_cue.dao import invite_dao, user_dao
from note_cue.dao.database import SessionFactory
from note_cue.manager.password_hasher import new_token, token_digest
from note_cue.model.account_orm import AppUser, InviteCode
from note_cue.service.audit_service import AuditService
from note_cue.service.errors import InvalidInputError, ServiceError
from note_cue.service.user_admin_service import AdminActor, AdminPage, AdminTargetNotFoundError, load_actor

logger = logging.getLogger(__name__)

MIN_INVITE_USES = 1
MIN_INVITE_DAYS = 1


class InviteLimitError(ServiceError):
    """操作者手里的可用邀请码已达上限。"""


class InviteState(StrEnum):
    """邀请码当前是否可用（页面显示用，由字段推算，不入库）。"""

    ACTIVE = "active"
    USED_UP = "used_up"
    EXPIRED = "expired"
    REVOKED = "revoked"


@dataclass(frozen=True, slots=True)
class InviteRow:
    """邀请码列表的一行；不含摘要。"""

    id: int
    note: str
    max_uses: int
    used_count: int
    expires_at: int | None
    state: InviteState
    creator_name: str
    gmt_create: int


@dataclass(frozen=True, slots=True)
class CreatedInvite:
    """刚生成的邀请码：``code`` 是明文，只在这次响应里显示。"""

    code: str
    row: InviteRow


def invite_state(invite: InviteCode, now: int) -> InviteState:
    """推算邀请码的状态：吊销优先，其次用完，再次过期。"""
    if invite.is_revoked:
        return InviteState.REVOKED
    if invite.used_count >= invite.max_uses:
        return InviteState.USED_UP
    if invite.expires_at is not None and invite.expires_at <= now:
        return InviteState.EXPIRED
    return InviteState.ACTIVE


def _scope_owner(actor: AppUser) -> int | None:
    """staff 只能管自己建的邀请码（返回自己的 id）；admin 及以上不限（None）。"""
    return None if outranks(Role(actor.role), Role.STAFF) else actor.id


class InviteService:
    """邀请码服务（单例）。"""

    def __init__(self, session_factory: SessionFactory, audit: AuditService) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            audit: 审计服务。
        """
        self._session_factory = session_factory
        self._audit = audit

    async def create(
        self,
        actor: AdminActor,
        *,
        max_uses: int,
        valid_days: int,
        note: str,
        request: Request | None = None,
    ) -> CreatedInvite:
        """生成邀请码。

        Args:
            actor: 操作者。
            max_uses: 可用次数，1 到 ``MAX_INVITE_USES``。
            valid_days: 有效天数，1 到 ``MAX_INVITE_DAYS``。
            note: 备注（给谁的），最长 ``MAX_INVITE_NOTE_LENGTH``。

        Returns:
            明文与列表行；明文只在这里出现一次，库里与审计里都没有。

        Raises:
            AdminForbiddenError: 没有 ``invite.manage``。
            InvalidInputError: 次数、天数或备注超出范围。
            InviteLimitError: 该操作者手里的可用邀请码已达 ``MAX_USABLE_INVITES_PER_CREATOR``。
        """
        clean_note = note.strip()
        is_valid = (
            MIN_INVITE_USES <= max_uses <= MAX_INVITE_USES
            and MIN_INVITE_DAYS <= valid_days <= MAX_INVITE_DAYS
            and len(clean_note) <= MAX_INVITE_NOTE_LENGTH
        )
        if not is_valid:
            raise InvalidInputError("invite parameters out of range")
        actor_row = await load_actor(self._session_factory, actor.id, Permission.INVITE_MANAGE)
        plain = new_token(INVITE_CODE_BYTES)
        now = now_millis()
        invite = InviteCode(
            code_hash=token_digest(plain),
            note=clean_note,
            max_uses=max_uses,
            used_count=0,
            expires_at=now + valid_days * MILLIS_PER_DAY,
            is_revoked=False,
            created_by=actor_row.id,
            gmt_create=now,
            gmt_modified=now,
        )
        async with self._session_factory() as session:
            # 先占住操作者的账号行再数：同一个人并发生成时依次执行，不会都数到「还差一个」
            await user_dao.lock_user(session, actor_row.id)
            if await invite_dao.count_usable_by_creator(session, actor_row.id, now) >= MAX_USABLE_INVITES_PER_CREATOR:
                raise InviteLimitError(f"usable invites limit reached: {MAX_USABLE_INVITES_PER_CREATOR}")
            invite = await invite_dao.insert_invite(session, invite)
            await self._audit.record_in(
                session,
                AuditAction.INVITE_CREATE,
                actor=actor_row,
                detail={"invite_id": invite.id, "max_uses": max_uses, "valid_days": valid_days},
                request=request,
            )
            await session.commit()
            row = _invite_row(invite, actor_row.username, now)
        logger.info("invite created: actor=%s invite=%s", actor_row.id, row.id)
        return CreatedInvite(plain, row)

    async def list_page(self, actor: AdminActor, page: int, page_size: int) -> AdminPage[InviteRow]:
        """分页列出邀请码，新的在前；staff 只看到自己建的。

        Raises:
            AdminForbiddenError: 没有 ``invite.manage``。
        """
        actor_row = await load_actor(self._session_factory, actor.id, Permission.INVITE_MANAGE)
        now = now_millis()
        async with self._session_factory() as session:
            invites, total = await invite_dao.list_page(session, page, page_size, created_by=_scope_owner(actor_row))
            creator_ids = {invite.created_by for invite in invites if invite.created_by is not None}
            names = {row.id: row.username for row in await user_dao.list_by_ids(session, creator_ids)}
        rows = [_invite_row(invite, names.get(invite.created_by or 0, ""), now) for invite in invites]
        return AdminPage(rows, total, page, page_size)

    async def revoke(self, actor: AdminActor, invite_id: int, request: Request | None = None) -> None:
        """吊销邀请码；staff 只能吊销自己建的。

        Raises:
            AdminForbiddenError: 没有 ``invite.manage``。
            AdminTargetNotFoundError: 不存在、已吊销，或 staff 吊销别人建的（一律按不存在处理）。
        """
        actor_row = await load_actor(self._session_factory, actor.id, Permission.INVITE_MANAGE)
        async with self._session_factory() as session:
            is_revoked = await invite_dao.revoke(session, invite_id, now_millis(), created_by=_scope_owner(actor_row))
            if not is_revoked:
                raise AdminTargetNotFoundError(str(invite_id))
            await self._audit.record_in(
                session, AuditAction.INVITE_REVOKE, actor=actor_row, detail={"invite_id": invite_id}, request=request
            )
            await session.commit()
        logger.info("invite revoked: actor=%s invite=%s", actor_row.id, invite_id)


def _invite_row(invite: InviteCode, creator_name: str, now: int) -> InviteRow:
    return InviteRow(
        id=invite.id,
        note=invite.note,
        max_uses=invite.max_uses,
        used_count=invite.used_count,
        expires_at=invite.expires_at,
        state=invite_state(invite, now),
        creator_name=creator_name,
        gmt_create=invite.gmt_create,
    )
