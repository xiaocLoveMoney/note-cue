"""配额的管理端：系统默认值与按用户覆盖。每次修改与审计在同一个事务里提交。

权限：两者都要 ``system.settings``（admin 及以上；staff 只管账号，碰不到系统设置）；按用户覆盖再加等级规则，
只能改等级严格低于自己的账号。唯一的例外是 owner 可以改自己的：没有人的等级高于 owner，不放开就谁也改不了。
"""

import logging
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request

from note_cue.clock import now_millis
from note_cue.consts.auth_consts import AuditAction, Permission, Role, outranks
from note_cue.consts.quota_consts import QUOTA_NOT_SET, QuotaKey
from note_cue.dao import app_setting_dao, user_dao, user_setting_dao
from note_cue.dao.database import SessionFactory
from note_cue.model.orm import AppUser
from note_cue.service.audit_service import AuditService
from note_cue.service.errors import InvalidInputError
from note_cue.service.quota_service import (
    QuotaOverride,
    QuotaService,
    QuotaValues,
    is_valid_quota,
    load_default_quota,
    load_quota,
    load_quota_override,
)
from note_cue.service.user_admin_service import (
    AdminActor,
    AdminForbiddenError,
    AdminTargetNotFoundError,
    load_actor,
)

logger = logging.getLogger(__name__)

AUDIT_SECTION = "quota"


@dataclass(frozen=True, slots=True)
class UserQuotaView:
    """用户详情页的配额卡片。

    ``slot_limit`` 是用户实际能占的槽位数，``default_slot_limit`` 是没有单独设置时的取值；``effective.slot_limit``
    可能为空，页面不直接用它。
    """

    default: QuotaValues
    override: QuotaOverride
    effective: QuotaValues
    default_slot_limit: int
    slot_limit: int
    can_edit: bool


def _can_edit(actor: AppUser, target: AppUser) -> bool:
    if actor.id == target.id:
        return Role(actor.role) == Role.OWNER
    return outranks(Role(actor.role), Role(target.role))


def _as_items(quota: QuotaValues | QuotaOverride) -> dict[QuotaKey, int | None]:
    return {
        QuotaKey.GROUP_LIMIT: quota.group_limit,
        QuotaKey.RETENTION_DAYS: quota.retention_days,
        QuotaKey.SLOT_LIMIT: quota.slot_limit,
    }


def _validate(quota: QuotaValues | QuotaOverride) -> None:
    """
    Raises:
        InvalidInputError: 某一项不在允许范围内；0 只有群数与保留天数可以填。
    """
    for key, value in _as_items(quota).items():
        if value is not None and not is_valid_quota(key, value):
            raise InvalidInputError(f"{key.value} out of range")


def _audit_detail(before: QuotaValues | QuotaOverride, after: QuotaValues | QuotaOverride) -> dict[str, int | None]:
    """改前改后的数值；覆盖值为 None 表示跟随默认。"""
    return {
        "group_limit_from": before.group_limit,
        "group_limit_to": after.group_limit,
        "retention_days_from": before.retention_days,
        "retention_days_to": after.retention_days,
        "slot_limit_from": before.slot_limit,
        "slot_limit_to": after.slot_limit,
    }


class QuotaAdminService:
    """配额管理服务（单例）。"""

    def __init__(self, session_factory: SessionFactory, audit: AuditService, quotas: QuotaService) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            audit: 审计服务。
            quotas: 取每个账号实际能占的槽位数。
        """
        self._session_factory = session_factory
        self._audit = audit
        self._quotas = quotas

    async def get_defaults(self, actor: AdminActor) -> QuotaValues:
        """系统默认配额。

        Raises:
            AdminForbiddenError: 没有 ``system.settings``。
        """
        await load_actor(self._session_factory, actor.id, Permission.SYSTEM_SETTINGS)
        async with self._session_factory() as session:
            return await load_default_quota(session)

    async def update_defaults(self, actor: AdminActor, quota: QuotaValues, request: Request | None = None) -> None:
        """保存系统默认配额，对没有覆盖值的用户立即生效；槽位数为 None 时清掉保存的值，改为按部署模式。

        调低槽位数不回收已经占着的槽位，只是不能再开。

        Raises:
            AdminForbiddenError: 没有 ``system.settings``。
            InvalidInputError: 数值越界。
        """
        actor_row = await load_actor(self._session_factory, actor.id, Permission.SYSTEM_SETTINGS)
        _validate(quota)
        now = now_millis()
        async with self._session_factory() as session:
            before = await load_default_quota(session)
            for key, value in _as_items(quota).items():
                stored = QUOTA_NOT_SET if value is None else str(value)
                await app_setting_dao.upsert_value(session, key, stored, now)
            detail = {"section": AUDIT_SECTION, **_audit_detail(before, quota)}
            await self._audit.record_in(
                session, AuditAction.SYSTEM_SETTINGS_UPDATE, actor=actor_row, detail=detail, request=request
            )
            await session.commit()
        logger.info("default quota updated: actor=%s", actor_row.id)

    async def get_user_quota(self, actor: AdminActor, target_user_id: int) -> UserQuotaView:
        """某个用户的默认值、覆盖值与生效值，以及操作者能不能改。

        Raises:
            AdminForbiddenError: 没有 ``system.settings``。
            AdminTargetNotFoundError: 账号不存在。
        """
        actor_row = await load_actor(self._session_factory, actor.id, Permission.SYSTEM_SETTINGS)
        async with self._session_factory() as session:
            target = await _load_target(session, target_user_id)
            default = await load_default_quota(session)
            fallback = self._quotas.fallback_slot_limit
            return UserQuotaView(
                default=default,
                override=await load_quota_override(session, target_user_id),
                effective=await load_quota(session, target_user_id),
                default_slot_limit=fallback if default.slot_limit is None else default.slot_limit,
                slot_limit=await self._quotas.load_slot_limit(session, target_user_id),
                can_edit=_can_edit(actor_row, target),
            )

    async def update_user_quota(
        self, actor: AdminActor, target_user_id: int, override: QuotaOverride, request: Request | None = None
    ) -> None:
        """保存某个用户的覆盖值；某一项为 None 时删除覆盖、改为跟随默认值。

        Raises:
            AdminForbiddenError: 没有 ``system.settings``，或目标等级不低于自己（owner 改自己除外）。
            AdminTargetNotFoundError: 账号不存在。
            InvalidInputError: 数值越界。
        """
        actor_row = await load_actor(self._session_factory, actor.id, Permission.SYSTEM_SETTINGS)
        async with self._session_factory() as session:
            target = await _load_target(session, target_user_id)
            if not _can_edit(actor_row, target):
                raise AdminForbiddenError("rank")
            _validate(override)
            before = await load_quota_override(session, target_user_id)
            now = now_millis()
            items = _as_items(override)
            for key, value in items.items():
                if value is not None:
                    await user_setting_dao.upsert_value(session, target_user_id, key, str(value), now)
            cleared = [key for key, value in items.items() if value is None]
            await user_setting_dao.delete_values(session, target_user_id, cleared)
            await self._audit.record_in(
                session,
                AuditAction.USER_QUOTA_UPDATE,
                actor=actor_row,
                target_user_id=target_user_id,
                detail=_audit_detail(before, override),
                request=request,
            )
            await session.commit()
        logger.info("user quota updated: actor=%s target=%s", actor_row.id, target_user_id)


async def _load_target(session: AsyncSession, target_user_id: int) -> AppUser:
    """
    Raises:
        AdminTargetNotFoundError: 账号不存在。
    """
    target = await user_dao.get_user(session, target_user_id)
    if target is None:
        raise AdminTargetNotFoundError(str(target_user_id))
    return target
