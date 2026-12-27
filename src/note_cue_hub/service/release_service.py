"""版本的发现、推荐与灰度推进，以及管理员的放行、暂停、恢复、撤回。

- 发布页只由 ``sync`` 访问；验签通过的清单才会成为一个版本。
- 推荐只发生在节点上报的那次请求里（``recommend_for``）；管理后台不连接节点。
- 暂停与撤回只影响之后的推荐，已经更新的节点不会退回。
- 每次状态变化都写审计，与状态写入同一事务；调度器触发的没有操作者。
"""

import asyncio
import logging
from collections.abc import Collection
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request

from note_cue.clock import now_millis
from note_cue.consts.auth_consts import Role
from note_cue.consts.setting_consts import SETTING_FALSE, SETTING_TRUE
from note_cue.consts.time_consts import MILLIS_PER_SECOND
from note_cue.dao import app_setting_dao
from note_cue.dao.database import SessionFactory
from note_cue.manager.password_hasher import PasswordHasher
from note_cue.model.account_orm import AppUser
from note_cue.service.audit_service import AuditService
from note_cue.service.errors import InvalidInputError, ServiceError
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
from note_cue_hub.consts.node_consts import UpdatePolicy
from note_cue_hub.consts.release_consts import PauseReason, RejectReason, ReleaseState, SyncOutcome
from note_cue_hub.consts.setting_consts import (
    DEFAULT_CANARY_HOURS,
    DEFAULT_ROLLOUT_ENABLED,
    MAX_CANARY_HOURS,
    MIN_CANARY_HOURS,
    HubSettingKey,
)
from note_cue_hub.dao import release_dao
from note_cue_hub.dao.page import Page
from note_cue_hub.dao.release_dao import ReleaseResults
from note_cue_hub.model.orm import Node, Release
from note_cue_hub.service.recommend import RECOMMENDABLE_STATES, is_eligible, recommend
from note_cue_hub.service.release_address_service import ReleaseAddressService
from note_cue_hub.service.release_source import LoadManifest, SignersUnavailableError
from note_cue_hub.service.rollout import (
    RolloutPlan,
    RolloutPolicy,
    has_free_slot,
    is_awaiting_result,
    needs_slot,
    plan_rollout,
)
from note_cue_release.consts import INSTALL_SCRIPT_FILE_NAME
from note_cue_release.errors import FetchError, ManifestError, ReleaseError, SignatureError, SignatureToolError
from note_cue_release.manifest import ReleaseManifest

logger = logging.getLogger(__name__)

ACTIVE_STATES = (ReleaseState.CANARY, ReleaseState.ROLLING)
UNFINISHED_STATES = (ReleaseState.AVAILABLE, ReleaseState.CANARY, ReleaseState.ROLLING, ReleaseState.PAUSED)
APPROVABLE_STATES = (ReleaseState.AVAILABLE, ReleaseState.CANARY)
WITHDRAWABLE_STATES = (*UNFINISHED_STATES, ReleaseState.COMPLETED)
NEWER_TAKES_OVER_STATES = (*ACTIVE_STATES, ReleaseState.COMPLETED)
"""已有更新的版本处于这些状态时，后来才发现的旧版本直接记为被取代。"""
REJECT_REASONS: tuple[tuple[type[ReleaseError], RejectReason], ...] = (
    (SignatureError, RejectReason.SIGNATURE_INVALID),
    (SignatureToolError, RejectReason.SIGNATURE_TOOL),
    (ManifestError, RejectReason.MANIFEST_INVALID),
)
SETTING_KEYS = frozenset({HubSettingKey.IS_ROLLOUT_ENABLED, HubSettingKey.CANARY_HOURS})
TRANSITION_ACTIONS = {
    ReleaseState.CANARY: HubAuditAction.RELEASE_CANARY,
    ReleaseState.ROLLING: HubAuditAction.RELEASE_ROLLOUT,
    ReleaseState.COMPLETED: HubAuditAction.RELEASE_ROLLOUT,
    ReleaseState.PAUSED: HubAuditAction.RELEASE_PAUSE,
}
"""调度器推进时写的审计动作；推荐完成没有单独的动作，记在 ``release.rollout`` 的详情里。"""


class ReleaseConflictError(ReleaseError):
    """清单的序号或版本号与已有版本相同，内容却不同。"""


class RolloutReauthRequiredError(ServiceError):
    """这次改动会让新版本更快推荐出去，要先做二次验证；什么都没有保存。"""


@dataclass(frozen=True, slots=True)
class SyncStatus:
    """最近一次同步发布页的情况，只在内存里，重启后重新开始。"""

    at: int
    outcome: SyncOutcome
    reason: RejectReason | None = None


@dataclass(frozen=True, slots=True)
class RolloutSettings:
    """两个灰度设置。"""

    is_enabled: bool
    canary_hours: int


@dataclass(frozen=True, slots=True)
class ReleaseListing:
    """发布页的列表数据。``last_sync`` 为空表示启动后还没有同步过；``results`` 只有本页推荐完成的版本。"""

    page: Page[Release]
    results: dict[int, ReleaseResults]
    settings: RolloutSettings
    last_sync: SyncStatus | None


@dataclass(frozen=True, slots=True)
class ReleaseDetail:
    """一个版本的详情与操作者能做的动作；动作只影响显示，执行时会重新校验。"""

    release: Release
    plan: RolloutPlan
    results: ReleaseResults
    canary_hours: int
    can_approve: bool
    can_pause: bool
    can_resume: bool
    can_withdraw: bool


class ReleaseService:
    """版本服务（单例）。"""

    def __init__(
        self,
        session_factory: SessionFactory,
        audit: AuditService,
        hasher: PasswordHasher,
        totp: TotpService,
        addresses: ReleaseAddressService,
        load_latest: LoadManifest,
    ) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            audit: 审计服务。
            hasher: 口令哈希器（二次验证）。
            totp: 二步验证服务（二次验证）。
            addresses: 提供发布页地址，每次同步都重新读，改了设置不用重启。
            load_latest: 取发布页最新清单的同步函数，见 ``ReleaseSource.load_latest``。
        """
        self._session_factory = session_factory
        self._audit = audit
        self._hasher = hasher
        self._totp = totp
        self._addresses = addresses
        self._load_latest = load_latest
        self._last_sync: SyncStatus | None = None
        self._audited_reject: RejectReason | None = None
        self._deleted_nodes: list[Node] = []

    # ------------------------------------------------------------------ 推荐

    async def recommend_for(self, session: AsyncSession, node: Node, now: int) -> Release | None:
        """给这台服务器推荐哪个版本，并记下推荐过什么。在调用方的事务里执行，不提交。

        分批推荐的名额靠锁住版本行来分配，所以调用方拿到结果后应尽快提交。

        Args:
            session: 调用方的会话。
            node: 属于 ``session`` 的服务器，必须已经写入这次上报的内容。
            now: 当前时间，毫秒时间戳。

        Returns:
            推荐的版本，没有取更新说明；没有合适的返回 None。

        Raises:
            DAOError: 读写库失败。
        """
        releases = await _list_candidates(session, node)
        if node.update_policy != UpdatePolicy.AUTO:
            return recommend(node, releases)
        has_slot = True
        waiting = [item for item in releases if _waits_for_slot(node, item)]
        if waiting:
            # 同一时刻最多一个版本在分批推荐；锁住之后重读，期间可能已被暂停或撤回
            await release_dao.lock_release(session, waiting[0].sequence)
            releases = await _list_candidates(session, node)
            offered = await release_dao.list_offered_nodes(session, waiting[0].sequence)
            has_slot = has_free_slot(node, waiting[0], [*offered, *self._deleted_nodes], now)
        has_canary = any(item.state == ReleaseState.CANARY for item in releases)
        is_canary_owner = has_canary and node.user_id == await app_setting_dao.get_initial_owner_id(session)
        best = recommend(node, releases, is_canary_owner=is_canary_owner, has_rollout_slot=has_slot)
        if best is not None and (node.offered_sequence != best.sequence or _waits_for_slot(node, best)):
            node.offered_sequence = best.sequence
            node.offered_at = now
            await session.flush()
        return best

    def remember_deleted(self, node: Node) -> None:
        """记住刚删除的、还在等结果的服务器，主人不能靠删掉重建立刻再占一个名额。

        只在内存里，记到那次推荐超时为止；管理后台重启后就忘了。

        Args:
            node: 已从库里删除、不再属于任何会话的服务器。
        """
        now = now_millis()
        self._deleted_nodes = [
            item
            for item in (*self._deleted_nodes, node)
            if item.offered_sequence is not None and is_awaiting_result(item, item.offered_sequence, now)
        ]

    async def latest_installable(self, session: AsyncSession) -> Release | None:
        """新服务器的安装命令用的版本：最近一个推荐完成的；没有时返回 None。"""
        return await release_dao.get_newest(session, ReleaseState.COMPLETED)

    # ------------------------------------------------------------------ 发现新版本

    async def sync(self) -> SyncStatus:
        """取一次发布页的最新清单，验过签的新版本记为 ``AVAILABLE``。

        没通过的一律不接受；同样的拒绝原因连续出现时只写一次审计，免得每次同步都写。

        Raises:
            DAOError: 读写库失败。
        """
        async with self._session_factory() as session:
            base_url = (await self._addresses.load(session)).source_url
        try:
            manifest = await asyncio.to_thread(self._load_latest, base_url)
            is_new = await self._register(manifest)
            self._audited_reject = None
            status = SyncStatus(now_millis(), SyncOutcome.DISCOVERED if is_new else SyncOutcome.UNCHANGED)
        except SignersUnavailableError as e:
            logger.warning("release sync skipped: %s", e)
            status = SyncStatus(now_millis(), SyncOutcome.NOT_CONFIGURED)
        except FetchError as e:
            # 没有取到内容，谈不上接受或拒绝，不写审计
            logger.warning("release page unreachable: %s", e)
            status = SyncStatus(now_millis(), SyncOutcome.UNREACHABLE)
        except ReleaseError as e:
            status = await self._reject(e)
        self._last_sync = status
        return status

    async def _register(self, manifest: ReleaseManifest) -> bool:
        """把验过签的清单存成版本；已经有了返回 False。

        Raises:
            ReleaseConflictError: 序号或版本号已被内容不同的版本占用。
        """
        now = now_millis()
        candidate = _to_release(manifest, now)
        async with self._session_factory() as session:
            existing = await release_dao.list_conflicting(session, candidate.sequence, candidate.version)
            if existing:
                if any(not _is_same_release(item, candidate) for item in existing):
                    raise ReleaseConflictError(f"sequence {candidate.sequence} or {candidate.version} already used")
                return False
            newer = await release_dao.list_by_states(session, NEWER_TAKES_OVER_STATES)
            if any(item.sequence > candidate.sequence for item in newer):
                candidate.state = ReleaseState.SUPERSEDED.value
            await release_dao.insert_release(session, candidate)
            detail = {**_release_ref(candidate), "state": candidate.state}
            await self._audit.record_in(session, HubAuditAction.RELEASE_DISCOVER, detail=detail)
            await session.commit()
        logger.info("release discovered: version=%s sequence=%d", candidate.version, candidate.sequence)
        return True

    async def _reject(self, error: ReleaseError) -> SyncStatus:
        reason = _reject_reason(error)
        logger.warning("release rejected: reason=%s error=%s", reason.value, error)
        if self._audited_reject != reason:
            await self._audit.record(HubAuditAction.RELEASE_REJECT, detail={"reason": reason.value})
            self._audited_reject = reason
        return SyncStatus(now_millis(), SyncOutcome.REJECTED, reason)

    # ------------------------------------------------------------------ 推进灰度

    async def advance(self) -> None:
        """推进一步：最新版本该开始灰度就开始，否则按规则推进正在推荐的版本。由调度器定时调用。

        Raises:
            DAOError: 读写库失败。
        """
        now = now_millis()
        async with self._session_factory() as session:
            settings = await _load_settings(session)
            newest = await release_dao.get_newest(session)
            if settings.is_enabled and newest is not None and newest.state == ReleaseState.AVAILABLE:
                await self._move_on(session, newest, ReleaseState.CANARY, None, now)
                return
            for release in await release_dao.list_by_states(session, ACTIVE_STATES):
                plan = await _build_plan(session, release, settings, now)
                if plan.next_state is not None:
                    await self._move_on(session, release, plan.next_state, plan.pause_reason, now)

    async def _move_on(
        self, session: AsyncSession, release: Release, to_state: ReleaseState, reason: PauseReason | None, now: int
    ) -> None:
        """调度器触发的一次状态变化；期间状态已被管理员改过时什么都不做。"""
        action = TRANSITION_ACTIONS[to_state]
        if await self._transition(session, release, (ReleaseState(release.state),), to_state, action, now, reason):
            await session.commit()

    async def _transition(
        self,
        session: AsyncSession,
        release: Release,
        from_states: Collection[ReleaseState],
        to_state: ReleaseState,
        action: HubAuditAction,
        now: int,
        reason: PauseReason | None = None,
        *,
        actor: AppUser | None = None,
        request: Request | None = None,
    ) -> bool:
        """写入新状态、让更旧的未完成版本让位、写审计，都在调用方的事务里。当前状态不对时返回 False。"""
        values = {
            "state": to_state.value,
            "pause_reason": reason.value if reason is not None else "",
            "gmt_modified": now,
        }
        if to_state == ReleaseState.CANARY:
            values["canary_started_at"] = now
        if to_state == ReleaseState.ROLLING:
            values["rollout_started_at"] = now
        from_state = release.state
        if not await release_dao.change_state(session, release.sequence, from_states=from_states, values=values):
            return False
        detail = {**_release_ref(release), "from": from_state, "to": to_state.value}
        if reason is not None:
            detail["reason"] = reason.value
        if to_state in ACTIVE_STATES:
            superseded = await release_dao.supersede_older(
                session, release.sequence, from_states=UNFINISHED_STATES, now=now
            )
            if superseded:
                detail["superseded"] = superseded
        await self._audit.record_in(session, action, actor=actor, detail=detail, request=request)
        logger.info("release %s: %s -> %s", release.version, from_state, to_state.value)
        return True

    # ------------------------------------------------------------------ 管理员操作

    async def pause(self, actor: AdminActor, sequence: int, request: Request | None = None) -> None:
        """暂停推荐，不要求二次验证：出事时要能尽快按下。

        Raises:
            AdminForbiddenError: 没有 ``release.pause``。
            AdminTargetNotFoundError: 版本不存在。
            AdminStateConflictError: 版本没有在推荐。
        """
        actor_row = await load_hub_actor(self._session_factory, actor.id, HubPermission.RELEASE_PAUSE)
        action = HubAuditAction.RELEASE_PAUSE
        await self._operate(
            actor_row, sequence, ACTIVE_STATES, ReleaseState.PAUSED, action, request, PauseReason.MANUAL
        )

    async def approve(self, actor: AdminActor, sequence: int, reauth: Reauth, request: Request | None = None) -> None:
        """放行：跳过灰度或不等观察期满，直接开始分批推荐。

        Raises:
            AdminForbiddenError: 没有 ``release.manage``。
            ReauthFailedError: 二次验证没通过。
            AdminTargetNotFoundError: 版本不存在。
            AdminStateConflictError: 版本已经在分批推荐，或已暂停、完成、撤回、被取代。
        """
        actor_row = await self._load_manager(actor, reauth)
        action = HubAuditAction.RELEASE_APPROVE
        await self._operate(actor_row, sequence, APPROVABLE_STATES, ReleaseState.ROLLING, action, request)

    async def resume(self, actor: AdminActor, sequence: int, reauth: Reauth, request: Request | None = None) -> None:
        """恢复：从暂停转为分批推荐，暂停之前的失败不再计入。异常同 ``approve``。"""
        actor_row = await self._load_manager(actor, reauth)
        action = HubAuditAction.RELEASE_RESUME
        await self._operate(actor_row, sequence, (ReleaseState.PAUSED,), ReleaseState.ROLLING, action, request)

    async def withdraw(self, actor: AdminActor, sequence: int, reauth: Reauth, request: Request | None = None) -> None:
        """撤回：之后不再推荐，也不再用于新服务器的安装命令；不能恢复。异常同 ``approve``。"""
        actor_row = await self._load_manager(actor, reauth)
        action = HubAuditAction.RELEASE_WITHDRAW
        await self._operate(actor_row, sequence, WITHDRAWABLE_STATES, ReleaseState.WITHDRAWN, action, request)

    async def _load_manager(self, actor: AdminActor, reauth: Reauth) -> AppUser:
        actor_row = await load_hub_actor(self._session_factory, actor.id, HubPermission.RELEASE_MANAGE)
        await verify_reauth(self._hasher, self._totp, actor_row, reauth)
        return actor_row

    async def _operate(
        self,
        actor_row: AppUser,
        sequence: int,
        from_states: Collection[ReleaseState],
        to_state: ReleaseState,
        action: HubAuditAction,
        request: Request | None,
        reason: PauseReason | None = None,
    ) -> None:
        async with self._session_factory() as session:
            release = await _get_existing(session, sequence)
            is_changed = await self._transition(
                session, release, from_states, to_state, action, now_millis(), reason, actor=actor_row, request=request
            )
            if not is_changed:
                raise AdminStateConflictError(action.value)
            await session.commit()

    async def update_settings(
        self,
        actor: AdminActor,
        settings: RolloutSettings,
        request: Request | None = None,
        *,
        reauth: Reauth | None = None,
    ) -> None:
        """保存两个灰度设置，并写审计。

        打开自动灰度、缩短观察小时数等于提前放行，和放行一样要二次验证；关闭或加长不要求。

        Args:
            actor: 操作者。
            settings: 新的设置。
            request: 用来取操作者的来源地址，写进审计。
            reauth: 二次验证；给了就一定会验证，不管这次改动需不需要。

        Raises:
            AdminForbiddenError: 没有 ``release.manage``。
            InvalidInputError: 观察小时数超出范围。
            RolloutReauthRequiredError: 这次改动要二次验证，而 ``reauth`` 为空。
            ReauthFailedError: 二次验证没通过。
        """
        actor_row = await load_hub_actor(self._session_factory, actor.id, HubPermission.RELEASE_MANAGE)
        if not MIN_CANARY_HOURS <= settings.canary_hours <= MAX_CANARY_HOURS:
            raise InvalidInputError(HubSettingKey.CANARY_HOURS.value)
        if reauth is not None:
            await verify_reauth(self._hasher, self._totp, actor_row, reauth)
        now = now_millis()
        values = {
            HubSettingKey.IS_ROLLOUT_ENABLED: SETTING_TRUE if settings.is_enabled else SETTING_FALSE,
            HubSettingKey.CANARY_HOURS: str(settings.canary_hours),
        }
        detail = {"is_rollout_enabled": settings.is_enabled, "canary_hours": settings.canary_hours}
        async with self._session_factory() as session:
            if reauth is None and _is_faster(settings, await _load_settings(session)):
                raise RolloutReauthRequiredError("rollout settings need reauth")
            for key, value in values.items():
                await app_setting_dao.upsert_value(session, key, value, now)
            await self._audit.record_in(
                session, HubAuditAction.ROLLOUT_POLICY_CHANGE, actor=actor_row, detail=detail, request=request
            )
            await session.commit()

    # ------------------------------------------------------------------ 页面数据

    async def settings_for(self, actor: AdminActor) -> RolloutSettings | None:
        """系统设置页要显示的灰度设置；没有 ``release.manage`` 的人不显示，返回 None。"""
        try:
            await load_hub_actor(self._session_factory, actor.id, HubPermission.RELEASE_MANAGE)
        except AdminForbiddenError:
            return None
        async with self._session_factory() as session:
            return await _load_settings(session)

    async def list_releases(self, actor: AdminActor, *, page: int, size: int) -> ReleaseListing:
        """分页列出版本。

        Raises:
            AdminForbiddenError: 没有 ``release.view``。
        """
        await load_hub_actor(self._session_factory, actor.id, HubPermission.RELEASE_VIEW)
        async with self._session_factory() as session:
            listing = await release_dao.list_page(session, page=page, size=size)
            completed = [item.sequence for item in listing.rows if item.state == ReleaseState.COMPLETED]
            counted = await release_dao.count_results(session, completed)
            results = {sequence: counted.get(sequence, ReleaseResults()) for sequence in completed}
            return ReleaseListing(listing, results, await _load_settings(session), self._last_sync)

    async def get_detail(self, actor: AdminActor, sequence: int) -> ReleaseDetail:
        """一个版本的详情与灰度进度。

        Raises:
            AdminForbiddenError: 没有 ``release.view``。
            AdminTargetNotFoundError: 版本不存在。
        """
        actor_row = await load_hub_actor(self._session_factory, actor.id, HubPermission.RELEASE_VIEW)
        role = Role(actor_row.role)
        can_manage = has_hub_permission(role, HubPermission.RELEASE_MANAGE)
        async with self._session_factory() as session:
            release = await _get_existing(session, sequence)
            settings = await _load_settings(session)
            plan = await _build_plan(session, release, settings, now_millis())
            results = (await release_dao.count_results(session, (sequence,))).get(sequence, ReleaseResults())
        return ReleaseDetail(
            release=release,
            plan=plan,
            results=results,
            canary_hours=settings.canary_hours,
            can_approve=can_manage and release.state in APPROVABLE_STATES,
            can_pause=release.state in ACTIVE_STATES and has_hub_permission(role, HubPermission.RELEASE_PAUSE),
            can_resume=can_manage and release.state == ReleaseState.PAUSED,
            can_withdraw=can_manage and release.state in WITHDRAWABLE_STATES,
        )


def _waits_for_slot(node: Node, release: Release) -> bool:
    """自动更新的服务器能装这个分批推荐中的版本，但这一轮还没轮到过。"""
    return release.state == ReleaseState.ROLLING and is_eligible(node, release) and needs_slot(node, release)


async def _list_candidates(session: AsyncSession, node: Node) -> list[Release]:
    return await release_dao.list_candidates(
        session, RECOMMENDABLE_STATES, highest_sequence=node.highest_sequence, current_sequence=node.sequence
    )


async def _get_existing(session: AsyncSession, sequence: int) -> Release:
    release = await release_dao.get_release(session, sequence)
    if release is None:
        raise AdminTargetNotFoundError(str(sequence))
    return release


async def _build_plan(session: AsyncSession, release: Release, settings: RolloutSettings, now: int) -> RolloutPlan:
    nodes = await release_dao.list_rollout_nodes(session, release.sequence)
    owner_id = await app_setting_dao.get_initial_owner_id(session)
    return plan_rollout(release, nodes, RolloutPolicy(owner_id, settings.canary_hours), now)


async def _load_settings(session: AsyncSession) -> RolloutSettings:
    """读两个灰度设置；没保存过或库里的值无效时用默认值。"""
    stored = await app_setting_dao.list_values(session, SETTING_KEYS)
    enabled = stored.get(HubSettingKey.IS_ROLLOUT_ENABLED)
    is_enabled = DEFAULT_ROLLOUT_ENABLED if enabled is None else enabled == SETTING_TRUE
    text = stored.get(HubSettingKey.CANARY_HOURS, "")
    hours = int(text) if text.isdecimal() else DEFAULT_CANARY_HOURS
    is_valid = MIN_CANARY_HOURS <= hours <= MAX_CANARY_HOURS
    return RolloutSettings(is_enabled, hours if is_valid else DEFAULT_CANARY_HOURS)


def _is_faster(settings: RolloutSettings, current: RolloutSettings) -> bool:
    """新的设置会不会让版本更早推荐给别人的服务器：打开自动灰度，或缩短观察期。"""
    is_turned_on = settings.is_enabled and not current.is_enabled
    return is_turned_on or settings.canary_hours < current.canary_hours


def _to_release(manifest: ReleaseManifest, now: int) -> Release:
    return Release(
        sequence=manifest.sequence,
        version=manifest.version,
        min_sequence=manifest.min_sequence,
        security_sequence=manifest.security_sequence,
        install_sha256=manifest.files[INSTALL_SCRIPT_FILE_NAME].sha256,
        notes=manifest.notes,
        state=ReleaseState.AVAILABLE.value,
        created_at=int(manifest.created_at.timestamp()) * MILLIS_PER_SECOND,
        pause_reason="",
        gmt_create=now,
        gmt_modified=now,
    )


def _is_same_release(left: Release, right: Release) -> bool:
    fields = ("sequence", "version", "min_sequence", "security_sequence", "install_sha256", "notes", "created_at")
    return all(getattr(left, name) == getattr(right, name) for name in fields)


def _release_ref(release: Release) -> dict[str, object]:
    return {"version": release.version, "sequence": release.sequence}


def _reject_reason(error: ReleaseError) -> RejectReason:
    if isinstance(error, ReleaseConflictError):
        return RejectReason.CONFLICT
    return next((reason for kind, reason in REJECT_REASONS if isinstance(error, kind)), RejectReason.OTHER)
