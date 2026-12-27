"""账号服务与各应用之间的接口：注销、删除、禁用账号时的钩子，以及账号数据的导出与注销。

事务前台与管理后台各自实现：前台的钩子处理 QQ 槽位、导出业务数据，管理后台的处理服务器节点。
两边相同的注销校验与账号资料段也在这里，不各写一份。
"""

from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol

from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request

from note_cue.consts.auth_consts import AccountReleaseReason as AccountReleaseReason
from note_cue.consts.auth_consts import AuditAction, Role
from note_cue.dao import user_dao
from note_cue.dao.database import SessionFactory
from note_cue.manager.password_hasher import PasswordHasher
from note_cue.model.account_orm import AppUser
from note_cue.service.audit_service import AuditActor, AuditService
from note_cue.service.totp_service import TotpService


class AccountLifecycleHooks(Protocol):
    """账号服务在注销、删除、禁用用户与转让 owner 时调用的钩子。"""

    async def release_for_user(self, user_id: int, *, reason: AccountReleaseReason) -> None:
        """用户即将被删除：释放其名下的资源。在删除账号的事务之前调用。"""
        ...

    async def on_user_disabling(self, session: AsyncSession, user_id: int) -> None:
        """正在禁用用户：在写账号状态的同一个事务里调用，由调用方提交；抛出异常则账号也不会被禁用。

        只做必须与禁用同时生效的数据库写入；耗时或要访问外部的处理放在 ``on_user_disabled``。
        """
        ...

    async def on_user_disabled(self, user_id: int) -> None:
        """用户已被禁用（状态已提交）：暂停其名下的资源，数据保留。"""
        ...

    async def on_owner_transferred(self, from_user_id: int, to_user_id: int) -> None:
        """owner 已转让：随角色变化的配置要按新角色重写。"""
        ...


class DeleteResult(StrEnum):
    """自助注销的结果。"""

    DELETED = "deleted"
    WRONG_CREDENTIAL = "wrong_credential"
    """当前口令不对。"""
    TOTP_INVALID = "totp_invalid"
    """开了 TOTP 但验证码不对。"""
    OWNER_FORBIDDEN = "owner_forbidden"


@dataclass(frozen=True, slots=True)
class DeleteRequest:
    """注销表单：当前口令与（开了 TOTP 时的）验证码。"""

    current: str
    code: str


class AccountDataPort(Protocol):
    """账号页「数据」标签用的服务：导出自己的数据、自助注销。"""

    async def export(self, actor: AuditActor, request: Request | None = None) -> dict[str, Any]:
        """导出该用户的数据（JSON 可序列化，不含任何密钥），并写审计 ``account.export``。"""
        ...

    async def delete_account(
        self, actor: AuditActor, form: DeleteRequest, request: Request | None = None
    ) -> DeleteResult:
        """自助注销：校验当前口令与验证码后删除账号与全部数据。owner 不可注销。"""
        ...


def account_section(user: AppUser) -> dict[str, Any]:
    """导出数据里的账号资料段（白名单）：不含口令哈希、令牌摘要与 TOTP 密钥。"""
    return {
        "id": user.id,
        "username": user.username,
        "email": user.email,
        "nickname": user.nickname,
        "role": user.role,
        "status": user.status,
        "is_email_verified": user.is_email_verified,
        "is_totp_enabled": user.totp_secret is not None,
        "gmt_create": user.gmt_create,
        "last_login_at": user.last_login_at,
    }


async def verify_deletion(
    session_factory: SessionFactory, hasher: PasswordHasher, totp: TotpService, user_id: int, form: DeleteRequest
) -> DeleteResult | None:
    """注销前的校验：不是 owner、当前口令正确、开了 TOTP 的验证码也正确。

    Args:
        session_factory: 数据库会话工厂。
        hasher: 口令哈希器。
        totp: TOTP 服务。
        user_id: 要注销的账号（当前用户自己）。
        form: 注销表单。

    Returns:
        通过返回 None，否则返回不通过的原因。

    Raises:
        DAOError: 读写库失败。
    """
    async with session_factory() as session:
        user = await user_dao.get_user(session, user_id)
    if user is None:
        await hasher.burn_async(form.current)
        return DeleteResult.WRONG_CREDENTIAL
    if user.role == Role.OWNER:
        return DeleteResult.OWNER_FORBIDDEN
    if not await hasher.verify_async(user.password_hash, form.current):
        return DeleteResult.WRONG_CREDENTIAL
    if user.totp_secret is not None and not await totp.verify(user.id, form.code):
        return DeleteResult.TOTP_INVALID
    return None


async def delete_own_account(
    session_factory: SessionFactory, audit: AuditService, actor: AuditActor, request: Request | None
) -> DeleteResult:
    """删除账号行（其余数据靠外键级联），审计 ``account.delete`` 与删除在同一事务里。调用前先过 ``verify_deletion``。

    审计记录里的操作者 id 随账号删除被置空，名字快照保留。

    Raises:
        DAOError: 读写库失败。
    """
    async with session_factory() as session:
        await audit.record_in(
            session, AuditAction.ACCOUNT_DELETE, actor=actor, target_user_id=actor.id, request=request
        )
        if not await user_dao.delete_user(session, actor.id):
            await session.rollback()
            return DeleteResult.OWNER_FORBIDDEN
        await session.commit()
    return DeleteResult.DELETED
