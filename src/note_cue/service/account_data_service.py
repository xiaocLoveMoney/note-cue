"""账号数据：导出自己的数据、自助注销账号。

导出只含自己的事务、反馈、群分级、画像与账号资料，不含任何密钥、口令哈希、令牌摘要、TOTP 密钥。
注销靠外键 ON DELETE CASCADE（``user_dao.delete_user``）删掉全部业务数据；owner 不可注销。
"""

from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from starlette.requests import Request

from note_cue.clock import now_millis
from note_cue.consts.auth_consts import AuditAction, Role
from note_cue.consts.slot_consts import SlotReleaseReason
from note_cue.dao import feedback_dao, group_dao, item_dao, user_dao
from note_cue.dao.database import SessionFactory
from note_cue.manager.password_hasher import PasswordHasher
from note_cue.model.orm import AppUser, Feedback, GroupInfo, NoticeItem
from note_cue.service.audit_service import AuditActor, AuditService
from note_cue.service.profile_service import ProfileService
from note_cue.service.slot_service import SlotLifecycleHooks
from note_cue.service.totp_service import TotpService

EXPORT_FORMAT_VERSION = 1
"""导出 JSON 的格式版本，结构变了就加一。"""
MAX_EXPORT_ITEMS = 50_000
"""一次导出的事务条数上限（防无界查询；个人使用远到不了）。"""
MAX_EXPORT_FEEDBACK = 50_000
"""一次导出的反馈条数上限。"""
EXPORT_ITEM_FIELDS = (
    "id",
    "title",
    "summary",
    "category",
    "start_at",
    "deadline_at",
    "location",
    "action_required",
    "reason",
    "is_relevant",
    "is_direct",
    "confidence",
    "urgency",
    "status",
    "group_id",
    "reschedule_count",
    "previous_start_at",
    "previous_deadline_at",
    "gmt_create",
    "gmt_modified",
)
"""导出的事务字段（白名单）：不含来源原文与指纹。"""
EXPORT_FEEDBACK_FIELDS = ("id", "item_id", "verdict", "expected", "gmt_create")
EXPORT_GROUP_FIELDS = ("group_id", "name", "note", "tier", "gmt_create", "gmt_modified")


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


def _pick(row: Any, fields: tuple[str, ...]) -> dict[str, Any]:
    return {name: getattr(row, name) for name in fields}


def _account_section(user: AppUser) -> dict[str, Any]:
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


class AccountDataService:
    """账号数据服务（单例）。"""

    def __init__(
        self,
        session_factory: SessionFactory,
        hasher: PasswordHasher,
        audit: AuditService,
        profiles: ProfileService,
        totp: TotpService,
        *,
        slot_hooks: SlotLifecycleHooks | None = None,
    ) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            hasher: 口令哈希器（注销要校验当前口令）。
            audit: 审计服务。
            profiles: 画像服务（导出画像）。
            totp: TOTP 服务（开了 TOTP 的账号注销时要验证码）。
            slot_hooks: 注销时释放自己的 QQ 槽位；为空时跳过。
        """
        self._session_factory = session_factory
        self._hasher = hasher
        self._audit = audit
        self._profiles = profiles
        self._totp = totp
        self._slot_hooks = slot_hooks

    async def export(self, actor: AuditActor, request: Request | None = None) -> dict[str, Any]:
        """导出该用户的数据（JSON 可序列化），并写审计 ``account.export``。

        Args:
            actor: 当前用户（只导出他自己的数据）。
            request: 用来取来源 IP 写审计。

        Returns:
            ``{format_version, exported_at, account, profile, groups, items, feedback}``。

        Raises:
            DAOError: 读写库失败。
        """
        user_id = actor.id
        async with self._session_factory() as session:
            user = await user_dao.get_user(session, user_id)
            items: list[NoticeItem] = await item_dao.list_all_for_export(session, user_id, MAX_EXPORT_ITEMS)
            feedback: list[Feedback] = await feedback_dao.list_for_export(session, user_id, MAX_EXPORT_FEEDBACK)
            groups: list[GroupInfo] = await group_dao.list_groups(session, user_id)
            await self._audit.record_in(session, AuditAction.ACCOUNT_EXPORT, actor=actor, request=request)
            await session.commit()
        profile = await self._profiles.get_profile(user_id)
        return {
            "format_version": EXPORT_FORMAT_VERSION,
            "exported_at": now_millis(),
            "account": _account_section(user) if user is not None else {},
            "profile": profile.model_dump(mode="json"),
            "groups": [_pick(group, EXPORT_GROUP_FIELDS) for group in groups],
            "items": [_pick(item, EXPORT_ITEM_FIELDS) for item in items],
            "feedback": [_pick(entry, EXPORT_FEEDBACK_FIELDS) for entry in feedback],
        }

    async def delete_account(
        self, actor: AuditActor, form: DeleteRequest, request: Request | None = None
    ) -> DeleteResult:
        """自助注销：校验当前口令（开了 TOTP 的再校验验证码）后释放 QQ 槽位，再删除账号与全部数据。

        审计 ``account.delete`` 与删除在同一事务里；记录里的操作者 id 随账号删除被置空，名字快照保留。

        Raises:
            DAOError: 读写库失败。
        """
        async with self._session_factory() as session:
            user = await user_dao.get_user(session, actor.id)
        if user is None:
            await self._hasher.burn_async(form.current)
            return DeleteResult.WRONG_CREDENTIAL
        if user.role == Role.OWNER:
            return DeleteResult.OWNER_FORBIDDEN
        if not await self._hasher.verify_async(user.password_hash, form.current):
            return DeleteResult.WRONG_CREDENTIAL
        if user.totp_secret is not None and not await self._totp.verify(user.id, form.code):
            return DeleteResult.TOTP_INVALID
        if self._slot_hooks is not None:
            await self._slot_hooks.release_for_user(actor.id, reason=SlotReleaseReason.ACCOUNT_DELETED)
        async with self._session_factory() as session:
            await self._audit.record_in(
                session, AuditAction.ACCOUNT_DELETE, actor=actor, target_user_id=actor.id, request=request
            )
            if not await user_dao.delete_user(session, actor.id):
                await session.rollback()
                return DeleteResult.OWNER_FORBIDDEN
            await session.commit()
        return DeleteResult.DELETED
