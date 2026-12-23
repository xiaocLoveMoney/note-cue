"""LLBot 槽位的生命周期：清单同步、开通与排队、分配、暂停、恢复、回收。

规范见 ``CONTRACT-P2.md``「状态机」。几条贯穿全文件的规则：

- 状态切换一律是带条件的 UPDATE；分配、暂停、恢复、回收全程持有 ``LlbotGatewayPool.slot_lock``。
  它不可重入：持锁时可以调出口服务的 ``write_for_slot`` 等三个方法，不能调 ``on_proxy_changed`` 与 ``retry_pending``。
- 分配与回收在后台执行，每一步都有时限；失败时槽位停在原状态并标上异常与出错的步骤，等管理员处理。
- 进程退出时中断的流程（``provisioning`` / ``reclaiming`` 且没有异常）由 ``reconcile`` 从头续跑，每一步都可以重做。
"""

import asyncio
import logging
import secrets
from collections.abc import AsyncIterator, Callable, Collection, Coroutine, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from functools import partial
from pathlib import Path
from types import EllipsisType
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.clock import now_millis
from note_cue.config import Settings
from note_cue.consts.auth_consts import AuditAction, UserStatus
from note_cue.consts.llbot_consts import LlbotInstancePhase
from note_cue.consts.notify_consts import MAIL_SUBJECT_TAG
from note_cue.consts.qq_consts import QQ_DEFAULT_NAME
from note_cue.consts.qq_device_consts import NT_PROTOCOL_PACKAGE
from note_cue.consts.setting_consts import UserSettingKey
from note_cue.consts.slot_consts import (
    LEGACY_SLOT_ID,
    NODE_SLOT_LIMIT,
    SLOT_CONVERGE_CONCURRENCY,
    SLOT_INSTANCE_NAME,
    SLOT_ONEBOT_TOKEN_BYTES,
    SLOT_ONEBOT_WS_HOST,
    SLOT_ONEBOT_WS_PORT,
    SLOT_POLICY_OFF,
    SLOT_READY_TIMEOUT_SECONDS,
    SLOT_RECLAIM_NOTICE_DAYS,
    SidecarState,
    SlotFault,
    SlotReleaseReason,
    SlotRequestOutcome,
    SlotState,
    SlotStep,
)
from note_cue.consts.time_consts import MILLIS_PER_DAY, MILLIS_PER_SECOND
from note_cue.dao import app_setting_dao, qq_slot_dao, user_dao, user_qq_dao, user_setting_dao
from note_cue.dao.database import SessionFactory
from note_cue.dao.errors import DAOError
from note_cue.manager import mailer
from note_cue.manager.egress_sidecar import SidecarConfigError, remove_config
from note_cue.manager.llbot_client import LlbotClient, LlbotError, LlbotGateway, LlbotInstanceNotFoundError
from note_cue.manager.mailer import MailError, build_plain_mail
from note_cue.manager.secret_box import SecretBox
from note_cue.manager.slot_files import SlotFilesError, has_user_data, wipe_user_data
from note_cue.manager.slot_manifest import SlotSpec
from note_cue.model.orm import AppUser, QqSlot
from note_cue.service.account_ports import AccountLifecycleHooks
from note_cue.service.audit_service import AuditService
from note_cue.service.errors import InvalidInputError, ServiceError
from note_cue.service.qq_token_service import QqTokenService
from note_cue.service.quota_service import QuotaService
from note_cue.service.sanitizer import mask_id
from note_cue.service.slot_egress_service import SlotEgressService
from note_cue.service.slot_gateways import LlbotGatewayPool
from note_cue.service.system_settings_service import SystemSettingsService
from note_cue.service.tenant_runtime import TenantRegistry

logger = logging.getLogger(__name__)

Clock = Callable[[], int]

STEP_TIMEOUT_SECONDS = 60
"""单个步骤的总时限，兜住各步骤自己的时限（最长的是停止实例，40 秒）。"""
QUEUE_SCAN_LIMIT = 1000
"""一次最多看多少个排队的人；排在前面的人可能因为需要边车而暂时分不到。"""
OCCUPIED_STATES = (SlotState.PROVISIONING, SlotState.ASSIGNED, SlotState.SUSPENDED)
"""可以进入回收的状态。"""
HALTED_PHASES = frozenset({LlbotInstancePhase.STOPPED, LlbotInstancePhase.STOPPING})
IN_PROGRESS_STATES = (SlotState.PROVISIONING, SlotState.RECLAIMING)
UNUSABLE_SIDECAR_STATES = frozenset(
    {SidecarState.STARTING, SidecarState.NO_CONFIG, SidecarState.INVALID_CONFIG, SidecarState.FIREWALL_ERROR}
)
"""写完配置后不该出现的边车状态：配置没有生效。其余异常状态是「已生效，代理不可用」，边车断网，流程照常继续。"""
PLUGIN_ACTIVE = "active"
DETAIL_SLOT_ID = "slot_id"
DETAIL_STAGE = "stage"
DETAIL_REASON = "reason"
DATE_FORMAT = "%Y-%m-%d"
RECLAIM_MAIL_SUBJECT = f"{MAIL_SUBJECT_TAG} 你的 QQ 槽位即将被回收"
RECLAIM_MAIL_BODY = (
    "你好 {name}：\n\n你的 QQ 接入「{account}」因长期未使用已暂停，预计在 {date} 之后回收。\n\n"
    "回收会清除这个槽位里的 QQ 登录会话与 Auth Token 文件，已整理好的事务不受影响。"
    "想继续使用，请在此之前登录看板，在「QQ 接入」页点「恢复」。\n"
)
MAIL_POSITION = "第 {ordinal} 个位置"
MAIL_ACCOUNT = "{name}（{masked_id}，{position}）"


class ReclaimStage(StrEnum):
    """审计 ``slot.reclaim`` 的 ``detail.stage``。"""

    NOTICE = "notice"
    """已通知用户即将回收。"""
    STARTED = "started"
    """进入回收，此时记录里还有占用者的名字。"""
    FINISHED = "finished"


class SlotOperationError(ServiceError, LlbotError):
    """槽位的某一步没有完成；``step`` 是出错的步骤，原因在 ``__cause__``。

    同时是 ``LlbotError``：对页面来说就是「LLBot 暂时不可用，稍后再试」。
    """

    def __init__(self, slot_id: int, step: SlotStep) -> None:
        super().__init__(f"slot step failed, slot_id={slot_id}, step={step.value}")
        self.slot_id = slot_id
        self.step = step

    @property
    def is_egress_failure(self) -> bool:
        """是否因为出口配置没写进去或没有生效；页面据此提示检查代理，而不是「LLBot 不可用」。"""
        return self.step in (SlotStep.WRITE_EGRESS, SlotStep.EGRESS_APPLY)


class SlotOccupantChangedError(InvalidInputError):
    """操作者打开页面之后槽位换了占用者，要刷新后重新确认。"""


class SlotBusyError(ServiceError):
    """槽位正在被别的流程处理（暂停、恢复、回收、同步代理），稍后再试。"""


class HostedSlotsClosedError(ServiceError):
    """管理员没有开放托管槽位的申请（``SystemSettingsService.is_slot_request_open`` 为假）。"""


class SlotNotFreshError(ServiceError):
    """槽位里还有上一个占用者的数据，或协议插件没有启用。"""


SlotLifecycleHooks = AccountLifecycleHooks
"""账号服务调用的钩子，``SlotService`` 实现它；定义在 ``account_ports``，这里保留原来的名字。"""


@dataclass(frozen=True, slots=True)
class UserSlotView:
    """用户自己的槽位状态，``/qq`` 页面按它分支。

    Attributes:
        slot_id: 槽位编号；没有槽位为 None。
        state: 槽位状态；没有槽位为 None。
        has_fault: 槽位是否异常（页面只显示「维护中」，不出异常类别）。
        has_egress: 是否带边车。
        queue_position: 排队位置，从 1 开始；没在排队为 None。
        queue_length: 排队总人数。
        reclaim_at: 已发回收通知时的预计回收时间；没有通知过为 None。
        ordinal: 在用户名下的位置，地址参数 ``slot`` 用它；没有槽位为 None。
        user_qq_id: 登录过的 QQ 档案，只在服务端内部用；还没登录为 None。
        is_token_sync_pending: Auth Token 是否还没下发成功。
    """

    slot_id: int | None = None
    state: SlotState | None = None
    has_fault: bool = False
    has_egress: bool = False
    queue_position: int | None = None
    queue_length: int = 0
    reclaim_at: int | None = None
    ordinal: int | None = None
    user_qq_id: int | None = None
    is_token_sync_pending: bool = False

    @property
    def has_slot(self) -> bool:
        """是否占着槽位（任何状态）。"""
        return self.slot_id is not None

    @property
    def is_legacy(self) -> bool:
        """是否 0 号槽位（显示「LLBot 管理口令」卡片）。"""
        return self.slot_id == LEGACY_SLOT_ID


@dataclass(frozen=True, slots=True)
class UserSlotsView:
    """用户的全部槽位与申请情况，QQ 列表页用。

    Attributes:
        slots: 占着的槽位，按位置升序。
        limit: 最多能占几个。已有的可以比它多（管理员调低过）。
        is_request_open: 站点是否开放申请；节点模式总是开放。
        queue_position: 排队位置，从 1 开始；没在排队为 None。
        queue_length: 排队总人数。
    """

    slots: tuple[UserSlotView, ...]
    limit: int
    is_request_open: bool
    queue_position: int | None = None
    queue_length: int = 0

    @property
    def can_request(self) -> bool:
        """现在能不能再申请一个。"""
        return self.is_request_open and self.queue_position is None and len(self.slots) < self.limit


@dataclass(frozen=True, slots=True)
class UserSlotMeta:
    """管理端用户列表要的槽位元数据；QQ 是否在线由调用方从 ``TenantRegistry`` 取。"""

    has_slot: bool = False
    slot_id: int | None = None
    state: SlotState | None = None
    fault: SlotFault | None = None
    qq_last_online_at: int | None = None
    ordinal: int | None = None


@dataclass(frozen=True, slots=True)
class ManifestSyncReport:
    """清单同步的结果，各项是槽位编号。

    Attributes:
        added: 新插入的。
        updated: 已存在、按清单刷新过的。
        removed: 清单里没有且无人占用、已删除的。
        missing: 清单里没有但仍有占用者（或正在处理）、标了 ``manifest_missing`` 的。
        recovered: 重新出现在清单里、清掉 ``manifest_missing`` 的。
        egress_removed: 占用者配了代理而边车没了、标了 ``egress_removed`` 的。
    """

    added: tuple[int, ...] = ()
    updated: tuple[int, ...] = ()
    removed: tuple[int, ...] = ()
    missing: tuple[int, ...] = ()
    recovered: tuple[int, ...] = ()
    egress_removed: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class InactivityReport:
    """一次不活跃检查的结果，各项是槽位编号。"""

    suspended: tuple[int, ...] = ()
    warned: tuple[int, ...] = ()
    reclaimed: tuple[int, ...] = ()


class SlotService:
    """槽位生命周期服务（单例），实现 ``SlotLifecycleHooks``。"""

    def __init__(
        self,
        session_factory: SessionFactory,
        settings: Settings,
        box: SecretBox,
        gateways: LlbotGatewayPool,
        egress: SlotEgressService,
        registry: TenantRegistry,
        audit: AuditService,
        system_settings: SystemSettingsService,
        clock: Clock = now_millis,
        *,
        quotas: QuotaService,
        tokens: QqTokenService,
    ) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            settings: 槽位数据目录的根。
            box: 系统级 ``SecretBox``，加密 OneBot token。
            gateways: 槽位网关池。
            egress: 槽位出口代理。
            registry: 用户运行时的登记处。
            audit: 审计。
            system_settings: 不活跃策略与系统 SMTP。
            clock: 当前毫秒时间戳，便于测试。
            quotas: 每个账号可占的槽位数。
            tokens: 分配完成后下发 Auth Token，核对时重试。
        """
        self._session_factory = session_factory
        self._settings = settings
        self._box = box
        self._gateways = gateways
        self._egress = egress
        self._registry = registry
        self._audit = audit
        self._system_settings = system_settings
        self._clock = clock
        self._quotas = quotas
        self._tokens = tokens
        self._tasks: set[asyncio.Task[None]] = set()
        self._claim_lock = asyncio.Lock()

    async def sync_manifest(self, specs: Sequence[SlotSpec]) -> ManifestSyncReport:
        """把槽位清单同步进库，启动时在建运行时之前调用一次；全部改动在一个事务里。

        Args:
            specs: 0 号槽位（``legacy_slot_spec``）加清单里的全部槽位。

        Raises:
            DAOError: 读写库失败。
        """
        now = self._clock()
        added, updated, removed, missing, recovered, unprotected = [], [], [], [], [], []
        dirty_ids = await self._find_dirty_new_slots(specs)
        async with self._session_factory() as session:
            existing = {slot.id: slot for slot in await qq_slot_dao.list_slots(session)}
            for spec in specs:
                slot = existing.get(spec.id)
                if slot is None and spec.id == LEGACY_SLOT_ID:
                    occupant_id = None if self._settings.node_mode else await _legacy_occupant(session)
                    await qq_slot_dao.insert_legacy_slot(session, spec, occupant_id, now)
                    added.append(spec.id)
                    continue
                is_unprotected = slot is not None and await _loses_required_egress(session, slot, spec)
                await self._drop_stale_egress_config(slot, spec)
                new_state = SlotState.RECLAIMING if spec.id in dirty_ids else SlotState.FREE
                await qq_slot_dao.upsert_from_spec(session, spec, now, new_state=new_state)
                if slot is not None and slot.user_id is not None and spec.has_egress and not slot.has_egress:
                    # 新带上的边车还没有配置，处于断网状态：由 retry_pending 写好再启动实例
                    await qq_slot_dao.set_proxy_sync_pending(session, spec.id, True, now)
                (added if slot is None else updated).append(spec.id)
                if slot is not None and spec.id == LEGACY_SLOT_ID and self._settings.node_mode:
                    await self._unbind_legacy(session, slot, now)
                if slot is not None and slot.fault == SlotFault.MANIFEST_MISSING:
                    await qq_slot_dao.clear_fault(session, spec.id, now)
                    recovered.append(spec.id)
                if slot is not None and is_unprotected:
                    await self._mark_fault(session, slot, SlotFault.EGRESS_REMOVED, now)
                    unprotected.append(spec.id)
            listed = {spec.id for spec in specs} | {LEGACY_SLOT_ID}
            for slot in (slot for slot_id, slot in existing.items() if slot_id not in listed):
                if await qq_slot_dao.delete_unassigned(session, slot.id):
                    removed.append(slot.id)
                    continue
                missing.append(slot.id)
                if slot.fault != SlotFault.MANIFEST_MISSING:
                    await self._mark_fault(session, slot, SlotFault.MANIFEST_MISSING, now)
            await session.commit()
        report = ManifestSyncReport(*(tuple(ids) for ids in (added, updated, removed, missing, recovered, unprotected)))
        logger.info("slot manifest synced: %s", report)
        return report

    @staticmethod
    async def _unbind_legacy(session: AsyncSession, slot: QqSlot, now: int) -> None:
        """节点模式不用 0 号槽位：解绑并停用，之后不建运行时。原来登录的 QQ 只留历史。"""
        if slot.user_qq_id is not None:
            await user_qq_dao.mark_all_left(session, slot.user_qq_id, now)
        if await qq_slot_dao.unbind_legacy_slot(session, now):
            logger.info("node mode does not use slot 0, unbound")

    async def _find_dirty_new_slots(self, specs: Sequence[SlotSpec]) -> set[int]:
        """清单里新出现、数据目录里却有用户数据的槽位：要先走一遍回收才能分配。无法判断时按有残留处理。"""
        async with self._session_factory() as session:
            known = {slot.id for slot in await qq_slot_dao.list_slots(session)}
        dirty = set()
        for spec in specs:
            if spec.id in known or spec.id == LEGACY_SLOT_ID:
                continue
            try:
                is_dirty = await self._has_user_data(spec.data_dir)
            except SlotFilesError as e:
                logger.error("cannot inspect new slot, reclaiming it first, slot_id=%d: %s", spec.id, e)
                is_dirty = True
            if is_dirty:
                logger.warning("new slot holds user data, reclaiming it first, slot_id=%d", spec.id)
                dirty.add(spec.id)
        return dirty

    async def _has_user_data(self, data_dir: Path) -> bool:
        return await asyncio.to_thread(has_user_data, data_dir, data_root=self._settings.slot_data_root)

    @staticmethod
    async def _drop_stale_egress_config(slot: QqSlot | None, spec: SlotSpec) -> None:
        """槽位不再用的边车目录、没有占用者的槽位新带上的边车目录里，都不能留着以前的代理口令。

        没有配置文件就是断网，误删也不会让 QQ 直连。删不掉只记日志，不挡启动。
        """
        old_dir = None if slot is None or slot.egress_dir is None else Path(slot.egress_dir)
        if old_dir == spec.egress_dir:
            return
        has_occupant = slot is not None and slot.user_id is not None
        for egress_dir in (old_dir, None if has_occupant else spec.egress_dir):
            if egress_dir is None:
                continue
            try:
                await asyncio.to_thread(remove_config, egress_dir)
            except SidecarConfigError:
                logger.exception("cannot remove stale egress config, slot_id=%d", spec.id)

    # ---------- 用户自己的操作 ----------

    async def views_for_user(self, user_id: int) -> UserSlotsView:
        """用户的全部槽位、可占的个数与排队位置。

        Raises:
            DAOError: 读库失败。
        """
        async with self._session_factory() as session:
            slots = await qq_slot_dao.list_by_user(session, user_id)
            limit = await self._quotas.load_slot_limit(session, user_id)
            queue_position = await qq_slot_dao.queue_position(session, user_id)
            queue_length = await qq_slot_dao.queue_length(session)
        return UserSlotsView(
            slots=tuple([await self._to_view(slot, queue_length) for slot in slots]),
            limit=limit,
            is_request_open=await self._system_settings.is_slot_request_open(),
            queue_position=queue_position,
            queue_length=queue_length,
        )

    async def view_for_user(self, user_id: int, ordinal: int | None = None) -> UserSlotView:
        """用户某个槽位的状态，与排队位置。

        Args:
            user_id: 用户。
            ordinal: 槽位的位置；None 表示位置最小的那个。这个位置上没有槽位时 ``has_slot`` 为假。

        Raises:
            DAOError: 读库失败。
        """
        async with self._session_factory() as session:
            slot = await _find_slot(session, user_id, ordinal)
            queue_length = await qq_slot_dao.queue_length(session)
            if slot is None:
                position = await qq_slot_dao.queue_position(session, user_id)
                return UserSlotView(queue_position=position, queue_length=queue_length)
        return await self._to_view(slot, queue_length)

    async def _to_view(self, slot: QqSlot, queue_length: int) -> UserSlotView:
        reclaim_at = None
        if slot.state == SlotState.SUSPENDED and slot.reclaim_warned_at is not None:
            policy = await self._system_settings.get_slot_policy()
            reclaim_at = _reclaim_at(slot.suspended_at, slot.reclaim_warned_at, policy.reclaim_days)
        return UserSlotView(
            slot_id=slot.id,
            state=SlotState(slot.state),
            has_fault=slot.fault is not None,
            has_egress=slot.has_egress,
            queue_length=queue_length,
            reclaim_at=reclaim_at,
            ordinal=slot.ordinal,
            user_qq_id=slot.user_qq_id,
            is_token_sync_pending=slot.is_token_sync_pending,
        )

    async def request_slot(self, user_id: int) -> SlotRequestOutcome:
        """开通一个：先排到队尾，再按队列顺序分配；轮到自己时在后台准备槽位，否则留在队列里。

        已占满可占的个数时返回 ``ALREADY_HAS_SLOT``，不排队。

        Raises:
            HostedSlotsClosedError: 站点没有开放申请；节点模式不受限。
            InvalidInputError: 保存的代理与槽位边车不兼容，信息可直接展示；此时不排队也不占槽位。
            DAOError: 读写库失败。
        """
        if not await self._system_settings.is_slot_request_open():
            raise HostedSlotsClosedError("hosted slots are not open for requests")
        async with self._session_factory() as session:
            if not await self._has_room(session, user_id):
                return SlotRequestOutcome.ALREADY_HAS_SLOT
        await self._check_proxy(user_id)
        # 在分配锁里再看一次：等锁期间可能刚占满，此时排队就永远等不到
        async with self._claim_lock, self._session_factory() as session:
            if not await self._has_room(session, user_id):
                return SlotRequestOutcome.ALREADY_HAS_SLOT
            await qq_slot_dao.enqueue_request(session, user_id, self._clock())
            await session.commit()
        await self.process_queue()
        async with self._session_factory() as session:
            is_waiting = await qq_slot_dao.queue_position(session, user_id) is not None
        return SlotRequestOutcome.QUEUED if is_waiting else SlotRequestOutcome.ASSIGNED

    async def cancel_request(self, user_id: int) -> bool:
        """取消排队，已有的槽位不受影响；本来就没排队，或已经轮到（槽位在准备中）时返回 False。

        Raises:
            DAOError: 读写库失败。
        """
        async with self._claim_lock, self._session_factory() as session:
            is_deleted = await qq_slot_dao.delete_request(session, user_id)
            await session.commit()
        return is_deleted

    async def release(self, user_id: int, ordinal: int) -> None:
        """用户主动释放自己的一个槽位：标为回收中并停掉运行时，清理排进后台执行。排着队的话一并取消。

        Raises:
            InvalidInputError: 这个位置上没有槽位，或槽位不能回收（0 号、已在回收）。
            DAOError: 读写库失败。
        """
        async with self._session_factory() as session:
            slot = await qq_slot_dao.get_by_ordinal(session, user_id, ordinal)
        if slot is None:
            raise InvalidInputError("user has no slot at this position")
        await self.reclaim(slot.id, reason=SlotReleaseReason.USER_REQUEST, expected_user_id=user_id)

    async def resume(self, user_id: int, ordinal: int | None = None) -> None:
        """恢复暂停的槽位：写好出口配置、启动实例、重建运行时，完成后返回。

        Args:
            user_id: 用户。
            ordinal: 槽位的位置；None 表示位置最小的那个。

        Raises:
            InvalidInputError: 用户没有处于暂停状态的槽位。
            SlotBusyError: 槽位正在被处理，例如上一次恢复还没结束；不排队等，否则重复点击会反复启停实例。
            SlotOperationError: 某一步失败或超时；槽位仍是暂停状态，可以再试。
            DAOError: 读写库失败。
        """
        async with self._session_factory() as session:
            found = await _find_slot(session, user_id, ordinal)
        if found is None:
            raise InvalidInputError("user has no slot to resume")
        if self._gateways.slot_lock(found.id).locked():
            raise SlotBusyError(f"slot is busy, slot_id={found.id}")
        async with self._gateways.slot_lock(found.id):
            slot = await self._load(found.id)
            if slot is None or slot.user_id != user_id or slot.state != SlotState.SUSPENDED or slot.fault is not None:
                raise InvalidInputError("slot is not suspended")
            try:
                await self._bring_up_suspended(slot, user_id)
            except SlotOperationError as e:
                self._log_failure(e)
                await self._stop_quietly(slot.id)
                raise
            if not await self._finish(slot.id, user_id, SlotState.SUSPENDED, AuditAction.SLOT_RESUME):
                await self._stop_quietly(slot.id)
                raise InvalidInputError("slot is no longer suspended")
            if slot.is_token_sync_pending:
                # 暂停期间换过 Token：立即下发，不等下一次 reconcile
                await self._push_token(slot.id)
            await self._start_runtime(slot.id, user_id)

    # ---------- 账号服务的钩子 ----------

    async def release_for_user(self, user_id: int, *, reason: SlotReleaseReason) -> None:
        """离开队列、槽位标为回收中并停掉运行时，真正的回收在后台；0 号槽位只退出 QQ、停实例并停用。

        已经在回收的槽位保持原样。

        Raises:
            DAOError: 读写库失败，此时什么都没有改。
        """
        async with self._session_factory() as session:
            await qq_slot_dao.delete_request(session, user_id)
            slots = await qq_slot_dao.list_by_user(session, user_id)
            released_ids = [slot.id for slot in slots if await self._begin_release(session, slot, reason)]
            await session.commit()
        await self._registry.stop_user(user_id)
        for slot in slots:
            # 刚开始启动、内存里还看不到的运行时，按槽位编号等它启动完再停
            await self._registry.stop(slot.id)
        for slot_id in released_ids:
            self._spawn_release(slot_id, reason)

    async def on_user_disabling(self, session: AsyncSession, user_id: int) -> None:
        """槽位没有必须与禁用账号同一事务的写入：暂停要访问 LLBot，放在提交之后的 ``on_user_disabled``。"""

    async def on_user_disabled(self, user_id: int) -> None:
        """账号被禁用：停掉全部运行时，全部槽位暂停；没有槽位时什么都不做。0 号槽位只停运行时，不暂停。

        各槽位同时处理，互不影响。停实例失败时不抛异常（账号已经禁用成功），由 ``reconcile`` 重试。
        """
        # 先按内存停：读库失败时也停得掉
        await self._registry.stop_user(user_id)
        try:
            async with self._session_factory() as session:
                slots = await qq_slot_dao.list_by_user(session, user_id)
        except DAOError as e:
            logger.warning("slot of disabled user not suspended, user_id=%d, error=%s", user_id, type(e).__name__)
            return
        # 下发 Token 与暂停用同一把槽位锁：不叫停的话要等它超时，实例在此期间一直在线
        self._tokens.interrupt([slot.id for slot in slots])
        await asyncio.gather(*(self._suspend_disabled(slot, user_id) for slot in slots))

    async def _suspend_disabled(self, slot: QqSlot, user_id: int) -> None:
        """暂停被禁用的用户的一个槽位；任何失败都只记日志，不能连累他的其他槽位。"""
        try:
            await self._registry.stop(slot.id)
            if _is_suspendable(slot):
                await self.suspend(slot.id)
        except (SlotOperationError, InvalidInputError, DAOError) as e:
            logger.warning(
                "slot of disabled user not suspended, user_id=%d, slot_id=%d, error=%s",
                user_id,
                slot.id,
                type(e).__name__,
            )
        except Exception:
            logger.exception("slot of disabled user not suspended, user_id=%d, slot_id=%d", user_id, slot.id)

    async def on_owner_transferred(self, from_user_id: int, to_user_id: int) -> None:
        """在后台按新角色重写双方全部槽位的出口配置：原 owner 的 ``allow_private=1`` 不能继续有效。

        放在后台：要等槽位锁与边车生效，不该让转让的请求一直等。
        进程中途退出时由下次启动的 ``start_background_sync`` 补上。
        """
        for user_id in (from_user_id, to_user_id):
            self._spawn(partial(self._egress.on_role_changed, user_id), f"slot-egress-role-{user_id}")

    def start_background_converge(self) -> None:
        """启动时、清单同步之后立即核对一次实例，不等定时器：不该运行的（例如已经失去边车的）马上停掉。"""
        self._spawn(self.converge_instances, "slot-converge-startup")

    def start_background_sync(self) -> None:
        """启动时在后台续跑中断的流程，再把已保存的代理同步到槽位：第一期就保存过代理的用户不必重新保存一次。"""

        async def sync() -> None:
            await self.reconcile()
            await self._egress.sync_saved()

        self._spawn(sync, "slot-sync-startup")

    # ---------- 调度 ----------

    async def process_queue(self) -> int:
        """按排队顺序分配空闲槽位，返回这次开始分配的个数；每人每次排队只分一个。

        站点没有开放申请时不分配，排队保留。配了代理的用户只分带边车的槽位，分不到就继续排队，不挡后面的人。
        已占满的用户（排队期间上限被调低）不再有机会分到，直接移出队列。

        Raises:
            DAOError: 读写库失败。
        """
        started: list[tuple[int, int]] = []
        if not await self._system_settings.is_slot_request_open():
            return 0
        async with self._claim_lock:
            async with self._session_factory() as session:
                states = await qq_slot_dao.list_by_state(session, {SlotState.FREE})
                waiting = await qq_slot_dao.next_requests(session, QUEUE_SCAN_LIMIT) if states else []
            # 没有边车的排在前面：把带边车的留给需要代理的人
            free = sorted((s for s in states if _is_free(s)), key=lambda s: (s.has_egress, s.id))
            for user_id in waiting:
                if not free:
                    break
                if await self._drop_request_if_full(user_id):
                    continue
                claimed = await self._claim_first(free, user_id)
                if claimed is not None:
                    free.remove(claimed)
                    started.append((claimed.id, user_id))
        for slot_id, user_id in started:
            self._spawn_provision(slot_id, user_id)
        return len(started)

    async def run_inactivity(self) -> InactivityReport:
        """每天一次：暂停长期不活跃的槽位、发回收通知、回收到期的；单个槽位失败只记日志，下次再试。

        Raises:
            DAOError: 读槽位列表或策略失败。
        """
        policy = await self._system_settings.get_slot_policy()
        now = self._clock()
        async with self._session_factory() as session:
            slots = await qq_slot_dao.list_by_state(session, {SlotState.ASSIGNED, SlotState.SUSPENDED})
            users = await user_dao.list_by_ids(session, {slot.user_id for slot in slots if slot.user_id is not None})
        occupants = {user.id: user for user in users}
        suspended, warned, reclaimed = [], [], []
        for slot in slots:
            user = occupants.get(slot.user_id) if slot.user_id is not None else None
            if user is None or slot.fault is not None or slot.id == LEGACY_SLOT_ID or not slot.is_reclaimable:
                continue
            try:
                if slot.state == SlotState.ASSIGNED:
                    if _is_idle(slot, user, policy.idle_days, now):
                        await self.suspend(slot.id)
                        suspended.append(slot.id)
                elif policy.reclaim_days != SLOT_POLICY_OFF:
                    due = _reclaim_at(slot.suspended_at, slot.reclaim_warned_at, policy.reclaim_days)
                    if due is None and await self._warn_reclaim(slot, user, policy.reclaim_days, now):
                        warned.append(slot.id)
                    elif due is not None and now >= due:
                        await self.reclaim(slot.id, reason=SlotReleaseReason.INACTIVE)
                        reclaimed.append(slot.id)
            except (SlotOperationError, InvalidInputError, DAOError):
                logger.exception("slot inactivity check failed, slot_id=%d", slot.id)
        report = InactivityReport(tuple(suspended), tuple(warned), tuple(reclaimed))
        logger.info("slot inactivity checked: %s", report)
        return report

    async def reconcile(self) -> None:
        """把槽位带回一致的状态；单项失败只记日志，下次再试。

        续跑进程重启时中断的分配与回收；回收没有占用者的槽位；补做没做成的暂停（占用者已被禁用）；停掉失去边车的实例
        （占用者配了代理，继续运行会经服务器 IP 直连）；补建没起来的运行时；重试代理同步与 Auth Token 下发。

        Raises:
            DAOError: 读槽位列表失败。
        """
        async with self._session_factory() as session:
            slots = await qq_slot_dao.list_slots(session)
            users = await user_dao.list_by_ids(session, {slot.user_id for slot in slots if slot.user_id is not None})
        disabled = {user.id for user in users if user.status != UserStatus.ACTIVE}
        for slot in slots:
            try:
                await self._reconcile_slot(slot, is_user_disabled=slot.user_id in disabled)
            except Exception:
                logger.exception("slot reconcile failed, slot_id=%d", slot.id)
        try:
            await self._egress.retry_pending()
        except Exception:
            logger.exception("slot proxy sync retry failed")
        try:
            await self._tokens.retry_pending()
        except Exception:
            logger.exception("slot auth token sync retry failed")

    async def converge_instances(self) -> None:
        """让每个槽位的实例与库里的状态一致：该停的停掉，该运行却停着的启动。0 号槽位不管；单个失败只记日志。

        实例一律不自动启动（``autostart`` 为假），容器重启后由这里决定要不要启动。这样暂停、禁用的槽位不会随容器重启
        重新上线，失去边车的槽位也不会先经服务器 IP 直连再被停掉；代价是正常槽位的 QQ 要等下一次核对才上线。

        Raises:
            DAOError: 读槽位列表失败。
        """
        async with self._session_factory() as session:
            slots = await qq_slot_dao.list_slots(session)
        limit = asyncio.Semaphore(SLOT_CONVERGE_CONCURRENCY)

        async def converge(slot: QqSlot) -> None:
            async with limit:
                try:
                    await self._converge_instance(slot.id)
                except (ServiceError, LlbotError, DAOError, SidecarConfigError) as e:
                    logger.warning("slot instance not checked, slot_id=%d, error=%s", slot.id, type(e).__name__)
                except Exception:
                    logger.exception("slot instance check failed, slot_id=%d", slot.id)

        await asyncio.gather(*(converge(slot) for slot in slots if slot.id != LEGACY_SLOT_ID))

    # ---------- 管理动作（权限、二次验证与操作者审计由 SlotAdminService 负责） ----------

    async def suspend(self, slot_id: int) -> None:
        """暂停：停运行时、停实例，数据保留，完成后返回。

        Raises:
            InvalidInputError: 槽位不是已分配状态、带异常，或不可回收（0 号）。
            SlotOperationError: 实例没停下来；槽位仍是已分配状态，运行时已重新启动。
            DAOError: 读写库失败。
        """
        async with self._gateways.slot_lock(slot_id):
            slot = await self._load(slot_id)
            if slot is None or slot.user_id is None or not _is_suspendable(slot):
                raise InvalidInputError("slot cannot be suspended")
            await self._registry.stop(slot_id)
            try:
                async with self._step(slot_id, SlotStep.STOP_INSTANCE):
                    gateway = await self._gateways.for_slot(slot_id)
                    await gateway.set_instance_autostart(SLOT_INSTANCE_NAME, is_enabled=False)
                    await gateway.stop_instance(SLOT_INSTANCE_NAME)
            except SlotOperationError as e:
                self._log_failure(e)
                await self._registry.start(slot_id)
                raise
            now = self._clock()
            async with self._session_factory() as session:
                is_changed = await qq_slot_dao.transition(
                    session,
                    slot_id,
                    from_states={SlotState.ASSIGNED},
                    to_state=SlotState.SUSPENDED,
                    now=now,
                    user_id=slot.user_id,
                )
                if not is_changed:
                    raise InvalidInputError("slot is no longer assigned")
                await qq_slot_dao.set_suspended(session, slot_id, now)
                await self._audit.record_in(
                    session, AuditAction.SLOT_SUSPEND, target_user_id=slot.user_id, detail={DETAIL_SLOT_ID: slot_id}
                )
                await session.commit()
        logger.info("slot suspended, slot_id=%d, user_id=%d", slot_id, slot.user_id)

    async def reclaim(
        self, slot_id: int, *, reason: SlotReleaseReason, expected_user_id: int | None | EllipsisType = ...
    ) -> None:
        """回收：立即标为回收中并停掉运行时，清理排进后台执行。

        占用者的排队记录一并删除：分配失败的槽位回收后不会立刻又分给同一个人，他要重新申请并排到队尾。

        Args:
            slot_id: 槽位编号。
            reason: 回收原因，写进审计。
            expected_user_id: 操作者看到的占用者（None 表示没有）；不传表示不核对。

        Raises:
            SlotOccupantChangedError: 占用者已经不是 ``expected_user_id``，什么都没有改。
            InvalidInputError: 槽位空闲、停用、已在回收，或不可回收（0 号）。
            DAOError: 读写库失败。
        """
        async with self._session_factory() as session:
            slot = await qq_slot_dao.get_slot(session, slot_id)
            if slot is not None and expected_user_id is not ... and slot.user_id != expected_user_id:
                raise SlotOccupantChangedError(f"slot occupant changed, slot_id={slot_id}")
            if slot is None or not _is_reclaimable(slot) or not await self._begin_release(session, slot, reason):
                raise InvalidInputError("slot cannot be reclaimed")
            if slot.user_id is not None:
                await qq_slot_dao.delete_request(session, slot.user_id)
            await session.commit()
        await self._registry.stop(slot_id)
        self._spawn_release(slot_id, reason)

    async def assign(self, slot_id: int, user_id: int) -> None:
        """管理员把指定的空闲槽位分给用户，在后台执行；不看托管开关。目标用户由 ``SlotAdminService`` 校验。

        Raises:
            InvalidInputError: 槽位不空闲、用户已占满、节点的槽位总数已满、用户配了代理而槽位不带边车，
                或代理与边车不兼容。
            DAOError: 读写库失败。
        """
        await self._check_proxy(user_id)
        async with self._claim_lock:
            slot = await self._load(slot_id)
            if slot is None or not _is_free(slot) or await self._claim_first([slot], user_id) is None:
                raise InvalidInputError("slot cannot be assigned to this user")
        self._spawn_provision(slot_id, user_id)

    async def set_disabled(self, slot_id: int, *, is_disabled: bool) -> bool:
        """停用（只能 ``free`` → ``disabled``）或启用；状态不符、带异常或是 0 号时返回 False。

        审计由调用方带着操作者写。启用后立即看一次队列。

        Raises:
            DAOError: 读写库失败。
        """
        source, target = SlotState.FREE, SlotState.DISABLED
        if not is_disabled:
            source, target = target, source
        async with self._claim_lock, self._session_factory() as session:
            slot = await qq_slot_dao.get_slot(session, slot_id)
            if slot is None or slot_id == LEGACY_SLOT_ID or slot.user_id is not None or slot.fault is not None:
                return False
            is_changed = await qq_slot_dao.transition(
                session, slot_id, from_states={source}, to_state=target, now=self._clock()
            )
            await session.commit()
        if is_changed and not is_disabled:
            await self.process_queue()
        return is_changed

    async def clear_fault(self, slot_id: int) -> bool:
        """清掉异常，之后槽位按原来的状态继续：已分配的重建运行时，分配、回收到一半的在后台从头重做。

        回收失败的槽位清掉异常也不会变成空闲，仍要重新通过校验。审计由调用方带着操作者写。

        Returns:
            没有异常时返回 False。以下两种情况拒绝清除，也返回 False：``manifest_missing`` 只由清单同步清除；
            占用者配了代理而槽位不带边车（会经服务器 IP 直连）。

        Raises:
            DAOError: 读写库失败。
        """
        async with self._session_factory() as session:
            slot = await qq_slot_dao.get_slot(session, slot_id)
            if slot is None or slot.fault is None:
                return False
            if slot.fault == SlotFault.MANIFEST_MISSING:
                return False
            is_unprotected = slot.user_id is not None and not slot.has_egress
            if slot.user_id is not None and is_unprotected and await _has_proxy(session, slot.user_id):
                logger.warning("slot fault kept, occupant uses a proxy without a sidecar, slot_id=%d", slot_id)
                return False
            is_cleared = await qq_slot_dao.clear_fault(session, slot_id, self._clock())
            await session.commit()
        if is_cleared:
            self._spawn(lambda: self._continue_after_fault(slot_id, SlotFault(slot.fault)), f"slot-continue-{slot_id}")
        return is_cleared

    async def retry(self, slot_id: int) -> None:
        """按异常类别重试分配或回收，在后台执行。

        Raises:
            InvalidInputError: 槽位没有可重试的异常。
            DAOError: 读写库失败。
        """
        async with self._session_factory() as session:
            slot = await qq_slot_dao.get_slot(session, slot_id)
            if slot is None or slot.fault not in (SlotFault.PROVISION_FAILED, SlotFault.RECLAIM_FAILED):
                raise InvalidInputError("slot has nothing to retry")
            if not await qq_slot_dao.clear_fault(session, slot_id, self._clock()):
                raise InvalidInputError("slot has nothing to retry")
            await session.commit()
        self._spawn(lambda: self._continue_after_fault(slot_id, SlotFault(slot.fault)), f"slot-retry-{slot_id}")

    async def slot_metas(self, user_ids: Collection[int]) -> dict[int, tuple[UserSlotMeta, ...]]:
        """这些用户各自全部槽位的元数据，按位置升序；没有槽位的用户也在结果里，对应空元组。

        Raises:
            DAOError: 读库失败。
        """
        async with self._session_factory() as session:
            rows = await qq_slot_dao.list_slot_meta(session, user_ids)
        return {user_id: tuple(_to_meta(row) for row in rows.get(user_id, ())) for user_id in user_ids}

    # ---------- 后台任务 ----------

    async def wait_idle(self) -> None:
        """等当前全部后台任务（包括它们新排进来的）结束。"""
        while self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)

    async def aclose(self) -> None:
        """取消还没结束的后台任务并等它们退出；中断的流程由下次启动后的 ``reconcile`` 续跑。可重复调用。"""
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def _spawn(self, work: Callable[[], Coroutine[Any, Any, None]], name: str) -> None:
        """在后台执行一个流程；任务由本对象持有，异常只记日志。"""

        async def run() -> None:
            try:
                await work()
            except Exception:
                logger.exception("slot background task failed, task=%s", name)

        task = asyncio.create_task(run(), name=name)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _spawn_provision(self, slot_id: int, user_id: int) -> None:
        self._spawn(lambda: self._provision(slot_id, user_id), f"slot-provision-{slot_id}")

    def _spawn_release(self, slot_id: int, reason: SlotReleaseReason | None) -> None:
        if slot_id == LEGACY_SLOT_ID:
            self._spawn(self._retire_legacy, f"slot-retire-{slot_id}")
            return
        self._spawn(lambda: self._reclaim(slot_id, reason), f"slot-reclaim-{slot_id}")

    # ---------- 分配 ----------

    async def _check_proxy(self, user_id: int) -> None:
        try:
            await self._egress.check_user_proxy(user_id)
        except SidecarConfigError as e:
            raise InvalidInputError(str(e)) from e

    async def _has_room(self, session: AsyncSession, user_id: int) -> bool:
        """用户占着的槽位（任何状态）是否少于可占的个数。"""
        owned = await qq_slot_dao.list_by_user(session, user_id)
        return len(owned) < await self._quotas.load_slot_limit(session, user_id)

    async def _drop_request_if_full(self, user_id: int) -> bool:
        """用户已占满时把他移出队列并返回 True。调用方持有 ``_claim_lock``。"""
        async with self._session_factory() as session:
            if await self._has_room(session, user_id):
                return False
            await qq_slot_dao.delete_request(session, user_id)
            await session.commit()
        logger.info("slot request dropped, slot limit reached, user_id=%d", user_id)
        return True

    async def _claim_first(self, candidates: Sequence[QqSlot], user_id: int) -> QqSlot | None:
        """占住第一个合适的空闲槽位，并在同一个事务里删掉排队记录，分配期间再跑队列也不会多占。

        都不合适、用户已占满，或节点的槽位总数已满时返回 None。调用方持有 ``_claim_lock``：总数是先数再占，
        靠这把锁挡住并发（应用是单进程的）。
        """
        for slot in candidates:
            async with self._session_factory() as session:
                needs_egress = await _has_proxy(session, user_id)
                if needs_egress and not slot.has_egress:
                    continue
                if self._settings.node_mode and await qq_slot_dao.count_occupied(session) >= NODE_SLOT_LIMIT:
                    logger.warning("node slot limit reached, limit=%d, user_id=%d", NODE_SLOT_LIMIT, user_id)
                    return None
                limit = await self._quotas.load_slot_limit(session, user_id)
                is_claimed = await qq_slot_dao.claim_free(session, slot.id, user_id, self._clock(), limit=limit)
                if is_claimed:
                    await qq_slot_dao.delete_request(session, user_id)
                await session.commit()
            if is_claimed:
                logger.info("slot claimed, slot_id=%d, user_id=%d", slot.id, user_id)
                return slot
        return None

    async def _provision(self, slot_id: int, user_id: int) -> None:
        """准备槽位；可以从头重做。槽位已不在分配中（被回收、已完成）时什么都不做。"""
        async with self._gateways.slot_lock(slot_id):
            slot = await self._load(slot_id)
            is_current = slot is not None and slot.user_id == user_id and slot.state == SlotState.PROVISIONING
            if slot is None or not is_current or slot.fault is not None:
                return
            try:
                await self._prepare(slot, user_id)
            except SlotOperationError as e:
                await self._fail(e, SlotState.PROVISIONING, SlotFault.PROVISION_FAILED)
                return
            if await self._finish(slot_id, user_id, SlotState.PROVISIONING, AuditAction.SLOT_ASSIGN):
                await self._push_token(slot_id)
                await self._start_runtime(slot_id, user_id)

    async def _push_token(self, slot_id: int) -> None:
        """把账号保存的 Auth Token 下发到刚分好或刚恢复的槽位；失败不影响槽位可用，由 ``reconcile`` 重试。

        放在分配完成之后：Token 会在数据目录里留下文件，之前的步骤失败重做时就通不过「全新状态」的校验。
        """
        try:
            await self._tokens.push_to_slot(slot_id)
        except Exception:
            logger.exception("auth token not pushed to the ready slot, slot_id=%d", slot_id)

    async def _prepare(self, slot: QqSlot, user_id: int) -> None:
        """分配的各个步骤。

        先写出口配置并等它生效，再启动实例：实例的第一个出站包就按新配置走。OneBot token 写好之后才算完成。
        """
        token = secrets.token_urlsafe(SLOT_ONEBOT_TOKEN_BYTES)
        async with self._step(slot.id, SlotStep.CONFIGURE_ONEBOT), self._session_factory() as session:
            await qq_slot_dao.set_onebot_token(session, slot.id, self._box.encrypt(token), self._clock())
            await session.commit()
        async with self._step(slot.id, SlotStep.VERIFY_FRESH):
            if await self._has_user_data(Path(slot.data_dir)):
                raise SlotNotFreshError("user files are still present")
        await self._write_egress(slot, user_id)
        client = await self._client(slot.id, SlotStep.START_INSTANCE)
        async with self._step(slot.id, SlotStep.START_INSTANCE):
            await client.gateway.set_instance_autostart(SLOT_INSTANCE_NAME, is_enabled=False)
        status = await self._restart(slot.id, client.gateway)
        async with self._step(slot.id, SlotStep.VERIFY_FRESH):
            await _verify_fresh(client, status)
        async with self._step(slot.id, SlotStep.CONFIGURE_ONEBOT):
            await client.configure_onebot_ws(SLOT_ONEBOT_WS_HOST, SLOT_ONEBOT_WS_PORT, token)
        await self._restart(slot.id, client.gateway)
        await self._apply_builtin_proxy(slot, user_id)

    async def _write_egress(self, slot: QqSlot, user_id: int) -> None:
        """启动实例之前写出口配置并等它生效；失败就不能启动实例，否则会按旧配置出网（硬约束 23）。

        代理不可用不算失败：此时边车断网，不会泄露服务器 IP，由页面提示用户修代理。
        """
        if not slot.has_egress:
            return
        async with self._step(slot.id, SlotStep.WRITE_EGRESS):
            status = await self._egress.write_for_slot(slot.id, user_id)
        if status is None or status.state is None or status.state in UNUSABLE_SIDECAR_STATES:
            raise SlotOperationError(slot.id, SlotStep.EGRESS_APPLY)

    async def _apply_builtin_proxy(self, slot: QqSlot, user_id: int) -> None:
        if slot.has_egress:
            return
        async with self._step(slot.id, SlotStep.SET_PROXY):
            await self._egress.apply_builtin_proxy(slot.id, user_id)

    async def _bring_up_suspended(self, slot: QqSlot, user_id: int) -> None:
        """恢复的各个步骤。暂停期间代理可能改过，所以总是先重写出口配置。"""
        await self._write_egress(slot, user_id)
        gateway = (await self._client(slot.id, SlotStep.START_INSTANCE)).gateway
        async with self._step(slot.id, SlotStep.START_INSTANCE):
            await gateway.start_instance(SLOT_INSTANCE_NAME)
        async with self._step(slot.id, SlotStep.WAIT_READY):
            await gateway.wait_instance_ready(SLOT_INSTANCE_NAME, SLOT_READY_TIMEOUT_SECONDS)
        await self._apply_builtin_proxy(slot, user_id)

    async def _restart(self, slot_id: int, gateway: LlbotGateway) -> dict[str, Any]:
        """重启实例并等它就绪，返回就绪时的 Auth Token 状态。"""
        async with self._step(slot_id, SlotStep.START_INSTANCE):
            await gateway.restart_instance(SLOT_INSTANCE_NAME)
        async with self._step(slot_id, SlotStep.WAIT_READY):
            return await gateway.wait_instance_ready(SLOT_INSTANCE_NAME, SLOT_READY_TIMEOUT_SECONDS)

    async def _finish(self, slot_id: int, user_id: int, from_state: SlotState, action: AuditAction) -> bool:
        """分配或恢复完成：切到已分配、写审计。期间槽位被回收时返回 False。

        不动排队记录：占到槽位时已经删了，现在还有的是用户在排下一个。
        """
        now = self._clock()
        async with self._session_factory() as session:
            is_changed = await qq_slot_dao.transition(
                session, slot_id, from_states={from_state}, to_state=SlotState.ASSIGNED, now=now, user_id=user_id
            )
            if not is_changed:
                return False
            if from_state == SlotState.SUSPENDED:
                await qq_slot_dao.set_resumed(session, slot_id, now)
            await qq_slot_dao.set_proxy_sync_pending(session, slot_id, False, now)
            if from_state == SlotState.PROVISIONING and await _has_setting(
                session, user_id, UserSettingKey.LLBOT_AUTH_TOKEN
            ):
                # 先标上再下发：中途进程退出时由 reconcile 补上
                await qq_slot_dao.set_token_sync_pending(session, slot_id, True, now)
            await self._audit.record_in(session, action, target_user_id=user_id, detail={DETAIL_SLOT_ID: slot_id})
            await session.commit()
        logger.info("slot is ready, slot_id=%d, user_id=%d, action=%s", slot_id, user_id, action.value)
        return True

    async def _start_runtime(self, slot_id: int, user_id: int) -> None:
        """启动运行时；失败只记日志，槽位本身已就绪，由 ``reconcile`` 补建。"""
        try:
            await self._registry.start(slot_id)
        except (ServiceError, DAOError):
            logger.exception("tenant runtime failed to start, user_id=%d, slot_id=%d", user_id, slot_id)

    # ---------- 回收 ----------

    async def _begin_release(self, session: AsyncSession, slot: QqSlot, reason: SlotReleaseReason | None) -> bool:
        """在调用方的事务里把槽位切到回收中（0 号切到停用）并写审计；状态不符返回 False。

        审计在这里写而不是等回收完：占用者的账号随后就可能被删，名字快照只有现在取得到。
        """
        is_legacy = slot.id == LEGACY_SLOT_ID
        is_changed = await qq_slot_dao.transition(
            session,
            slot.id,
            from_states={SlotState.ASSIGNED} if is_legacy else set(OCCUPIED_STATES),
            to_state=SlotState.DISABLED if is_legacy else SlotState.RECLAIMING,
            now=self._clock(),
            user_id=slot.user_id,
            # 不在清单里的容器清不了：保留异常，重新出现在清单里之后由 reconcile 续跑
            clear_fault=slot.fault != SlotFault.MANIFEST_MISSING,
        )
        if is_changed:
            action = AuditAction.SLOT_DISABLE if is_legacy else AuditAction.SLOT_RECLAIM
            detail: dict[str, Any] = {DETAIL_SLOT_ID: slot.id, DETAIL_STAGE: ReclaimStage.STARTED.value}
            if reason is not None:
                detail[DETAIL_REASON] = reason.value
            await self._audit.record_in(session, action, target_user_id=slot.user_id, detail=detail)
        return is_changed

    async def _reclaim(self, slot_id: int, reason: SlotReleaseReason | None) -> None:
        """清空槽位；可以从头重做。通过「回到全新状态」的校验后才变成空闲，然后分给排队的人。"""
        async with self._gateways.slot_lock(slot_id):
            slot = await self._load(slot_id)
            is_current = slot is not None and slot.state == SlotState.RECLAIMING and slot.fault is None
            if slot is None or not is_current or not _is_reclaimable(slot):
                return
            await self._registry.stop(slot_id)
            try:
                await self._clean(slot)
            except SlotOperationError as e:
                await self._fail(e, SlotState.RECLAIMING, SlotFault.RECLAIM_FAILED)
                return
            detail: dict[str, Any] = {DETAIL_SLOT_ID: slot_id, DETAIL_STAGE: ReclaimStage.FINISHED.value}
            if reason is not None:
                detail[DETAIL_REASON] = reason.value
            async with self._session_factory() as session:
                current = await qq_slot_dao.get_slot(session, slot_id)
                occupant_id = None if current is None else current.user_id
                if current is not None and current.user_qq_id is not None:
                    await user_qq_dao.mark_all_left(session, current.user_qq_id, self._clock())
                if not await qq_slot_dao.reset_after_reclaim(session, slot_id, self._clock()):
                    return
                await self._audit.record_in(
                    session, AuditAction.SLOT_RECLAIM, target_user_id=occupant_id, detail=detail
                )
                await session.commit()
        logger.info("slot reclaimed, slot_id=%d", slot_id)
        await self.process_queue()

    async def _clean(self, slot: QqSlot) -> None:
        """回收的各个步骤（``llbot-instances.md`` §11.2）。必须先等实例进程退出再删文件。"""
        client = await self._client(slot.id, SlotStep.DELETE_INSTANCE)
        gateway = client.gateway
        await self._logout_quietly(slot.id, client)
        async with self._step(slot.id, SlotStep.DELETE_INSTANCE):
            try:
                await gateway.delete_instance(SLOT_INSTANCE_NAME)
            except LlbotInstanceNotFoundError:
                logger.info("llbot instance was already gone, slot_id=%d", slot.id)
        # 不设时限：线程里的删除取消不掉，超时后重试会与它同时进行，可能删到新建的实例
        async with self._step(slot.id, SlotStep.WIPE_FILES, has_time_limit=False):
            await asyncio.to_thread(wipe_user_data, Path(slot.data_dir), data_root=self._settings.slot_data_root)
        async with self._step(slot.id, SlotStep.WRITE_EGRESS):
            await self._egress.clear_for_slot(slot.id)
        async with self._step(slot.id, SlotStep.CREATE_INSTANCE):
            await gateway.create_instance(SLOT_INSTANCE_NAME, autostart=False, start=True)
        async with self._step(slot.id, SlotStep.WAIT_READY):
            status = await gateway.wait_instance_ready(SLOT_INSTANCE_NAME, SLOT_READY_TIMEOUT_SECONDS)
        async with self._step(slot.id, SlotStep.VERIFY_FRESH):
            await _verify_fresh(client, status)
        async with self._step(slot.id, SlotStep.STOP_INSTANCE):
            await gateway.stop_instance(SLOT_INSTANCE_NAME)

    async def _retire_legacy(self) -> None:
        """0 号槽位的占用者被删除：退出 QQ、停实例，不删文件；没停下来就标异常，管理员可以重试。"""
        async with self._gateways.slot_lock(LEGACY_SLOT_ID):
            slot = await self._load(LEGACY_SLOT_ID)
            if slot is None or slot.state != SlotState.DISABLED or slot.fault is not None:
                return
            try:
                client = await self._client(slot.id, SlotStep.STOP_INSTANCE)
                await self._logout_quietly(slot.id, client)
                async with self._step(slot.id, SlotStep.STOP_INSTANCE):
                    await client.gateway.stop_instance(self._settings.llbot_instance)
            except SlotOperationError as e:
                await self._fail(e, SlotState.DISABLED, SlotFault.RECLAIM_FAILED)

    async def _logout_quietly(self, slot_id: int, client: LlbotClient) -> None:
        """尽力退出 QQ；实例没在运行、没登录都会失败，不影响后面的步骤。"""
        try:
            async with self._step(slot_id, SlotStep.LOGOUT):
                await client.logout()
        except SlotOperationError as e:
            logger.info("qq logout skipped, slot_id=%d, error=%s", slot_id, type(e.__cause__).__name__)

    async def _stop_quietly(self, slot_id: int) -> None:
        """尽力停掉实例，失败只记日志。"""
        try:
            async with self._step(slot_id, SlotStep.STOP_INSTANCE):
                await (await self._gateways.for_slot(slot_id)).stop_instance(SLOT_INSTANCE_NAME)
        except SlotOperationError as e:
            self._log_failure(e)

    # ---------- 不活跃与收敛 ----------

    async def _warn_reclaim(self, slot: QqSlot, user: AppUser, reclaim_days: int, now: int) -> bool:
        """到了通知时间就发回收通知并记下时间；没到返回 False。没配系统 SMTP 或发送失败时只写审计，页面照常提示。"""
        suspended_at = slot.suspended_at if slot.suspended_at is not None else now
        if now < suspended_at + (reclaim_days - SLOT_RECLAIM_NOTICE_DAYS) * MILLIS_PER_DAY:
            return False
        reclaim_at = _reclaim_at(suspended_at, now, reclaim_days)
        is_mailed = await self._mail_reclaim_notice(slot, user, reclaim_at)
        detail = {DETAIL_SLOT_ID: slot.id, DETAIL_STAGE: ReclaimStage.NOTICE.value, "is_mailed": is_mailed}
        async with self._session_factory() as session:
            # 发信期间用户可能已经点了恢复
            is_suspended = await qq_slot_dao.transition(
                session,
                slot.id,
                from_states={SlotState.SUSPENDED},
                to_state=SlotState.SUSPENDED,
                now=now,
                user_id=user.id,
            )
            if not is_suspended:
                return False
            await qq_slot_dao.set_reclaim_warned(session, slot.id, now)
            await self._audit.record_in(session, AuditAction.SLOT_RECLAIM, target_user_id=user.id, detail=detail)
            await session.commit()
        return True

    async def _describe_account(self, slot: QqSlot, user_id: int) -> str:
        """邮件里说明是哪个 QQ：备注名、脱敏号码与位置；还没登录过 QQ 的只有位置。"""
        position = MAIL_POSITION.format(ordinal=slot.ordinal)
        async with self._session_factory() as session:
            accounts = await user_qq_dao.list_accounts(session, user_id)
        account = next((item for item in accounts if item.id == slot.user_qq_id), None)
        if account is None or account.self_id is None:
            return position
        name = account.label or QQ_DEFAULT_NAME.format(seq=account.seq)
        return MAIL_ACCOUNT.format(name=name, masked_id=mask_id(account.self_id), position=position)

    async def _mail_reclaim_notice(self, slot: QqSlot, user: AppUser, reclaim_at: int | None) -> bool:
        """用系统 SMTP 发到已验证的注册邮箱，返回是否发出。"""
        config = await self._system_settings.get_smtp_config()
        if config is None or not user.is_email_verified or reclaim_at is None:
            return False
        date = datetime.fromtimestamp(reclaim_at / MILLIS_PER_SECOND, self._settings.tz).strftime(DATE_FORMAT)
        account = await self._describe_account(slot, user.id)
        body = RECLAIM_MAIL_BODY.format(name=user.nickname or user.username, account=account, date=date)
        try:
            await mailer.send_email(config, build_plain_mail(config, user.email, RECLAIM_MAIL_SUBJECT, body))
        except MailError as e:
            logger.warning("slot reclaim notice not mailed, user_id=%d: %s", user.id, e)
            return False
        return True

    async def _reconcile_slot(self, slot: QqSlot, *, is_user_disabled: bool) -> None:
        """按读到的状态决定要补做什么；真正执行时各流程会在锁里重新核对状态。"""
        if slot.fault is not None:
            if slot.fault == SlotFault.EGRESS_REMOVED:
                await self._stop_unprotected(slot.id)
                return
            if slot.fault != SlotFault.PROVISION_FAILED or slot.user_id is not None:
                # 等管理员处理
                return
        if slot.user_id is None and slot.state in OCCUPIED_STATES:
            await self._release_ownerless(slot.id)
        elif slot.state in IN_PROGRESS_STATES:
            if self._gateways.slot_lock(slot.id).locked():
                return
            if slot.state == SlotState.RECLAIMING:
                self._spawn_release(slot.id, None)
            elif slot.user_id is not None:
                self._spawn_provision(slot.id, slot.user_id)
        elif slot.state == SlotState.ASSIGNED and slot.user_id is not None:
            if is_user_disabled and _is_suspendable(slot):
                await self.suspend(slot.id)
            elif not is_user_disabled and self._registry.get(slot.id) is None:
                await self._restore_runtime(slot.id, slot.user_id)

    async def _restore_runtime(self, slot_id: int, user_id: int) -> None:
        """补建没起来的运行时。在锁里重读状态：正在暂停的槽位运行时刚停、库里还是已分配，不能又启动起来。"""
        lock = self._gateways.slot_lock(slot_id)
        if lock.locked():
            return
        async with lock:
            slot = await self._load(slot_id)
            if slot is None or slot.user_id != user_id or slot.state != SlotState.ASSIGNED or slot.fault is not None:
                return
            await self._registry.start(slot_id)

    async def _converge_instance(self, slot_id: int) -> None:
        """核对一个槽位的实例；槽位正在被别的流程处理时跳过。"""
        lock = self._gateways.slot_lock(slot_id)
        if lock.locked():
            return
        async with lock:
            slot = await self._load(slot_id)
            if slot is None or (slot.fault is None and slot.state in IN_PROGRESS_STATES):
                # 分配与回收没做完的由 reconcile 续跑
                return
            gateway = await self._gateways.for_slot(slot_id)
            found = next((item for item in await gateway.list_instances() if item.name == SLOT_INSTANCE_NAME), None)
            if found is None:
                return
            if found.autostart:
                await gateway.set_instance_autostart(SLOT_INSTANCE_NAME, is_enabled=False)
            if slot.state != SlotState.ASSIGNED or slot.fault is not None:
                if found.phase not in HALTED_PHASES:
                    logger.warning("stopping an instance that should not run, slot_id=%d", slot_id)
                    await gateway.stop_instance(SLOT_INSTANCE_NAME)
                return
            if found.phase == LlbotInstancePhase.STOPPED:
                await self._start_stopped(slot, gateway)

    async def _start_stopped(self, slot: QqSlot, gateway: LlbotGateway) -> None:
        """容器重启后把正常槽位的实例启动起来；带边车的先确认出口配置已生效。"""
        if slot.user_id is None or slot.is_proxy_sync_pending:
            # 代理没同步成功而停掉的，由 retry_pending 同步好再启动
            return
        async with self._session_factory() as session:
            occupant = await user_dao.get_user(session, slot.user_id)
        if occupant is None or occupant.status != UserStatus.ACTIVE:
            return
        if slot.has_egress:
            status = await self._egress.sidecar_status(slot.user_id, slot.ordinal)
            if status is None or status.is_stale(self._clock()):
                logger.info("instance stays stopped until the sidecar is up, slot_id=%d", slot.id)
                return
            await self._write_egress(slot, slot.user_id)
        logger.info("starting the instance after a container restart, slot_id=%d", slot.id)
        await gateway.start_instance(SLOT_INSTANCE_NAME)

    async def _release_ownerless(self, slot_id: int) -> None:
        """占用者的账号已不存在：回收（0 号停用）。"""
        async with self._session_factory() as session:
            slot = await qq_slot_dao.get_slot(session, slot_id)
            if slot is None or slot.user_id is not None or not await self._begin_release(session, slot, None):
                return
            await session.commit()
        await self._registry.stop(slot_id)
        self._spawn_release(slot_id, None)

    async def _stop_unprotected(self, slot_id: int) -> None:
        """槽位失去边车而占用者配了代理：停掉实例，不让 QQ 经服务器 IP 直连（硬约束 23）。"""
        async with self._gateways.slot_lock(slot_id):
            slot = await self._load(slot_id)
            if slot is not None and slot.fault == SlotFault.EGRESS_REMOVED:
                await self._registry.stop(slot_id)
                await self._stop_quietly(slot_id)

    async def _continue_after_fault(self, slot_id: int, fault: SlotFault) -> None:
        """异常清掉之后按原来的状态继续。"""
        slot = await self._load(slot_id)
        if slot is None or slot.fault is not None:
            return
        if slot_id == LEGACY_SLOT_ID and slot.state == SlotState.DISABLED:
            await self._retire_legacy()
            return
        if fault == SlotFault.EGRESS_REMOVED and slot.state == SlotState.ASSIGNED:
            # 失去边车时实例可能已被停掉
            async with self._gateways.slot_lock(slot_id):
                current = await self._load(slot_id)
                if current is None or current.state != SlotState.ASSIGNED or current.fault is not None:
                    return
                if current.user_id is not None:
                    await self._write_egress(current, current.user_id)
                async with self._step(slot_id, SlotStep.START_INSTANCE):
                    await (await self._gateways.for_slot(slot_id)).start_instance(SLOT_INSTANCE_NAME)
        async with self._session_factory() as session:
            occupant = None if slot.user_id is None else await user_dao.get_user(session, slot.user_id)
        is_disabled = occupant is not None and occupant.status != UserStatus.ACTIVE
        await self._reconcile_slot(slot, is_user_disabled=is_disabled)

    # ---------- 公共 ----------

    async def _load(self, slot_id: int) -> QqSlot | None:
        async with self._session_factory() as session:
            return await qq_slot_dao.get_slot(session, slot_id)

    async def _client(self, slot_id: int, step: SlotStep) -> LlbotClient:
        async with self._step(slot_id, step):
            return await self._gateways.client_for(slot_id)

    @asynccontextmanager
    async def _step(self, slot_id: int, step: SlotStep, *, has_time_limit: bool = True) -> AsyncIterator[None]:
        """执行一个步骤：超时与任何异常都转成 ``SlotOperationError``，让槽位停在明确的失败状态。

        写出口配置时的超时是边车没有在时限内生效，记为 ``EGRESS_APPLY``。
        """
        try:
            async with asyncio.timeout(STEP_TIMEOUT_SECONDS if has_time_limit else None):
                yield
        except TimeoutError as e:
            is_apply = step == SlotStep.WRITE_EGRESS
            raise SlotOperationError(slot_id, SlotStep.EGRESS_APPLY if is_apply else step) from e
        except Exception as e:
            raise SlotOperationError(slot_id, step) from e

    @staticmethod
    def _log_failure(error: SlotOperationError) -> None:
        # 原因链里的异常信息都不含口令、代理地址与 QQ 号
        logger.warning("%s", error, exc_info=error)

    async def _fail(self, error: SlotOperationError, state: SlotState, fault: SlotFault) -> None:
        """流程失败：槽位仍在 ``state`` 时标上异常；期间状态已经变了（例如开始回收）就不标。"""
        self._log_failure(error)
        now = self._clock()
        async with self._session_factory() as session:
            is_current = await qq_slot_dao.transition(
                session, error.slot_id, from_states={state}, to_state=state, now=now
            )
            slot = await qq_slot_dao.get_slot(session, error.slot_id)
            if slot is None or not is_current:
                return
            await self._mark_fault(session, slot, fault, now, error.step)
            await session.commit()

    async def _mark_fault(
        self, session: AsyncSession, slot: QqSlot, fault: SlotFault, now: int, step: SlotStep | None = None
    ) -> None:
        """标记异常并在同一事务里写审计（系统动作，没有操作者）。"""
        await qq_slot_dao.set_fault(session, slot.id, fault, step, now)
        detail = {DETAIL_SLOT_ID: slot.id, "fault": fault.value}
        if step is not None:
            detail["step"] = step.value
        await self._audit.record_in(session, AuditAction.SLOT_FAULT, target_user_id=slot.user_id, detail=detail)
        logger.warning("slot marked faulty, slot_id=%d, fault=%s", slot.id, fault.value)


async def _find_slot(session: AsyncSession, user_id: int, ordinal: int | None) -> QqSlot | None:
    """用户在这个位置上的槽位；没有指明位置时取位置最小的。"""
    if ordinal is None:
        return next(iter(await qq_slot_dao.list_by_user(session, user_id)), None)
    return await qq_slot_dao.get_by_ordinal(session, user_id, ordinal)


def _to_meta(row: qq_slot_dao.SlotMetaRow) -> UserSlotMeta:
    fault = None if row.fault is None else SlotFault(row.fault)
    return UserSlotMeta(True, row.slot_id, SlotState(row.state), fault, row.qq_last_online_at, row.ordinal)


def _is_free(slot: QqSlot) -> bool:
    """能不能分给别人。"""
    is_vacant = slot.state == SlotState.FREE and slot.fault is None and slot.user_id is None
    return is_vacant and slot.id != LEGACY_SLOT_ID


def _is_reclaimable(slot: QqSlot) -> bool:
    return slot.is_reclaimable and slot.id != LEGACY_SLOT_ID


def _is_suspendable(slot: QqSlot) -> bool:
    return slot.state == SlotState.ASSIGNED and slot.fault is None and _is_reclaimable(slot)


def _is_idle(slot: QqSlot, user: AppUser, idle_days: int, now: int) -> bool:
    """最近登录看板、QQ 最近在线、最近一次恢复，三者中最晚的也早于 ``idle_days`` 天前。

    分配视同第一次恢复：刚分到或刚恢复的槽位都重新计满 ``idle_days`` 天。
    """
    if idle_days == SLOT_POLICY_OFF:
        return False
    cutoff = now - idle_days * MILLIS_PER_DAY
    seen_at = (user.last_login_at, slot.qq_last_online_at, slot.resumed_at, slot.assigned_at)
    return max(moment or 0 for moment in seen_at) < cutoff


async def _legacy_occupant(session: AsyncSession) -> int | None:
    """库里没有 0 号行时它该归谁：初始 owner；没有记录、账号已删除或已占着别的槽位时为 None。"""
    owner_id = await app_setting_dao.get_initial_owner_id(session)
    if owner_id is None or await user_dao.get_user(session, owner_id) is None:
        return None
    return None if await qq_slot_dao.list_by_user(session, owner_id) else owner_id


async def _loses_required_egress(session: AsyncSession, slot: QqSlot, spec: SlotSpec) -> bool:
    """槽位原来带边车、清单里不带了，而占用者配了代理：再跑下去会经服务器 IP 直连。"""
    # 先失去边车、再从清单里消失过的槽位，重新出现时库里已经是「不带边车」，也要重新标上
    had_egress = slot.has_egress or slot.fault == SlotFault.MANIFEST_MISSING
    if slot.id == LEGACY_SLOT_ID or slot.user_id is None or not had_egress or spec.has_egress:
        return False
    return await _has_proxy(session, slot.user_id)


async def _has_proxy(session: AsyncSession, user_id: int) -> bool:
    """用户是否配了出口代理。"""
    return await _has_setting(session, user_id, UserSettingKey.PROXY_URL)


async def _has_setting(session: AsyncSession, user_id: int, key: UserSettingKey) -> bool:
    """用户是否保存过这一项；只看有没有值，不解密。"""
    return bool((await user_setting_dao.list_values(session, user_id, {key})).get(key))


def _reclaim_at(suspended_at: int | None, warned_at: int | None, reclaim_days: int) -> int | None:
    """预计回收时间：暂停满 M 天，且距通知至少 ``SLOT_RECLAIM_NOTICE_DAYS`` 天；没通知过或策略关闭时为 None。"""
    if suspended_at is None or warned_at is None or reclaim_days == SLOT_POLICY_OFF:
        return None
    return max(suspended_at + reclaim_days * MILLIS_PER_DAY, warned_at + SLOT_RECLAIM_NOTICE_DAYS * MILLIS_PER_DAY)


async def _verify_fresh(client: LlbotClient, status: dict[str, Any]) -> None:
    """确认实例是全新的：没有 Auth Token、没有可快速登录的账号、NT 协议插件已启用。

    字段缺失或类型不对一律当作不全新：放过去会把上一个人的 QQ 会话交给下一个人。

    Raises:
        SlotNotFreshError: 不是全新状态。
        LlbotError: 读取失败。
    """
    if status.get("hasToken") is not False:
        raise SlotNotFreshError("auth token is still present")
    if (await client.get_quick_login_list()).get("LocalLoginInfoList") != []:
        raise SlotNotFreshError("quick login accounts are still present")
    plugins = [plugin for plugin in await client.list_plugins() if isinstance(plugin, dict)]
    if not any(p.get("name") == NT_PROTOCOL_PACKAGE and p.get("state") == PLUGIN_ACTIVE for p in plugins):
        raise SlotNotFreshError("protocol plugin is not active")
