"""用户管理：审批、拒绝、禁用、启用、重置链接、强制下线、改角色、删除、转让 owner；另含系统设置的保存与发信测试。

等级规则全部在这里实现（与 Web 层的 ``require_permission`` 构成两层校验）：

- 操作者每次都从库里重新读出，必须是 active 且拥有对应权限点。
- 只能操作等级**严格低于**自己的账号，不能操作自己。
- owner 有且只有一个，不能被降级、禁用、删除；转让 owner 时原 owner 降为 admin，两步在一个事务里。
- ``user.change_role`` 只能在 user / staff 之间改；涉及 admin 的任免需要 ``user.grant_admin``；新角色必须低于操作者。
- 改角色、删除用户、转让 owner 要求操作者重新输入口令（开了 TOTP 的还要验证码或恢复码）。

管理端只输出账号元数据（契约「管理端可见字段」），不取任何事务、群消息、画像、设置值、密钥。
每个管理动作都写审计，并与业务写操作在同一个事务里提交。
"""

import logging
import math
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request

from note_cue.clock import now_millis
from note_cue.consts.auth_consts import (
    ADMIN_ASSIGNABLE_ROLES,
    ADMIN_RESET_TOKEN_HOURS,
    AUTH_TOKEN_BYTES,
    AUTH_TOKEN_TTL_MILLIS,
    EMAIL_MASK,
    IDENTIFIER_EMAIL_MARKER,
    AuditAction,
    AuthTokenPurpose,
    Permission,
    Role,
    UserStatus,
    has_permission,
    outranks,
)
from note_cue.consts.setting_consts import SecretSource
from note_cue.consts.slot_consts import SlotReleaseReason
from note_cue.dao import auth_token_dao, invite_dao, user_dao
from note_cue.dao.audit_dao import AuditQuery
from note_cue.dao.database import SessionFactory
from note_cue.dao.user_dao import UserQuery
from note_cue.manager.mailer import MailError, build_plain_mail, send_email
from note_cue.manager.password_hasher import PasswordHasher, new_token, token_digest
from note_cue.model.orm import AppUser, AuditLog, AuthToken
from note_cue.service.audit_service import AuditService
from note_cue.service.errors import ServiceError
from note_cue.service.slot_service import SlotLifecycleHooks
from note_cue.service.system_settings_service import SlotPolicy, SystemSettingsOverview, SystemSettingsService
from note_cue.service.totp_service import TotpService
from note_cue.service.user_settings_service import SmtpSettingsUpdate

logger = logging.getLogger(__name__)

EMAIL_VISIBLE_PREFIX_LENGTH = 1
"""列表里邮箱脱敏时保留的开头字符数：``a***@example.com``。"""
RESETTABLE_STATUSES: frozenset[UserStatus] = frozenset({UserStatus.ACTIVE, UserStatus.DISABLED})
"""可以生成重置链接的账号状态：待审核与已拒绝的账号还没有（或不再有）可用的口令。"""
SMTP_TEST_SUBJECT = "note-cue 系统发信测试"
SMTP_TEST_BODY = (
    "这是一封来自 note-cue 管理后台的测试邮件。"
    "收到它说明系统 SMTP 配置可用，账号邮件（验证、找回、审批结果）都会经它发出。"
)


class AdminError(ServiceError):
    """管理动作失败的基类。"""


class AdminTargetNotFoundError(AdminError):
    """操作目标（账号、邀请码、公告）不存在 → 404。"""


class AdminForbiddenError(AdminError):
    """没有权限点、目标等级不低于自己、操作自己 → 403。"""


class AdminStateConflictError(AdminError):
    """目标当前状态不允许这个操作（如审批一个已启用的账号）。"""


class ReauthFailedError(AdminError):
    """敏感动作的二次验证没通过：口令错误，或开了 TOTP 而验证码错误。"""


class ResetMailUnavailableError(AdminError):
    """没配系统发信，而操作者没有 ``user.reset_link_view``（只有 owner 能亲眼看到重置链接）。"""


class ResetLinkDelivery(StrEnum):
    """重置链接的去向。"""

    MAILED = "mailed"
    """已发到目标的注册邮箱，操作者看不到链接。"""
    MAIL_FAILED = "mail_failed"
    """配了系统发信但这次没发出；令牌已作废。"""
    SHOWN = "shown"
    """没配系统发信，由 owner 亲眼看到链接后转交。"""


@dataclass(frozen=True, slots=True)
class ResetLinkResult:
    """``create_reset_link`` 的结果。``plain`` 只在 ``SHOWN`` 时非空，不进 repr。"""

    delivery: ResetLinkDelivery
    plain: str = field(default="", repr=False)


class ResetLinkMailer(Protocol):
    """发重置邮件的能力：``AuthService`` 满足这个协议。"""

    async def is_mail_available(self) -> bool:
        """系统发信是否可用（系统 SMTP 与站点对外地址都配了）。"""
        ...

    async def send_admin_reset_mail(self, user_id: int, plain: str) -> bool:
        """把重置链接发到该账号的注册邮箱；发出返回 True。"""
        ...


class AdminActor(Protocol):
    """操作者：``api.security.CurrentUser`` 满足这个协议。Service 层只用它的 id，角色与状态一律重新读库。"""

    @property
    def id(self) -> int:
        """用户 id。"""
        ...

    @property
    def username(self) -> str:
        """用户名（审计快照用）。"""
        ...


@dataclass(frozen=True, slots=True)
class Reauth:
    """敏感动作的二次验证：操作者的当前口令，以及（开了 TOTP 时）验证码或恢复码。内容不进 repr。"""

    password: str = field(repr=False)
    totp_code: str = field(default="", repr=False)


@dataclass(frozen=True, slots=True)
class AdminPage[T]:
    """管理端分页列表。字段名与 ``_macros.pager`` 要求的一致（``page`` ``page_count`` ``total``）。"""

    rows: list[T]
    total: int
    page: int
    page_size: int

    @property
    def page_count(self) -> int:
        """总页数，至少 1。"""
        return max(1, math.ceil(self.total / self.page_size))


@dataclass(frozen=True, slots=True)
class UserListRow:
    """用户列表的一行：邮箱已脱敏。"""

    id: int
    username: str
    nickname: str
    masked_email: str
    role: Role
    status: UserStatus
    is_email_verified: bool
    is_totp_enabled: bool
    gmt_create: int
    last_login_at: int | None


@dataclass(frozen=True, slots=True)
class UserListPage:
    """用户列表页：当前页与各状态的账号数（筛选标签上的计数）。"""

    listing: AdminPage[UserListRow]
    status_counts: dict[str, int]


@dataclass(frozen=True, slots=True)
class UserDetail:
    """用户详情：只有契约「管理端可见字段」里的元数据（统计数由 ``AdminStatsService`` 另给）。"""

    id: int
    username: str
    nickname: str
    email: str
    role: Role
    status: UserStatus
    is_email_verified: bool
    is_totp_enabled: bool
    inviter_name: str
    invite_note: str
    approver_name: str
    approved_at: int | None
    gmt_create: int
    last_login_at: int | None


class SmtpTestResult(StrEnum):
    """系统 SMTP 发信测试的结果。"""

    SENT = "sent"
    NOT_CONFIGURED = "not_configured"
    FAILED = "failed"


def mask_email(email: str) -> str:
    """列表里的邮箱脱敏：``alice@example.com`` → ``a***@example.com``。"""
    local, marker, domain = email.partition(IDENTIFIER_EMAIL_MARKER)
    return f"{local[:EMAIL_VISIBLE_PREFIX_LENGTH]}{EMAIL_MASK}{marker}{domain}"


def require_admin_permission(actor: AppUser | None, permission: Permission) -> AppUser:
    """Service 层的权限校验：操作者必须存在、是 active，且其（库里当前的）角色拥有该权限点。

    Args:
        actor: 从库里读出的操作者行。
        permission: 所需权限点。

    Returns:
        操作者行（便于链式使用）。

    Raises:
        AdminForbiddenError: 操作者不存在、不是 active 或没有该权限点。
    """
    if actor is None or actor.status != UserStatus.ACTIVE or not has_permission(Role(actor.role), permission):
        raise AdminForbiddenError(permission.value)
    return actor


async def load_actor(session_factory: SessionFactory, actor_id: int, permission: Permission) -> AppUser:
    """在独立的短会话里读出操作者并校验权限点。

    独立会话是有意的：二次验证（TOTP 防重放）会在别的连接里写库，业务写操作要在这之后另开事务，
    避免 SQLite 的读事务升级为写事务时撞上快照过期。

    Raises:
        AdminForbiddenError: 见 ``require_admin_permission``。
        DAOError: 读库失败。
    """
    async with session_factory() as session:
        actor = await user_dao.get_user(session, actor_id)
    return require_admin_permission(actor, permission)


async def verify_reauth(hasher: PasswordHasher, totp: TotpService, actor_row: AppUser, reauth: Reauth) -> None:
    """敏感动作的二次验证：操作者的当前口令，开了 TOTP 的还要验证码或恢复码。

    Raises:
        ReauthFailedError: 口令或验证码不对。
    """
    if not await hasher.verify_async(actor_row.password_hash, reauth.password):
        raise ReauthFailedError("password")
    if actor_row.totp_secret is not None and not await totp.verify(actor_row.id, reauth.totp_code):
        raise ReauthFailedError("totp")


class UserAdminService:
    """用户管理服务（单例）。"""

    def __init__(
        self,
        session_factory: SessionFactory,
        hasher: PasswordHasher,
        audit: AuditService,
        totp: TotpService,
        system_settings: SystemSettingsService,
        *,
        reset_mailer: ResetLinkMailer | None = None,
        slot_hooks: SlotLifecycleHooks | None = None,
    ) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            hasher: 口令哈希器（敏感动作校验操作者当前口令）。
            audit: 审计服务。
            totp: TOTP 服务（敏感动作校验验证码或恢复码）。
            system_settings: 系统设置（系统 SMTP、注册开关）。
            reset_mailer: 发重置邮件（通常是 ``AuthService``）；为空时按「没配系统发信」处理。
            slot_hooks: 禁用、删除账号与转让 owner 时处理对方的 QQ 槽位；为空时跳过。
        """
        self._session_factory = session_factory
        self._hasher = hasher
        self._audit = audit
        self._totp = totp
        self._system_settings = system_settings
        self._reset_mailer = reset_mailer
        self._slot_hooks = slot_hooks

    # ------------------------------------------------------------------ 查询

    async def list_users(self, actor: AdminActor, query: UserQuery) -> UserListPage:
        """分页列出账号元数据（邮箱脱敏）。

        Raises:
            AdminForbiddenError: 操作者没有 ``user.view_meta``。
        """
        await load_actor(self._session_factory, actor.id, Permission.USER_VIEW_META)
        async with self._session_factory() as session:
            rows, total = await user_dao.list_users_page(session, query)
            status_counts = await user_dao.count_by_status(session)
        listing = AdminPage([_list_row(row) for row in rows], total, query.page, query.page_size)
        return UserListPage(listing, status_counts)

    async def get_detail(self, actor: AdminActor, target_user_id: int) -> UserDetail:
        """单个账号的元数据：邀请人、所用邀请码的备注、审批人与时间等。

        Raises:
            AdminForbiddenError: 操作者没有 ``user.view_meta``。
            AdminTargetNotFoundError: 账号不存在。
        """
        await load_actor(self._session_factory, actor.id, Permission.USER_VIEW_META)
        async with self._session_factory() as session:
            target = await user_dao.get_user(session, target_user_id)
            if target is None:
                raise AdminTargetNotFoundError(str(target_user_id))
            related_ids = {uid for uid in (target.invited_by, target.approved_by) if uid is not None}
            names = {row.id: row.username for row in await user_dao.list_by_ids(session, related_ids)}
            invite = await invite_dao.get_invite(session, target.invite_id) if target.invite_id is not None else None
        return UserDetail(
            id=target.id,
            username=target.username,
            nickname=target.nickname,
            email=target.email,
            role=Role(target.role),
            status=UserStatus(target.status),
            is_email_verified=target.is_email_verified,
            is_totp_enabled=target.totp_secret is not None,
            inviter_name=names.get(target.invited_by, "") if target.invited_by is not None else "",
            invite_note=invite.note if invite is not None else "",
            approver_name=names.get(target.approved_by, "") if target.approved_by is not None else "",
            approved_at=target.approved_at,
            gmt_create=target.gmt_create,
            last_login_at=target.last_login_at,
        )

    # ------------------------------------------------------------------ 状态流转

    async def approve(self, actor: AdminActor, target_user_id: int, request: Request | None = None) -> None:
        """审批通过：``pending → active``，记下审批人与时间。

        Raises:
            AdminForbiddenError: 没有 ``user.approve``、操作自己或目标等级不低于自己。
            AdminTargetNotFoundError: 账号不存在。
            AdminStateConflictError: 目标不是待审核。
        """
        await self._change_status(
            actor,
            target_user_id,
            Permission.USER_APPROVE,
            (UserStatus.PENDING,),
            UserStatus.ACTIVE,
            AuditAction.USER_APPROVE,
            request,
            is_approval=True,
        )

    async def reject(self, actor: AdminActor, target_user_id: int, request: Request | None = None) -> None:
        """拒绝注册：``pending → rejected``（终态，之后只能删除）。异常同 ``approve``。"""
        await self._change_status(
            actor,
            target_user_id,
            Permission.USER_APPROVE,
            (UserStatus.PENDING,),
            UserStatus.REJECTED,
            AuditAction.USER_REJECT,
            request,
            is_approval=True,
        )

    async def disable(self, actor: AdminActor, target_user_id: int, request: Request | None = None) -> None:
        """禁用：``active → disabled``，目标的全部会话立即失效，QQ 槽位随之暂停。异常同 ``approve``。

        槽位在状态提交之后才处理；处理失败时账号已经禁用，异常照常抛出，不当作没发生。
        """
        await self._change_status(
            actor,
            target_user_id,
            Permission.USER_DISABLE,
            (UserStatus.ACTIVE,),
            UserStatus.DISABLED,
            AuditAction.USER_DISABLE,
            request,
        )
        if self._slot_hooks is not None:
            await self._slot_hooks.on_user_disabled(target_user_id)

    async def enable(self, actor: AdminActor, target_user_id: int, request: Request | None = None) -> None:
        """启用：``disabled → active``。不动槽位，由对方自己恢复。异常同 ``approve``。"""
        await self._change_status(
            actor,
            target_user_id,
            Permission.USER_DISABLE,
            (UserStatus.DISABLED,),
            UserStatus.ACTIVE,
            AuditAction.USER_ENABLE,
            request,
        )

    async def _change_status(
        self,
        actor: AdminActor,
        target_user_id: int,
        permission: Permission,
        from_statuses: Sequence[UserStatus],
        to_status: UserStatus,
        action: AuditAction,
        request: Request | None,
        *,
        is_approval: bool = False,
    ) -> None:
        actor_row = await load_actor(self._session_factory, actor.id, permission)
        async with self._session_factory() as session:
            target = await _load_outranked_target(session, actor_row, target_user_id)
            from_status = target.status
            is_changed = await user_dao.change_status(
                session,
                target_user_id,
                from_statuses=from_statuses,
                to_status=to_status,
                now=now_millis(),
                approved_by=actor_row.id if is_approval else None,
            )
            if not is_changed:
                raise AdminStateConflictError(action.value)
            detail = {"from": from_status, "to": to_status.value}
            await self._audit.record_in(
                session, action, actor=actor_row, target_user_id=target_user_id, detail=detail, request=request
            )
            await session.commit()
        logger.info("admin %s: actor=%s target=%s", action.value, actor_row.id, target_user_id)

    # ------------------------------------------------------------------ 重置链接与强制下线

    async def create_reset_link(
        self, actor: AdminActor, target_user_id: int, request: Request | None = None
    ) -> ResetLinkResult:
        """为目标账号发起一次性口令重置（``admin_reset`` 令牌，24 小时有效）。

        配了系统发信时，链接只发到目标的注册邮箱，操作者看不到（否则 staff 自己打开链接就能接管账号）；
        没配时只有 owner（``user.reset_link_view``）能生成并看到链接。两种情况都写审计（不记令牌）。
        库里只存摘要；同一账号之前未用的管理员重置令牌一并作废。

        Raises:
            AdminForbiddenError: 没有 ``user.reset_password``、操作自己或目标等级不低于自己。
            AdminTargetNotFoundError: 账号不存在。
            AdminStateConflictError: 目标是待审核或已拒绝。
            ResetMailUnavailableError: 没配系统发信，且操作者不是 owner。
        """
        actor_row = await load_actor(self._session_factory, actor.id, Permission.USER_RESET_PASSWORD_LINK)
        plain = new_token(AUTH_TOKEN_BYTES)
        purpose = AuthTokenPurpose.ADMIN_RESET
        async with self._session_factory() as session:
            target = await _load_outranked_target(session, actor_row, target_user_id)
            if target.status not in RESETTABLE_STATUSES:
                raise AdminStateConflictError(AuditAction.USER_RESET_LINK.value)
            is_mail = self._reset_mailer is not None and await self._reset_mailer.is_mail_available()
            if not is_mail and not has_permission(Role(actor_row.role), Permission.USER_RESET_LINK_VIEW):
                raise ResetMailUnavailableError(Permission.USER_RESET_LINK_VIEW.value)
            delivery = ResetLinkDelivery.MAILED if is_mail else ResetLinkDelivery.SHOWN
            now = now_millis()
            await auth_token_dao.invalidate_for_user(session, target_user_id, purpose, now)
            token = AuthToken(
                user_id=target_user_id,
                purpose=purpose.value,
                token_hash=token_digest(plain),
                expires_at=now + AUTH_TOKEN_TTL_MILLIS[purpose],
                gmt_create=now,
            )
            await auth_token_dao.insert_token(session, token)
            await self._audit.record_in(
                session,
                AuditAction.USER_RESET_LINK,
                actor=actor_row,
                target_user_id=target_user_id,
                detail={"valid_hours": ADMIN_RESET_TOKEN_HOURS, "delivery": delivery.value},
                request=request,
            )
            await session.commit()
        logger.info("admin reset link created: actor=%s target=%s delivery=%s", actor_row.id, target_user_id, delivery)
        if delivery == ResetLinkDelivery.SHOWN:
            return ResetLinkResult(delivery, plain)
        if self._reset_mailer is not None and await self._reset_mailer.send_admin_reset_mail(target_user_id, plain):
            return ResetLinkResult(delivery)
        # 没发出去的令牌没人知道，留着只会多一个有效凭据：直接作废
        async with self._session_factory() as session:
            await auth_token_dao.invalidate_for_user(session, target_user_id, purpose, now_millis())
            await session.commit()
        logger.warning("admin reset mail not sent: target=%s", target_user_id)
        return ResetLinkResult(ResetLinkDelivery.MAIL_FAILED)

    async def force_logout(self, actor: AdminActor, target_user_id: int, request: Request | None = None) -> None:
        """强制下线：目标的会话版本号加一，所有设备上的登录立即失效。

        Raises:
            AdminForbiddenError: 没有 ``user.force_logout``、操作自己或目标等级不低于自己。
            AdminTargetNotFoundError: 账号不存在。
        """
        actor_row = await load_actor(self._session_factory, actor.id, Permission.USER_FORCE_LOGOUT)
        async with self._session_factory() as session:
            await _load_outranked_target(session, actor_row, target_user_id)
            await user_dao.bump_session_version(session, target_user_id, now_millis())
            await self._audit.record_in(
                session, AuditAction.USER_FORCE_LOGOUT, actor=actor_row, target_user_id=target_user_id, request=request
            )
            await session.commit()

    # ------------------------------------------------------------------ 敏感动作（要求二次验证）

    async def change_role(
        self,
        actor: AdminActor,
        target_user_id: int,
        new_role: Role,
        reauth: Reauth,
        request: Request | None = None,
    ) -> None:
        """改角色。user / staff 之间需要 ``user.change_role``；涉及 admin 需要 ``user.grant_admin``；
        不能改成 owner（走转让），新角色必须低于操作者。目标的会话随之失效。

        Raises:
            AdminForbiddenError: 权限点不够、操作自己、目标或新角色的等级不低于自己。
            ReauthFailedError: 二次验证没通过。
            AdminTargetNotFoundError: 账号不存在。
            AdminStateConflictError: 目标已经是这个角色，或期间角色被别人改过。
        """
        actor_row = await load_actor(self._session_factory, actor.id, Permission.USER_CHANGE_ROLE)
        actor_role = Role(actor_row.role)
        if not outranks(actor_role, new_role):
            raise AdminForbiddenError(new_role.value)
        await self._verify_reauth(actor_row, reauth)
        async with self._session_factory() as session:
            target = await _load_outranked_target(session, actor_row, target_user_id)
            old_role = Role(target.role)
            is_admin_change = old_role not in ADMIN_ASSIGNABLE_ROLES or new_role not in ADMIN_ASSIGNABLE_ROLES
            if is_admin_change:
                require_admin_permission(actor_row, Permission.USER_GRANT_ADMIN)
            if old_role == new_role:
                raise AdminStateConflictError(AuditAction.USER_ROLE_CHANGE.value)
            is_changed = await user_dao.change_role(
                session, target_user_id, from_roles={old_role}, to_role=new_role, now=now_millis()
            )
            if not is_changed:
                raise AdminStateConflictError(AuditAction.USER_ROLE_CHANGE.value)
            await self._audit.record_in(
                session,
                AuditAction.USER_ROLE_CHANGE,
                actor=actor_row,
                target_user_id=target_user_id,
                detail={"from": old_role.value, "to": new_role.value},
                request=request,
            )
            await session.commit()
        logger.info("admin role change: actor=%s target=%s to=%s", actor_row.id, target_user_id, new_role.value)

    async def delete_user(
        self, actor: AdminActor, target_user_id: int, reauth: Reauth, request: Request | None = None
    ) -> None:
        """删除账号及其全部数据（外键级联）。审计记录保留，靠名字快照。

        二次验证与权限、等级检查都通过后，先释放对方的 QQ 槽位（停掉运行时，避免往已删除的账号名下写数据），再删除。

        Raises:
            AdminForbiddenError: 没有 ``user.delete``、操作自己或目标等级不低于自己。
            ReauthFailedError: 二次验证没通过。
            AdminTargetNotFoundError: 账号不存在。
            AdminStateConflictError: 目标是 owner（DAO 兜底）。
        """
        actor_row = await load_actor(self._session_factory, actor.id, Permission.USER_DELETE)
        await self._verify_reauth(actor_row, reauth)
        async with self._session_factory() as session:
            await _load_outranked_target(session, actor_row, target_user_id)
        if self._slot_hooks is not None:
            await self._slot_hooks.release_for_user(target_user_id, reason=SlotReleaseReason.USER_DELETED)
        async with self._session_factory() as session:
            target = await _load_outranked_target(session, actor_row, target_user_id)
            # 先写审计（此时还能查到目标的用户名快照），删除后外键把 target_user_id 置空
            await self._audit.record_in(
                session,
                AuditAction.USER_DELETE,
                actor=actor_row,
                target_user_id=target_user_id,
                detail={"role": target.role, "status": target.status},
                request=request,
            )
            await session.flush()
            if not await user_dao.delete_user(session, target_user_id):
                raise AdminStateConflictError(AuditAction.USER_DELETE.value)
            await session.commit()
        logger.info("admin user delete: actor=%s target=%s", actor_row.id, target_user_id)

    async def transfer_owner(
        self, actor: AdminActor, target_user_id: int, reauth: Reauth, request: Request | None = None
    ) -> AppUser:
        """把 owner 转让给一个 active 账号：目标升为 owner，原 owner 降为 admin，两步在同一事务里。

        双方的会话版本号都加一；调用方可用返回的操作者新行为当前请求重新 ``start_session``。

        Returns:
            操作者（原 owner）转让后的账号行。

        Raises:
            AdminForbiddenError: 操作者不是 owner，或目标是自己。
            ReauthFailedError: 二次验证没通过。
            AdminTargetNotFoundError: 账号不存在。
            AdminStateConflictError: 目标不是 active。
        """
        actor_row = await load_actor(self._session_factory, actor.id, Permission.OWNER_TRANSFER)
        await self._verify_reauth(actor_row, reauth)
        async with self._session_factory() as session:
            target = await _load_outranked_target(session, actor_row, target_user_id)
            from_role = target.role
            if not await user_dao.transfer_owner(session, actor_row.id, target_user_id, now_millis()):
                await session.rollback()
                raise AdminStateConflictError(AuditAction.OWNER_TRANSFER.value)
            await self._audit.record_in(
                session,
                AuditAction.OWNER_TRANSFER,
                actor=actor_row,
                target_user_id=target_user_id,
                detail={"from": from_role, "to": Role.OWNER.value},
                request=request,
            )
            await session.commit()
            refreshed = await user_dao.get_user(session, actor_row.id)
        logger.info("owner transferred: from=%s to=%s", actor_row.id, target_user_id)
        if self._slot_hooks is not None:
            await self._slot_hooks.on_owner_transferred(actor_row.id, target_user_id)
        if refreshed is None:
            raise AdminTargetNotFoundError(str(actor_row.id))
        return refreshed

    async def _verify_reauth(self, actor_row: AppUser, reauth: Reauth) -> None:
        await verify_reauth(self._hasher, self._totp, actor_row, reauth)

    # ------------------------------------------------------------------ 只读的管理页（服务层再校验一次权限）

    async def list_audit_page(self, actor: AdminActor, query: AuditQuery) -> tuple[list[AuditLog], int]:
        """审计日志分页。返回（本页记录, 总条数）。

        Raises:
            AdminForbiddenError: 没有 ``audit.view``（按库里的当前角色判断）。
        """
        await load_actor(self._session_factory, actor.id, Permission.AUDIT_VIEW)
        return await self._audit.list_page(query)

    async def list_audit_for_target(self, actor: AdminActor, target_user_id: int, limit: int) -> list[AuditLog]:
        """某个用户作为操作目标的最近审计记录（用户详情页）。

        Raises:
            AdminForbiddenError: 没有 ``audit.view``。
        """
        await load_actor(self._session_factory, actor.id, Permission.AUDIT_VIEW)
        return await self._audit.list_for_target(target_user_id, limit)

    async def system_overview(self, actor: AdminActor) -> SystemSettingsOverview:
        """系统设置页的展示数据。没有 ``system.smtp`` 的操作者（admin）拿到的 SMTP 字段一律清空。

        Raises:
            AdminForbiddenError: 没有 ``system.settings``。
        """
        actor_row = await load_actor(self._session_factory, actor.id, Permission.SYSTEM_SETTINGS)
        overview = await self._system_settings.overview()
        if has_permission(Role(actor_row.role), Permission.SYSTEM_SMTP):
            return overview
        return replace(
            overview,
            smtp_host="",
            smtp_user="",
            smtp_auth_code_origin=SecretSource.UNSET,
            mail_from_name="",
        )

    # ------------------------------------------------------------------ 系统设置

    async def update_system_settings(
        self, actor: AdminActor, is_registration_open: bool, request: Request | None = None
    ) -> None:
        """保存系统设置里 SMTP 以外的部分（注册开关），并写审计。

        Raises:
            AdminForbiddenError: 没有 ``system.settings``。
        """
        actor_row = await load_actor(self._session_factory, actor.id, Permission.SYSTEM_SETTINGS)
        await self._system_settings.set_registration_open(is_registration_open)
        detail = {"is_registration_open": is_registration_open}
        await self._audit.record(AuditAction.SYSTEM_SETTINGS_UPDATE, actor=actor_row, detail=detail, request=request)

    async def get_slot_policy(self, actor: AdminActor) -> SlotPolicy:
        """QQ 槽位的不活跃策略（系统设置页展示）。

        Raises:
            AdminForbiddenError: 没有 ``system.settings``。
        """
        await load_actor(self._session_factory, actor.id, Permission.SYSTEM_SETTINGS)
        return await self._system_settings.get_slot_policy()

    async def update_slot_policy(
        self, actor: AdminActor, idle_days: int, reclaim_days: int, request: Request | None = None
    ) -> None:
        """保存不活跃策略并写审计；与现在生效的相同时什么都不做。

        Args:
            actor: 操作者。
            idle_days: 多少天不活跃就暂停；0（关闭）或 ``MIN_SLOT_IDLE_DAYS``–``MAX_SLOT_DAYS``。
            reclaim_days: 暂停多少天后回收；0（关闭）–``MAX_SLOT_DAYS``。
            request: 用来取来源 IP 写审计。

        Raises:
            AdminForbiddenError: 没有 ``system.settings``。
            InvalidInputError: 天数越界。
        """
        actor_row = await load_actor(self._session_factory, actor.id, Permission.SYSTEM_SETTINGS)
        if await self._system_settings.get_slot_policy() == SlotPolicy(idle_days, reclaim_days):
            return
        await self._system_settings.set_slot_policy(idle_days, reclaim_days)
        detail = {"section": "slot_policy", "idle_days": idle_days, "reclaim_days": reclaim_days}
        await self._audit.record(AuditAction.SYSTEM_SETTINGS_UPDATE, actor=actor_row, detail=detail, request=request)

    async def update_system_smtp(
        self, actor: AdminActor, smtp: SmtpSettingsUpdate, mail_from_name: str, request: Request | None = None
    ) -> None:
        """保存系统 SMTP 与发件人显示名，并写审计（只记改了什么，不记任何值）。只有 owner 能改：
        掌握系统发件服务器就能截获任何人的找回口令邮件。

        Raises:
            AdminForbiddenError: 没有 ``system.smtp``。
            SecretReentryRequiredError: 主机、端口变了或加密方式降为明文，而授权码留空。
        """
        actor_row = await load_actor(self._session_factory, actor.id, Permission.SYSTEM_SMTP)
        await self._system_settings.update_smtp_settings(smtp, mail_from_name)
        detail = {
            "section": "smtp",
            "is_smtp_auth_code_changed": bool(smtp.password.value) or smtp.password.should_clear,
        }
        await self._audit.record(AuditAction.SYSTEM_SETTINGS_UPDATE, actor=actor_row, detail=detail, request=request)

    async def send_smtp_test(self, actor: AdminActor) -> SmtpTestResult:
        """用系统 SMTP 给操作者自己的邮箱发一封测试邮件。频控由 Web 层负责。

        Raises:
            AdminForbiddenError: 没有 ``system.smtp``（只有 owner）。
        """
        actor_row = await load_actor(self._session_factory, actor.id, Permission.SYSTEM_SMTP)
        config = await self._system_settings.get_smtp_config()
        if config is None:
            return SmtpTestResult.NOT_CONFIGURED
        try:
            mail = build_plain_mail(config, actor_row.email, SMTP_TEST_SUBJECT, SMTP_TEST_BODY)
            await send_email(config, mail)
        except MailError as e:
            # 只记错误类型：异常消息里可能带服务器返回的账号信息
            logger.warning("system smtp test failed: actor=%s error=%s", actor_row.id, type(e.__cause__ or e).__name__)
            return SmtpTestResult.FAILED
        return SmtpTestResult.SENT


async def _load_outranked_target(session: AsyncSession, actor_row: AppUser, target_user_id: int) -> AppUser:
    """读出操作目标并校验等级：不能是自己，等级必须严格低于操作者。

    Raises:
        AdminForbiddenError: 目标是自己，或等级不低于操作者。
        AdminTargetNotFoundError: 账号不存在。
    """
    if target_user_id == actor_row.id:
        raise AdminForbiddenError("self")
    target = await user_dao.get_user(session, target_user_id)
    if target is None:
        raise AdminTargetNotFoundError(str(target_user_id))
    if not outranks(Role(actor_row.role), Role(target.role)):
        raise AdminForbiddenError("rank")
    return target


def _list_row(row: AppUser) -> UserListRow:
    return UserListRow(
        id=row.id,
        username=row.username,
        nickname=row.nickname,
        masked_email=mask_email(row.email),
        role=Role(row.role),
        status=UserStatus(row.status),
        is_email_verified=row.is_email_verified,
        is_totp_enabled=row.totp_secret is not None,
        gmt_create=row.gmt_create,
        last_login_at=row.last_login_at,
    )
