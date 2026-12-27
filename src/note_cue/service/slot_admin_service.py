"""管理端的槽位动作：查看、手动分配、回收、停用与启用、清除异常、重试、看实例日志，以及托管开关。

- 每个方法都用 ``load_actor(..., Permission.SLOT_MANAGE)`` 从库里重新读出操作者并校验权限（第一期硬约束 4）；
  托管开关在系统设置页，要的是 ``system.settings``。
- 槽位有占用者时，改动它的动作要求占用者就是操作者本人，或等级严格低于操作者；没有占用者的槽位不受限。
- 实例日志里有 QQ 号、昵称、消息摘要，属于用户内容：别人占用的槽位只有 owner 能看，每次查看都写审计。
- 只出元数据（硬约束 25）：不出 QQ 号、代理地址、口令。
"""

import logging
from collections import Counter
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request

from note_cue.consts.auth_consts import MAX_USERNAME_LENGTH, AuditAction, Permission, Role, UserStatus, outranks
from note_cue.consts.setting_consts import UserSettingKey
from note_cue.consts.slot_consts import (
    LEGACY_SLOT_ID,
    SLOT_INSTANCE_NAME,
    SlotFault,
    SlotReleaseReason,
    SlotState,
    SlotStep,
)
from note_cue.dao import qq_slot_dao, user_dao, user_setting_dao
from note_cue.dao.database import SessionFactory
from note_cue.dao.qq_slot_dao import SlotQueueRow
from note_cue.manager.password_hasher import PasswordHasher
from note_cue.model.orm import AppUser, QqSlot
from note_cue.service.audit_service import AuditService
from note_cue.service.errors import InvalidInputError
from note_cue.service.quota_service import QuotaService
from note_cue.service.slot_gateways import LlbotGatewayPool
from note_cue.service.slot_service import SlotOccupantChangedError, SlotService
from note_cue.service.system_settings_service import SystemSettingsService
from note_cue.service.tenant_runtime import TenantRegistry
from note_cue.service.totp_service import TotpService
from note_cue.service.user_admin_service import (
    AdminActor,
    AdminForbiddenError,
    AdminTargetNotFoundError,
    Reauth,
    load_actor,
    verify_reauth,
)

logger = logging.getLogger(__name__)

MAX_QUEUE_ROWS = 100
"""槽位页最多列出的排队人数；总人数另给。"""
RECLAIMABLE_STATES = frozenset({SlotState.ASSIGNED, SlotState.SUSPENDED})
"""可以手动回收的状态；分配失败的（``provisioning`` 带异常）也可以，见 ``_can_reclaim``。"""
CLEAN_STATES = frozenset({SlotState.FREE, SlotState.DISABLED})
"""没有任何人数据的状态：回收校验通过后才会到达。"""
RETRY_ACTIONS: dict[SlotFault, AuditAction] = {
    SlotFault.PROVISION_FAILED: AuditAction.SLOT_ASSIGN,
    SlotFault.RECLAIM_FAILED: AuditAction.SLOT_RECLAIM,
}
"""可以重试的异常，以及重试时记的审计动作。"""
HOSTED_SLOTS_AUDIT_SECTION = "hosted_slots"


class SlotTargetError(InvalidInputError):
    """手动分配的目标账号不存在、不是 active，或已占满可用的槽位数。"""


class SlotAssignRejectedError(InvalidInputError):
    """``SlotService`` 拒绝了分配（如目标的代理与边车不兼容）；消息可以直接展示，不含代理口令。"""


class SlotEgressRequiredError(InvalidInputError):
    """占用者配了代理而槽位不带边车：分配或清除异常会让 QQ 经服务器 IP 直连（硬约束 23）。"""


class SlotManifestFaultError(InvalidInputError):
    """槽位不在清单里：这个异常只由启动时的清单同步清除。"""


@dataclass(frozen=True, slots=True)
class SlotAdminRow:
    """槽位表的一行；``user_id`` 为空表示没有占用者。``can_*`` 决定页面显示哪些操作，服务端另有校验。"""

    slot_id: int
    service_name: str
    state: SlotState
    fault: SlotFault | None
    fault_step: SlotStep | None
    has_egress: bool
    is_reclaimable: bool
    user_id: int | None
    username: str
    nickname: str
    is_qq_online: bool
    qq_last_online_at: int | None
    assigned_at: int | None
    suspended_at: int | None
    ordinal: int | None = None
    """占用者的第几个 QQ；没有占用者时为空。"""
    occupant_slot_count: int = 0
    """占用者一共占着几个槽位。"""
    can_assign: bool = False
    can_reclaim: bool = False
    can_disable: bool = False
    can_enable: bool = False
    can_retry: bool = False
    can_clear_fault: bool = False
    can_view_logs: bool = False

    @property
    def is_orphaned_legacy(self) -> bool:
        """0 号槽位的原占用者已删除：不会自动处理，要人工处理。"""
        return self.slot_id == LEGACY_SLOT_ID and self.user_id is None


@dataclass(frozen=True, slots=True)
class SlotAdminOverview:
    """管理端槽位页的数据。"""

    slots: tuple[SlotAdminRow, ...]
    queue: tuple[SlotQueueRow, ...]
    queue_length: int


class SlotAdminService:
    """管理端槽位服务（单例）。"""

    def __init__(
        self,
        session_factory: SessionFactory,
        slots: SlotService,
        registry: TenantRegistry,
        audit: AuditService,
        hasher: PasswordHasher,
        totp: TotpService,
        gateways: LlbotGatewayPool,
        legacy_instance: str,
        quotas: QuotaService,
        system_settings: SystemSettingsService,
    ) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            slots: 槽位生命周期服务。
            registry: 取 QQ 是否在线。
            audit: 审计。
            hasher: 回收前校验操作者口令。
            totp: 回收前校验操作者的验证码。
            gateways: 取槽位的 LLBot 网关（看实例日志）。
            legacy_instance: 0 号槽位的实例名（``settings.llbot_instance``）；其他槽位固定为 ``default``。
            quotas: 取目标账号能占的槽位数。
            system_settings: 读写托管开关。
        """
        self._session_factory = session_factory
        self._slots = slots
        self._registry = registry
        self._audit = audit
        self._hasher = hasher
        self._totp = totp
        self._gateways = gateways
        self._legacy_instance = legacy_instance
        self._quotas = quotas
        self._system_settings = system_settings

    # ------------------------------------------------------------------ 查询

    async def overview(self, actor: AdminActor) -> SlotAdminOverview:
        """全部槽位与排队列表。

        Raises:
            AdminForbiddenError: 操作者没有 ``slot.manage``；以下各方法相同。
        """
        actor_row = await self._load_actor(actor)
        async with self._session_factory() as session:
            slots = await qq_slot_dao.list_slots(session)
            occupant_ids = {slot.user_id for slot in slots if slot.user_id is not None}
            occupants = {row.id: row for row in await user_dao.list_by_ids(session, occupant_ids)}
            queue = await qq_slot_dao.list_queue(session, MAX_QUEUE_ROWS)
            queue_length = await qq_slot_dao.queue_length(session)
        slot_counts = Counter(slot.user_id for slot in slots if slot.user_id is not None)
        rows = tuple(
            self._row(actor_row, slot, occupants.get(slot.user_id), slot_counts.get(slot.user_id, 0)) for slot in slots
        )
        return SlotAdminOverview(rows, tuple(queue), queue_length)

    async def find_target(self, actor: AdminActor, username: str) -> int:
        """按用户名找手动分配的目标，返回用户 id。

        Raises:
            SlotTargetError: 没有这个用户。
        """
        await self._load_actor(actor)
        name = username.strip()
        if not name or len(name) > MAX_USERNAME_LENGTH:
            raise SlotTargetError("username")
        async with self._session_factory() as session:
            target = await user_dao.get_by_username(session, name)
        if target is None:
            raise SlotTargetError("username")
        return target.id

    async def instance_logs(self, actor: AdminActor, slot_id: int, request: Request | None = None) -> list[str]:
        """LLBot 实例日志，只给页面显示：不写日志；审计只记谁看了哪个槽位，不记内容。

        Raises:
            AdminForbiddenError: 日志里有别人的内容，而操作者不是 owner。
            AdminTargetNotFoundError: 没有这个槽位。
            LlbotError: LLBot 不可用。
        """
        actor_row = await self._load_actor(actor)
        async with self._session_factory() as session:
            slot = await _load_slot(session, slot_id)
        if not _can_view_logs(actor_row, slot):
            raise AdminForbiddenError("slot_logs")
        gateway = await self._gateways.for_slot(slot_id)
        instance = self._legacy_instance if slot_id == LEGACY_SLOT_ID else SLOT_INSTANCE_NAME
        lines = await gateway.get_instance_logs(instance)
        # 审计写成功才把内容交出去；记的是拉取之前的占用者，权限也是按他判断的
        await self._audit.record(
            AuditAction.SLOT_LOGS_VIEW,
            actor=actor_row,
            target_user_id=slot.user_id,
            detail={"slot_id": slot_id},
            request=request,
        )
        return lines

    # ------------------------------------------------------------------ 动作

    async def assign(
        self, actor: AdminActor, slot_id: int, target_user_id: int, request: Request | None = None
    ) -> None:
        """手动分配空闲槽位；目标须是 active 且没有占满可用的槽位数。不看托管开关。

        Raises:
            AdminForbiddenError: 目标既不是操作者本人，等级也不低于操作者。
            AdminTargetNotFoundError: 没有这个槽位。
            SlotTargetError: 目标不符合条件。
            SlotEgressRequiredError: 目标配了代理而槽位不带边车。
            SlotAssignRejectedError: 目标的代理与边车不兼容，或检查之后槽位被别人占走。
            InvalidInputError: 槽位不空闲。
        """
        actor_row = await self._load_actor(actor)
        async with self._session_factory() as session:
            slot = await _load_slot(session, slot_id)
            target = await user_dao.get_user(session, target_user_id)
            if target is None:
                raise SlotTargetError("target")
            if not _can_operate(actor_row, target):
                raise AdminForbiddenError("rank")
            occupied_count = len(await qq_slot_dao.list_by_user(session, target.id))
            is_full = occupied_count >= await self._quotas.load_slot_limit(session, target.id)
            if target.status != UserStatus.ACTIVE or is_full:
                raise SlotTargetError("target")
            if not _can_assign(slot):
                raise InvalidInputError("slot is not free")
            if await _lacks_required_egress(session, slot, target.id):
                raise SlotEgressRequiredError(str(slot_id))
        try:
            await self._slots.assign(slot_id, target_user_id)
        except InvalidInputError as e:
            raise SlotAssignRejectedError(str(e)) from e
        await self._record(AuditAction.SLOT_ASSIGN, actor_row, slot_id, target_user_id, request)

    async def reclaim(
        self,
        actor: AdminActor,
        slot_id: int,
        reauth: Reauth,
        request: Request | None = None,
        *,
        expected_user_id: int | None,
    ) -> None:
        """手动回收，要求操作者重新输入口令（开了 TOTP 的加验证码）。对方的 QQ 登录会话随之清除，不能恢复。

        ``expected_user_id`` 是操作者在页面上看到的占用者（None 表示没有）：页面打开期间槽位可能已经换了人。

        Raises:
            SlotOccupantChangedError: 占用者已经换了。
            ReauthFailedError: 二次验证没通过。
            AdminForbiddenError: 占用者既不是操作者本人，等级也不低于操作者。
            AdminTargetNotFoundError: 没有这个槽位。
            InvalidInputError: 槽位不能回收。
        """
        actor_row = await self._load_actor(actor)
        await verify_reauth(self._hasher, self._totp, actor_row, reauth)
        slot = await self._load_operable_slot(actor_row, slot_id)
        if slot.user_id != expected_user_id:
            raise SlotOccupantChangedError(f"slot occupant changed, slot_id={slot_id}")
        if not _can_reclaim(slot):
            raise InvalidInputError("slot is not reclaimable")
        await self._slots.reclaim(slot_id, reason=SlotReleaseReason.ADMIN, expected_user_id=expected_user_id)
        await self._record(AuditAction.SLOT_RECLAIM, actor_row, slot_id, slot.user_id, request)

    async def disable(self, actor: AdminActor, slot_id: int, request: Request | None = None) -> None:
        """停用，只能从空闲停用。

        Raises:
            AdminTargetNotFoundError: 没有这个槽位。
            InvalidInputError: 槽位不是空闲。
        """
        await self._set_disabled(actor, slot_id, AuditAction.SLOT_DISABLE, request, is_disabled=True)

    async def enable(self, actor: AdminActor, slot_id: int, request: Request | None = None) -> None:
        """启用停用的槽位。

        Raises:
            AdminTargetNotFoundError: 没有这个槽位。
            InvalidInputError: 槽位不是停用，或是 0 号。
        """
        await self._set_disabled(actor, slot_id, AuditAction.SLOT_ENABLE, request, is_disabled=False)

    async def clear_fault(self, actor: AdminActor, slot_id: int, request: Request | None = None) -> None:
        """清掉异常。

        Raises:
            AdminForbiddenError: 占用者既不是操作者本人，等级也不低于操作者。
            AdminTargetNotFoundError: 没有这个槽位。
            SlotManifestFaultError: 异常是「不在清单里」。
            SlotEgressRequiredError: 占用者配了代理而槽位不带边车。
            InvalidInputError: 槽位没有异常。
        """
        actor_row = await self._load_actor(actor)
        slot = await self._load_operable_slot(actor_row, slot_id)
        if slot.fault == SlotFault.MANIFEST_MISSING:
            raise SlotManifestFaultError(str(slot_id))
        if slot.user_id is not None:
            async with self._session_factory() as session:
                if await _lacks_required_egress(session, slot, slot.user_id):
                    raise SlotEgressRequiredError(str(slot_id))
        if slot.fault is None or not await self._slots.clear_fault(slot_id):
            raise InvalidInputError("slot has no fault")
        await self._record(AuditAction.SLOT_FAULT_CLEAR, actor_row, slot_id, slot.user_id, request, fault=slot.fault)

    async def retry(self, actor: AdminActor, slot_id: int, request: Request | None = None) -> None:
        """重试失败的分配或回收；审计按重试的是哪一种记 ``slot.assign`` 或 ``slot.reclaim``。

        Raises:
            AdminForbiddenError: 占用者既不是操作者本人，等级也不低于操作者。
            AdminTargetNotFoundError: 没有这个槽位。
            InvalidInputError: 槽位没有可重试的异常。
        """
        actor_row = await self._load_actor(actor)
        slot = await self._load_operable_slot(actor_row, slot_id)
        action = _retry_action(slot)
        if action is None:
            raise InvalidInputError("slot has nothing to retry")
        await self._slots.retry(slot_id)
        await self._record(action, actor_row, slot_id, slot.user_id, request, is_retry=True)

    # ------------------------------------------------------------------ 托管开关

    async def is_hosted_slots_enabled(self, actor: AdminActor) -> bool:
        """是否允许用户申请托管槽位（系统设置页展示）；只反映开关本身，节点模式下它不起作用。

        Raises:
            AdminForbiddenError: 没有 ``system.settings``。
        """
        await load_actor(self._session_factory, actor.id, Permission.SYSTEM_SETTINGS)
        return await self._system_settings.is_hosted_slots_enabled()

    async def update_hosted_slots(self, actor: AdminActor, request: Request | None = None, *, is_enabled: bool) -> None:
        """打开或关闭托管槽位的申请并写审计；与现在相同时什么都不做。已分配的槽位与排队记录不受影响。

        Raises:
            AdminForbiddenError: 没有 ``system.settings``。
        """
        actor_row = await load_actor(self._session_factory, actor.id, Permission.SYSTEM_SETTINGS)
        if await self._system_settings.is_hosted_slots_enabled() == is_enabled:
            return
        await self._system_settings.set_hosted_slots_enabled(is_enabled)
        detail = {"section": HOSTED_SLOTS_AUDIT_SECTION, "is_hosted_slots_enabled": is_enabled}
        await self._audit.record(AuditAction.SYSTEM_SETTINGS_UPDATE, actor=actor_row, detail=detail, request=request)
        logger.info("hosted slots switched: actor=%s is_enabled=%s", actor_row.id, is_enabled)

    # ------------------------------------------------------------------ 内部

    async def _load_actor(self, actor: AdminActor) -> AppUser:
        return await load_actor(self._session_factory, actor.id, Permission.SLOT_MANAGE)

    async def _load_operable_slot(self, actor_row: AppUser, slot_id: int) -> QqSlot:
        """读出槽位；有占用者时按库里的当前角色校验等级。

        Raises:
            AdminForbiddenError: 占用者既不是操作者本人，等级也不低于操作者。
            AdminTargetNotFoundError: 没有这个槽位。
        """
        async with self._session_factory() as session:
            slot = await _load_slot(session, slot_id)
            occupant = await user_dao.get_user(session, slot.user_id) if slot.user_id is not None else None
        if not _can_operate(actor_row, occupant):
            raise AdminForbiddenError("rank")
        return slot

    async def _set_disabled(
        self, actor: AdminActor, slot_id: int, action: AuditAction, request: Request | None, *, is_disabled: bool
    ) -> None:
        actor_row = await self._load_actor(actor)
        slot = await self._load_operable_slot(actor_row, slot_id)
        can_change = _can_disable(slot) if is_disabled else _can_enable(slot)
        if not can_change or not await self._slots.set_disabled(slot_id, is_disabled=is_disabled):
            raise InvalidInputError(action.value)
        await self._record(action, actor_row, slot_id, None, request)

    async def _record(
        self,
        action: AuditAction,
        actor_row: AppUser,
        slot_id: int,
        target_user_id: int | None,
        request: Request | None,
        **detail: str | bool,
    ) -> None:
        await self._audit.record(
            action,
            actor=actor_row,
            target_user_id=target_user_id,
            detail={"slot_id": slot_id, **detail},
            request=request,
        )
        logger.info("admin %s: actor=%s slot_id=%d", action.value, actor_row.id, slot_id)

    def _row(
        self, actor_row: AppUser, slot: QqSlot, occupant: AppUser | None, occupant_slot_count: int
    ) -> SlotAdminRow:
        can_operate = _can_operate(actor_row, occupant)
        return SlotAdminRow(
            slot_id=slot.id,
            service_name=slot.service_name,
            state=SlotState(slot.state),
            fault=SlotFault(slot.fault) if slot.fault else None,
            fault_step=SlotStep(slot.fault_step) if slot.fault_step else None,
            has_egress=slot.has_egress,
            is_reclaimable=slot.is_reclaimable,
            user_id=slot.user_id,
            username=occupant.username if occupant is not None else "",
            nickname=occupant.nickname if occupant is not None else "",
            is_qq_online=slot.user_id is not None and self._registry.is_slot_online(slot.id),
            qq_last_online_at=slot.qq_last_online_at,
            assigned_at=slot.assigned_at,
            suspended_at=slot.suspended_at,
            ordinal=slot.ordinal,
            occupant_slot_count=occupant_slot_count,
            can_assign=_can_assign(slot),
            can_reclaim=can_operate and _can_reclaim(slot),
            can_disable=_can_disable(slot),
            can_enable=_can_enable(slot),
            can_retry=can_operate and _retry_action(slot) is not None,
            can_clear_fault=can_operate and slot.fault is not None and slot.fault != SlotFault.MANIFEST_MISSING,
            can_view_logs=_can_view_logs(actor_row, slot),
        )


async def _load_slot(session: AsyncSession, slot_id: int) -> QqSlot:
    """
    Raises:
        AdminTargetNotFoundError: 没有这个槽位。
    """
    slot = await qq_slot_dao.get_slot(session, slot_id)
    if slot is None:
        raise AdminTargetNotFoundError(str(slot_id))
    return slot


async def _lacks_required_egress(session: AsyncSession, slot: QqSlot, user_id: int) -> bool:
    """槽位不带边车，而用户配了代理。"""
    if slot.has_egress:
        return False
    stored = await user_setting_dao.list_values(session, user_id, {UserSettingKey.PROXY_URL})
    return bool(stored.get(UserSettingKey.PROXY_URL))


def _can_operate(actor_row: AppUser, occupant: AppUser | None) -> bool:
    if occupant is None or occupant.id == actor_row.id:
        return True
    return outranks(Role(actor_row.role), Role(occupant.role))


def _can_view_logs(actor_row: AppUser, slot: QqSlot) -> bool:
    if actor_row.role == Role.OWNER:
        return True
    if slot.user_id is not None:
        return slot.user_id == actor_row.id
    # 占用者被删后、清理完成前，日志里还是他的内容；0 号不会自动清理，没有占用者时也一样
    return slot.id != LEGACY_SLOT_ID and slot.state in CLEAN_STATES


def _can_assign(slot: QqSlot) -> bool:
    return slot.id != LEGACY_SLOT_ID and slot.state == SlotState.FREE and slot.fault is None


def _can_disable(slot: QqSlot) -> bool:
    return _can_assign(slot)


def _can_enable(slot: QqSlot) -> bool:
    return slot.id != LEGACY_SLOT_ID and slot.state == SlotState.DISABLED and slot.fault is None


def _can_reclaim(slot: QqSlot) -> bool:
    is_failed_provision = slot.state == SlotState.PROVISIONING and slot.fault is not None
    return (
        slot.is_reclaimable and slot.id != LEGACY_SLOT_ID and (slot.state in RECLAIMABLE_STATES or is_failed_provision)
    )


def _retry_action(slot: QqSlot) -> AuditAction | None:
    return RETRY_ACTIONS.get(SlotFault(slot.fault)) if slot.fault else None
