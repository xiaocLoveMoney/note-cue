"""槽位的出口代理：把用户的代理同步到槽位（第 2 层 ``builtin:proxy``、第 3 层边车）。

规则见 ``CONTRACT-P2.md``「出口代理三层」与硬约束 23：带边车的槽位只写 ``egress.conf``，不带边车的（生产中只有 0 号）
只写 ``builtin:proxy``。配了代理而第 3 层没有生效时停掉实例，任何路径都不回落直连。
代理地址每次都从 ``UserSettingsService.get_egress_profile`` 现取，与第 1 层同源；日志与异常里不出现它。
"""

import asyncio
import logging
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Protocol

from note_cue.clock import now_millis
from note_cue.consts.egress_consts import ProxyScheme
from note_cue.consts.llbot_consts import LlbotInstancePhase
from note_cue.consts.slot_consts import (
    EGRESS_APPLY_TIMEOUT_SECONDS,
    SLOT_INSTANCE_NAME,
    SidecarMode,
    SidecarState,
    SlotState,
)
from note_cue.dao import qq_slot_dao
from note_cue.dao.database import SessionFactory
from note_cue.manager.egress import EgressError, InvalidProxyError, UserHttpClients, parse_proxy_url
from note_cue.manager.egress_sidecar import (
    SidecarConfig,
    SidecarConfigError,
    SidecarStatus,
    build_proxy_url,
    check_sidecar_compatible,
    read_config,
    read_status,
    remove_config,
    render_config,
    wait_applied,
    write_config,
)
from note_cue.manager.llbot_client import LlbotError
from note_cue.model.orm import QqSlot
from note_cue.service.errors import ServiceError
from note_cue.service.slot_gateways import LlbotGatewayPool
from note_cue.service.user_settings_service import UserSettingsService

logger = logging.getLogger(__name__)

NO_BUILTIN_PROXY = ""
"""``builtin:proxy`` 的空值：不走代理。"""

PROXY_DOWN_STATES = frozenset(
    {
        SidecarState.PROXY_AUTH_FAILED,
        SidecarState.PROXY_UNREACHABLE,
        SidecarState.PROXY_PROTOCOL_ERROR,
        SidecarState.PROXY_UNRESOLVABLE,
        SidecarState.PROXY_ADDRESS_BLOCKED,
        SidecarState.RELAY_ERROR,
    }
)
"""配置已生效但代理不可用：边车断网，不会泄露服务器 IP，流程照常继续。"""
WRITABLE_STATES = frozenset({SlotState.PROVISIONING, SlotState.ASSIGNED, SlotState.SUSPENDED})
"""有占用者、可以写出口配置的状态；回收中的槽位正要清空，不能再写进去。"""
HEALTHY_STATES = frozenset({SidecarState.DIRECT, SidecarState.ACTIVE})
RUNNING_PHASES = frozenset({LlbotInstancePhase.RUNNING, LlbotInstancePhase.STARTING})

SIDECAR_STATE_HINTS: dict[SidecarState, str] = {
    SidecarState.STARTING: "出口正在启动，暂时断网",
    SidecarState.DIRECT: "直接连接（没有配置代理）",
    SidecarState.ACTIVE: "全部 TCP 连接经代理",
    SidecarState.PROXY_UNREACHABLE: "连不上代理，QQ 已断网，不会改为直连",
    SidecarState.PROXY_AUTH_FAILED: "代理拒绝了账号口令，QQ 已断网，不会改为直连",
    SidecarState.PROXY_PROTOCOL_ERROR: "对端不是所填协议的代理，QQ 已断网，不会改为直连",
    SidecarState.PROXY_UNRESOLVABLE: "代理主机名解析不了，QQ 已断网，不会改为直连",
    SidecarState.PROXY_ADDRESS_BLOCKED: "代理地址指向内网或受限地址，已断网，请更换代理",
    SidecarState.INVALID_CONFIG: "出口配置无效，QQ 已断网，请联系管理员",
    SidecarState.NO_CONFIG: "还没有出口配置，QQ 处于断网状态",
    SidecarState.RELAY_ERROR: "代理中继没有启动，QQ 已断网，请联系管理员",
    SidecarState.FIREWALL_ERROR: "出口防火墙没有装好，QQ 已断网，请联系管理员",
}
"""边车状态给用户看的说明；QQ 页与设置页共用。"""
SIDECAR_UNKNOWN_HINT = "未知"
SYNC_PENDING_HINT = "等待同步新的代理设置"
SIDECAR_STALE_HINT = "出口边车异常，等待运维处理"


class SlotEgressSyncError(ServiceError):
    """代理没有同步到槽位，已标记待同步，由 ``retry_pending`` 重试；信息不含代理地址。"""


class ProxyChangeListener(Protocol):
    """用户保存或清除代理之后要通知的对象。"""

    async def on_proxy_changed(self, user_id: int) -> None:
        """该用户的代理设置已提交。"""
        ...


@dataclass(frozen=True, slots=True)
class SlotEgressView:
    """设置页「网络」标签要的槽位出口情况（只给槽位的占用者看）。

    Attributes:
        has_egress: 是否带边车；为假时 QQ 连接不走代理。
        is_suspended: 槽位是否暂停中，代理改动要到恢复时才生效。
        is_sync_pending: 代理是否还没同步到槽位。
        hint: 边车状态的中文说明；不带边车时为空。
        is_healthy: 边车在运行、设置已同步，且处于直连或代理可用状态。
        ordinal: 槽位在用户名下的位置。
    """

    has_egress: bool
    is_suspended: bool
    is_sync_pending: bool
    hint: str = ""
    is_healthy: bool = False
    ordinal: int | None = None


class SlotEgressService:
    """槽位出口代理服务（单例），实现 ``ProxyChangeListener``。

    同一个槽位的操作由 ``LlbotGatewayPool.slot_lock`` 串行：``on_proxy_changed`` 与 ``retry_pending`` 自己取锁，
    拿到锁之后重新读槽位状态与代理设置，所以并发保存时最后写进去的总是最新的设置，回收清掉配置之后也不会再被写回来。
    ``write_for_slot``、``clear_for_slot``、``apply_builtin_proxy`` 由已经持锁的 ``SlotService`` 调用，内部不取锁。
    """

    def __init__(
        self,
        session_factory: SessionFactory,
        user_settings: UserSettingsService,
        gateways: LlbotGatewayPool,
        http_clients: UserHttpClients,
    ) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            user_settings: 取用户的代理地址（与第 1 层同源）。
            gateways: 槽位网关池。
            http_clients: 第 1 层的 HTTP 客户端，代理变化时提前丢弃。
        """
        self._session_factory = session_factory
        self._user_settings = user_settings
        self._gateways = gateways
        self._http_clients = http_clients

    async def on_proxy_changed(self, user_id: int) -> None:
        """三层一起更新；第 3 层失败时停掉那个槽位的实例并标待同步。没有槽位的用户只更新第 1 层。

        有几个槽位时逐个切换，不让几个 QQ 一起掉线；一个失败不影响其余的。

        自己取 ``slot_lock``（不可重入），调用方不得持有；槽位正在分配或回收时会等它结束。

        Raises:
            SlotEgressSyncError: 有槽位没有同步成功；善后已经做完，调用方只需提示用户。
            DAOError: 读槽位列表失败。
        """
        await self._http_clients.invalidate(user_id)
        failed_ids = []
        for slot_id in await self._begin_change(user_id):
            try:
                is_done = await self._change_one(slot_id, user_id)
            except Exception:
                logger.exception("proxy not synced to slot, slot_id=%d", slot_id)
                is_done = False
            if not is_done:
                failed_ids.append(slot_id)
        if failed_ids:
            raise SlotEgressSyncError(f"proxy not synced to slots, slot_ids={failed_ids}")

    async def _begin_change(self, user_id: int) -> list[int]:
        """出口设置变了：列出用户的槽位，按位置升序。

        有几个时先全部标为待同步再逐个处理：中途进程退出，还没轮到的由 ``retry_pending`` 补上。
        """
        async with self._session_factory() as session:
            slot_ids = [slot.id for slot in await qq_slot_dao.list_by_user(session, user_id)]
            if len(slot_ids) > 1:
                await qq_slot_dao.mark_user_proxy_pending(session, user_id, WRITABLE_STATES, now_millis())
                await session.commit()
        return slot_ids

    async def _change_one(self, slot_id: int, user_id: int) -> bool:
        """把新的代理设置同步到一个槽位；返回假表示失败、已善后。暂停中的留到恢复时再写。"""
        async with self._gateways.slot_lock(slot_id):
            slot = await self._get_slot(slot_id)
            if slot is None or slot.user_id != user_id or slot.state not in WRITABLE_STATES:
                return True
            if slot.state == SlotState.SUSPENDED or (slot.state == SlotState.PROVISIONING and not slot.has_egress):
                await self._set_pending(slot_id, is_pending=True)
                return True
            return await self._sync(slot, user_id)

    async def on_role_changed(self, user_id: int) -> None:
        """用户成为或不再是 owner：按新角色重写全部槽位的出口配置（只有 owner 能用内网里的代理）。

        与 ``on_proxy_changed`` 不同，暂停中的槽位也立即写，几个槽位同时处理：一个正被别的流程占着时，
        其余的不能等着它继续访问内网。不再允许的代理会被拒绝：删掉旧配置并停掉实例。
        自己取 ``slot_lock``（不可重入），调用方不得持有。没有同步成功时留着待同步标记，由 ``retry_pending`` 重试。

        Raises:
            DAOError: 读槽位列表失败。
        """
        await self._http_clients.invalidate(user_id)
        slot_ids = await self._begin_change(user_id)
        await asyncio.gather(*(self._change_role_quietly(slot_id, user_id) for slot_id in slot_ids))

    async def _change_role_quietly(self, slot_id: int, user_id: int) -> None:
        try:
            await self._change_role_one(slot_id, user_id)
        except Exception:
            logger.exception("egress not rewritten after a role change, slot_id=%d", slot_id)

    async def _change_role_one(self, slot_id: int, user_id: int) -> None:
        async with self._gateways.slot_lock(slot_id):
            slot = await self._get_slot(slot_id)
            if slot is None or slot.user_id != user_id or slot.state not in WRITABLE_STATES:
                return
            if slot.state == SlotState.ASSIGNED or slot.has_egress:
                await self._sync(slot, user_id)
                return
            await self._set_pending(slot_id, is_pending=True)

    async def sync_saved(self) -> int:
        """启动时把已保存的代理补写到槽位，返回写了几个；已经一致的不动。单个失败只记日志，由 ``retry_pending`` 重试。

        只处理保存过代理的用户：没保存过的，0 号槽位的 ``builtin:proxy`` 可能是部署者在 LLBot 里自己填的，不能清掉。

        Raises:
            DAOError: 读槽位列表失败。
        """
        async with self._session_factory() as session:
            slots = await qq_slot_dao.list_by_state(session, {SlotState.ASSIGNED, SlotState.SUSPENDED})
        written = 0
        for slot in slots:
            try:
                written += slot.user_id is not None and await self._sync_saved_one(slot.id, slot.user_id)
            except Exception:
                logger.exception("saved proxy not synced at startup, slot_id=%d", slot.id)
        return written

    async def _sync_saved_one(self, slot_id: int, user_id: int) -> bool:
        async with self._gateways.slot_lock(slot_id):
            slot = await self._get_slot(slot_id)
            if slot is None or slot.user_id != user_id or slot.is_proxy_sync_pending:
                # 本来就待同步的由 retry_pending 处理
                return False
            is_suspended = slot.state == SlotState.SUSPENDED
            if slot.state != SlotState.ASSIGNED and not (is_suspended and slot.has_egress):
                return False
            if await self._is_up_to_date(slot, user_id):
                return False
            return await self._sync(slot, user_id)

    async def _is_up_to_date(self, slot: QqSlot, user_id: int) -> bool:
        """槽位里的配置是否已与保存的代理一致；没保存过代理也算一致。读不出来时算不一致，由 ``_sync`` 善后。"""
        try:
            if not (await self._user_settings.get_egress_profile(user_id)).proxy_url:
                return True
            if slot.egress_dir is None:
                return False
            expected = render_config(await self._desired_config(user_id))
        except (InvalidProxyError, SidecarConfigError):
            return False
        return await asyncio.to_thread(read_config, Path(slot.egress_dir)) == expected

    async def write_for_slot(self, slot_id: int, user_id: int) -> SidecarStatus | None:
        """启动实例之前写边车配置并等它生效；槽位不带边车时返回 None。成功后清掉待同步标记。

        返回的状态可能是「已生效，代理不可用」，此时边车断网，调用方照常继续。抛异常时不得启动实例。
        调用方须持有 ``slot_lock``（不可重入），这里不取锁。

        Raises:
            SidecarConfigError: 代理不兼容、写入失败，或槽位已不归这个用户。
            TimeoutError: 边车没有在时限内读到新配置。
        """
        slot = await self._get_slot(slot_id)
        if slot is None or slot.user_id != user_id or slot.state not in WRITABLE_STATES:
            raise SidecarConfigError(f"slot is not held by this user, slot_id={slot_id}")
        if not slot.has_egress:
            return None
        await self._set_pending(slot_id, is_pending=True)
        status = await self._apply_sidecar(slot, user_id)
        await self._set_pending(slot_id, is_pending=False)
        return status

    async def clear_for_slot(self, slot_id: int) -> None:
        """回收时删除 ``egress.conf`` 让槽位断网；槽位不带边车时什么都不做。

        调用方须持有 ``slot_lock``（不可重入），这里不取锁。

        Raises:
            SidecarConfigError: 删除失败。
        """
        slot = await self._get_slot(slot_id)
        if slot is not None and slot.egress_dir is not None:
            await asyncio.to_thread(remove_config, Path(slot.egress_dir))

    async def apply_builtin_proxy(self, slot_id: int, user_id: int) -> None:
        """不带边车的槽位写 ``builtin:proxy``（没配代理时写空串）；带边车的槽位什么都不做。

        代理不允许使用时先清空旧值再抛出：例如 owner 转让之后，原来的内网代理不能继续留在 LLBot 里。
        不停实例：这类槽位的 QQ 连接本来就不走这个代理，停了只会让 QQ 掉线。

        调用方须持有 ``slot_lock``（不可重入），这里不取锁。

        Raises:
            LlbotError: LLBot 不可用或拒绝。
            EgressError: 保存的代理地址读不出来，或不允许使用。
        """
        slot = await self._get_slot(slot_id)
        if slot is None or slot.has_egress or slot.user_id != user_id:
            return
        client = await self._gateways.client_for(slot_id)
        try:
            proxy_url = (await self._user_settings.get_allowed_proxy(user_id)).proxy_url
        except EgressError:
            await client.set_proxy(NO_BUILTIN_PROXY)
            raise
        await client.set_proxy(_to_builtin_proxy(proxy_url))

    async def check_user_proxy(self, user_id: int) -> None:
        """检查用户已保存的代理能否用于槽位；没配代理视为可以。

        Raises:
            SidecarConfigError: 与边车不兼容或读不出来；``str(e)`` 可直接展示。
        """
        try:
            proxy_url = (await self._user_settings.get_egress_profile(user_id)).proxy_url
            if proxy_url:
                check_sidecar_compatible(parse_proxy_url(proxy_url))
        except InvalidProxyError as e:
            raise SidecarConfigError(str(e)) from None

    async def sidecar_status(self, user_id: int, ordinal: int | None = None) -> SidecarStatus | None:
        """用户某个槽位的边车状态；没有这个槽位、不带边车或读不到状态时返回 None。

        Args:
            user_id: 用户。
            ordinal: 槽位的位置；None 表示位置最小的那个。
        """
        async with self._session_factory() as session:
            slots = await qq_slot_dao.list_by_user(session, user_id)
        slot = next((slot for slot in slots if ordinal is None or slot.ordinal == ordinal), None)
        return None if slot is None else await _read_slot_status(slot)

    async def views_for_user(self, user_id: int) -> tuple[SlotEgressView, ...]:
        """设置页要的各槽位出口情况，按位置升序；没有槽位时为空元组。

        Raises:
            DAOError: 读库失败。
        """
        async with self._session_factory() as session:
            slots = await qq_slot_dao.list_by_user(session, user_id)
        return tuple([await self._to_view(slot) for slot in slots])

    @staticmethod
    async def _to_view(slot: QqSlot) -> SlotEgressView:
        view = SlotEgressView(
            slot.has_egress, slot.state == SlotState.SUSPENDED, slot.is_proxy_sync_pending, ordinal=slot.ordinal
        )
        if not slot.has_egress:
            return view
        status, now = await _read_slot_status(slot), now_millis()
        if status is None or status.is_stale(now):
            return replace(view, hint=SIDECAR_STALE_HINT)
        if view.is_sync_pending:
            # 边车报告的还是旧配置的状态，不能显示成「已经代理」
            return replace(view, hint=SYNC_PENDING_HINT)
        return replace(view, hint=describe_sidecar(status, now), is_healthy=status.state in HEALTHY_STATES)

    async def retry_pending(self) -> int:
        """重试没同步成功的槽位，返回这次成功的个数；单个失败只记日志，下次再试。

        逐个槽位自己取 ``slot_lock``（不可重入），调用方不得持有任何一把。

        Raises:
            DAOError: 读待同步列表失败。
        """
        async with self._session_factory() as session:
            slot_ids = [slot.id for slot in await qq_slot_dao.list_sync_pending(session)]
        synced = 0
        for slot_id in slot_ids:
            try:
                synced += await self._retry_one(slot_id)
            except Exception:
                logger.exception("proxy sync retry failed, slot_id=%d", slot_id)
        return synced

    async def _retry_one(self, slot_id: int) -> bool:
        async with self._gateways.slot_lock(slot_id):
            slot = await self._get_slot(slot_id)
            if slot is None or not slot.is_proxy_sync_pending or slot.user_id is None:
                return False
            is_suspended = slot.state == SlotState.SUSPENDED
            # 分配中的由分配流程自己写；暂停中又不带边车的，实例停着写不进去，恢复后再补
            if slot.state != SlotState.ASSIGNED and not (is_suspended and slot.has_egress):
                return False
            return await self._sync(slot, slot.user_id)

    async def _sync(self, slot: QqSlot, user_id: int) -> bool:
        """把当前设置同步到槽位，返回是否成功；失败时已善后。调用方持有该槽位的锁。"""
        # 先标记再动手：中途进程退出时，下次启动后的 reconcile 会补上
        was_pending = slot.is_proxy_sync_pending
        await self._set_pending(slot.id, is_pending=True)
        try:
            if slot.has_egress:
                await self._apply_sidecar(slot, user_id)
                if was_pending and slot.state == SlotState.ASSIGNED and slot.fault is None:
                    await self._ensure_running(slot.id)
            else:
                await self.apply_builtin_proxy(slot.id, user_id)
        except (SidecarConfigError, TimeoutError, LlbotError, EgressError) as e:
            logger.warning("proxy not synced to slot, slot_id=%d, error=%s", slot.id, type(e).__name__)
            return False
        await self._set_pending(slot.id, is_pending=False)
        logger.info("proxy synced to slot, slot_id=%d", slot.id)
        return True

    async def _apply_sidecar(self, slot: QqSlot, user_id: int) -> SidecarStatus:
        """写 ``egress.conf`` 并等它生效；要走代理而没有生效时停掉实例再抛出原来的异常。"""
        is_proxied = True
        try:
            config = await self._desired_config(user_id)
            is_proxied = config.mode == SidecarMode.PROXY
            return await _write_and_wait(slot, config)
        except (SidecarConfigError, TimeoutError) as e:
            # 清除代理失败时边车维持原来的代理，不会泄露服务器 IP，不用停
            if is_proxied:
                await self._cut_off(slot, should_remove_config=isinstance(e, SidecarConfigError))
            raise

    async def _desired_config(self, user_id: int) -> SidecarConfig:
        try:
            profile = await self._user_settings.get_allowed_proxy(user_id)
        except EgressError as e:
            raise SidecarConfigError(str(e)) from None
        if not profile.proxy_url:
            return SidecarConfig(SidecarMode.DIRECT)
        # 只有 owner 可以用内网里的代理；其他用户由边车在每次解析后拦下受限网段
        return SidecarConfig(SidecarMode.PROXY, profile.proxy_url, is_private_allowed=profile.is_trusted)

    async def _cut_off(self, slot: QqSlot, *, should_remove_config: bool) -> None:
        """不让实例继续按旧配置出网：删掉没能替换的旧配置，并停掉实例。两步互不依赖，失败都只记日志。

        超时的情况不删：新配置已经在文件里，边车恢复后就会按它走代理。
        """
        if should_remove_config and slot.egress_dir is not None:
            try:
                await asyncio.to_thread(remove_config, Path(slot.egress_dir))
            except SidecarConfigError:
                logger.exception("cannot remove stale egress config, slot_id=%d", slot.id)
        try:
            await (await self._gateways.for_slot(slot.id)).stop_instance(SLOT_INSTANCE_NAME)
        except LlbotError as e:
            logger.error("cannot stop instance after proxy failure, slot_id=%d, error=%s", slot.id, type(e).__name__)

    async def _ensure_running(self, slot_id: int) -> None:
        """实例因为上次同步失败被停掉时重新启动。"""
        gateway = await self._gateways.for_slot(slot_id)
        phases = {instance.name: instance.phase for instance in await gateway.list_instances()}
        if phases.get(SLOT_INSTANCE_NAME) not in RUNNING_PHASES:
            await gateway.start_instance(SLOT_INSTANCE_NAME)

    async def _get_slot(self, slot_id: int) -> QqSlot | None:
        async with self._session_factory() as session:
            return await qq_slot_dao.get_slot(session, slot_id)

    async def _set_pending(self, slot_id: int, *, is_pending: bool) -> None:
        async with self._session_factory() as session:
            await qq_slot_dao.set_proxy_sync_pending(session, slot_id, is_pending, now_millis())
            await session.commit()


def describe_sidecar(status: SidecarStatus | None, now: int) -> str:
    """边车状态的中文说明；读不到状态或很久没更新时提示边车异常。

    Args:
        status: ``sidecar_status`` 的结果。
        now: 当前毫秒时间戳。
    """
    if status is None or status.is_stale(now):
        return SIDECAR_STALE_HINT
    return SIDECAR_UNKNOWN_HINT if status.state is None else SIDECAR_STATE_HINTS[status.state]


async def _write_and_wait(slot: QqSlot, config: SidecarConfig) -> SidecarStatus:
    if slot.egress_dir is None:
        raise SidecarConfigError(f"slot has no egress dir, slot_id={slot.id}")
    egress_dir = Path(slot.egress_dir)
    digest = await asyncio.to_thread(write_config, egress_dir, config)
    status = await wait_applied(egress_dir, digest, EGRESS_APPLY_TIMEOUT_SECONDS)
    if status.is_ready(config.mode) or (config.mode == SidecarMode.PROXY and status.state in PROXY_DOWN_STATES):
        return status
    if status.state == SidecarState.INVALID_CONFIG:
        logger.error("sidecar rejected the config written by note-cue, slot_id=%d", slot.id)
    raise SidecarConfigError(f"sidecar did not apply the config, slot_id={slot.id}, state={status.state}")


async def _read_slot_status(slot: QqSlot) -> SidecarStatus | None:
    if slot.egress_dir is None:
        return None
    return await asyncio.to_thread(read_status, Path(slot.egress_dir))


def _to_builtin_proxy(proxy_url: str) -> str:
    """转成 ``builtin:proxy`` 认的写法：它不认 ``socks5h``，改写成 ``socks5``；空串原样返回。"""
    if not proxy_url:
        return NO_BUILTIN_PROXY
    config = parse_proxy_url(proxy_url)
    if config.scheme == ProxyScheme.SOCKS5H:
        config = replace(config, scheme=ProxyScheme.SOCKS5)
    return build_proxy_url(config)
