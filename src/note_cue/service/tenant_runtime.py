"""按槽位的 QQ 接入运行时：一个槽位对应一套 OneBot 监听、接入、同步与 QQ 登录服务，一个用户可以有几套。

运行时之间互不影响：任何一个的异常只记该用户的日志。落库用的 ``user_id`` 来自槽位绑定，不来自 OneBot 事件内容。
"""

import asyncio
import logging
from collections import defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from functools import partial
from typing import Protocol

from note_cue.clock import now_millis
from note_cue.config import Settings
from note_cue.consts.onebot_consts import (
    RECONNECT_BACKOFF_FACTOR,
    RECONNECT_INITIAL_DELAY_SECONDS,
    RECONNECT_MAX_DELAY_SECONDS,
)
from note_cue.consts.slot_consts import LEGACY_SLOT_ID, TENANT_JOB_CONCURRENCY, TENANT_JOB_TIMEOUT_SECONDS
from note_cue.dao import qq_slot_dao
from note_cue.dao.database import SessionFactory
from note_cue.manager.llbot_client import LlbotClient
from note_cue.manager.onebot_client import OneBotClient, OneBotConnectionError
from note_cue.manager.secret_box import SecretBox, SecretDecryptError
from note_cue.service.errors import ServiceError
from note_cue.service.ingest_locks import IngestLocks
from note_cue.service.ingest_service import IngestService
from note_cue.service.profile_service import ProfileService
from note_cue.service.qq_device_service import QqDeviceService
from note_cue.service.qq_login_service import QqLoginService
from note_cue.service.qq_password_login_service import QqPasswordLoginService
from note_cue.service.slot_gateways import LlbotGatewayPool
from note_cue.service.slot_password_store import SlotNotFoundError
from note_cue.service.sync_service import SyncService

logger = logging.getLogger(__name__)

LISTENER_STOP_GRACE_SECONDS = 3.0
"""停运行时时，等已收到的消息处理完的上限；超时的丢弃，由下次连上后的补漏取回。"""


class NoRuntimeError(ServiceError, OneBotConnectionError):
    """用户没有运行中的槽位。

    同时是 ``OneBotConnectionError``：对 QQ 私聊推送来说就是「没连上」，``QQPrivateNotifier`` 据此记为推送失败。
    """

    def __init__(self, user_id: int) -> None:
        super().__init__(f"no running qq slot, user_id={user_id}")
        self.user_id = user_id


class SlotSelectionRequiredError(ServiceError):
    """用户有几个运行中的槽位，请求没有指明是哪一个（地址里缺 ``slot`` 参数）。"""


class RuntimeConfigError(ServiceError):
    """槽位的配置不足以建运行时，例如 OneBot token 解不开。"""


async def run_tenant_job(
    work: Callable[[], Awaitable[object]],
    *,
    job_name: str,
    user_id: int,
    semaphore: asyncio.Semaphore,
    timeout_seconds: float,
) -> None:
    """执行一个用户的一次任务：受并发上限与总时限约束，失败或超时只记该用户的日志，不外泄。

    Args:
        work: 要执行的任务。
        job_name: 任务名，只用于日志。
        user_id: 任务属于哪个用户，只用于日志。
        semaphore: 同一个任务的各用户共用，限制同时执行的个数。
        timeout_seconds: 总时限，从轮到它执行时算起；到时取消。
    """
    async with semaphore:
        try:
            async with asyncio.timeout(timeout_seconds) as deadline:
                await work()
        except Exception:
            if deadline.expired():
                logger.error(
                    "scheduled job timed out, job=%s, user_id=%d, timeout_seconds=%s",
                    job_name,
                    user_id,
                    timeout_seconds,
                )
                return
            logger.exception("scheduled job failed, job=%s, user_id=%d", job_name, user_id)


def create_onebot_client(ws_url: str, token: str) -> OneBotClient:
    """创建 OneBot 客户端（测试里会被替换：没有放行的端口一律不连）。"""
    return OneBotClient(ws_url, token)


@dataclass(frozen=True, slots=True)
class Presence:
    """一个用户的 QQ 在线情况。"""

    online: int
    """已连上的个数。"""
    total: int
    """运行中的个数。"""


@dataclass(slots=True)
class TenantRuntime:
    """一个槽位的运行时；各服务都只连自己的槽位。"""

    user_id: int
    slot_id: int
    llbot: LlbotClient
    onebot: OneBotClient
    ingest: IngestService
    sync: SyncService
    qq_login: QqLoginService
    qq_device: QqDeviceService
    qq_password_login: QqPasswordLoginService
    ordinal: int | None = None
    """槽位在用户名下的位置，由 ``TenantRegistry`` 在启动时填入。"""
    _listener: asyncio.Task[None] | None = field(default=None, init=False, repr=False)

    @property
    def is_connected(self) -> bool:
        """OneBot 是否已连上并拿到登录信息。"""
        return self.sync.is_connected

    @property
    def duplicate_ordinal(self) -> int | None:
        """登录的 QQ 已在用户的另一个位置登录时，那个位置；此时本运行时不采集。没有重复为 None。"""
        return self.sync.duplicate_ordinal

    async def start(self) -> None:
        """开始监听 OneBot（后台任务，断线自动重连）；已在监听时什么都不做。"""
        if self._listener is None:
            self._listener = asyncio.create_task(self._listen(), name=f"onebot-listener-{self.user_id}-{self.slot_id}")

    async def stop(self) -> None:
        """停止监听，并把接入服务里没落库的消息做最后一次落库。不关网关（归网关池）；停掉的运行时不能再启动。

        返回（或抛出）时监听任务一定已经结束，不会再往该用户名下写数据。
        """
        listener, self._listener = self._listener, None
        was_connected = self.onebot.is_connected
        try:
            await self.onebot.stop()
            if listener is not None and was_connected:
                await asyncio.wait([listener], timeout=LISTENER_STOP_GRACE_SECONDS)
        finally:
            if listener is not None:
                listener.cancel()
                await asyncio.wait([listener])
            await self.ingest.close()

    async def _listen(self) -> None:
        """常驻监听。断线重连由 ``OneBotClient`` 负责；它因预期之外的异常退出时，在这里退避后重新开始。"""
        delay = RECONNECT_INITIAL_DELAY_SECONDS
        loop = asyncio.get_running_loop()
        while True:
            started_at = loop.time()
            try:
                await self.onebot.run(self.ingest.ingest_event, self.sync.on_connected)
                return
            except Exception:
                if loop.time() - started_at > RECONNECT_MAX_DELAY_SECONDS:
                    # 已经正常跑过一阵，不接着上次的间隔加长
                    delay = RECONNECT_INITIAL_DELAY_SECONDS
                logger.exception(
                    "onebot listener crashed, user_id=%d, slot_id=%d, retry in %.0fs", self.user_id, self.slot_id, delay
                )
            await asyncio.sleep(delay)
            delay = min(delay * RECONNECT_BACKOFF_FACTOR, RECONNECT_MAX_DELAY_SECONDS)


class RuntimeFactory(Protocol):
    """建运行时；测试可以换成假的。"""

    async def build(self, user_id: int, slot_id: int) -> TenantRuntime:
        """建一个还没开始监听的运行时。"""
        ...


class DefaultRuntimeFactory:
    """按槽位绑定建运行时。"""

    def __init__(
        self,
        session_factory: SessionFactory,
        settings: Settings,
        box: SecretBox,
        gateways: LlbotGatewayPool,
        profiles: ProfileService,
        follow_up_window_millis: int,
    ) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            settings: 0 号槽位的 OneBot 地址与 token。
            box: 系统级 ``SecretBox``，解密其他槽位的 OneBot token。
            gateways: 槽位网关池。
            profiles: 画像与群分级服务。
            follow_up_window_millis: 连续消息的聚合窗口。
        """
        self._session_factory = session_factory
        self._settings = settings
        self._box = box
        self._gateways = gateways
        self._profiles = profiles
        self._follow_up_window_millis = follow_up_window_millis
        self._ingest_locks = IngestLocks()
        """全部运行时共用：同一账号的几个 QQ 写同一个群时要排队。"""

    async def build(self, user_id: int, slot_id: int) -> TenantRuntime:
        """建一个还没开始监听的运行时。

        Raises:
            SlotNotFoundError: 库里没有这个槽位。
            RuntimeConfigError: 槽位没有 OneBot token，或解不开。
            DAOError: 读库失败。
        """
        ws_url, token = await self._onebot_endpoint(slot_id)
        llbot = await self._gateways.client_for(slot_id)
        ingest = IngestService(
            self._session_factory,
            user_id,
            self._profiles,
            self._follow_up_window_millis,
            slot_id=slot_id,
            locks=self._ingest_locks,
        )
        return TenantRuntime(
            user_id=user_id,
            slot_id=slot_id,
            llbot=llbot,
            onebot=create_onebot_client(ws_url, token),
            ingest=ingest,
            sync=SyncService(ingest),
            qq_login=QqLoginService(llbot),
            qq_device=QqDeviceService(llbot),
            qq_password_login=QqPasswordLoginService(llbot),
        )

    async def _onebot_endpoint(self, slot_id: int) -> tuple[str, str]:
        if slot_id == LEGACY_SLOT_ID:
            return self._settings.onebot_ws_url, self._settings.onebot_token.get_secret_value()
        async with self._session_factory() as session:
            slot = await qq_slot_dao.get_slot(session, slot_id)
        if slot is None:
            raise SlotNotFoundError(slot_id)
        if not slot.onebot_token_cipher:
            raise RuntimeConfigError(f"slot has no onebot token, slot_id={slot_id}")
        try:
            return slot.onebot_ws_url, self._box.decrypt(slot.onebot_token_cipher)
        except SecretDecryptError as e:
            raise RuntimeConfigError(f"onebot token cannot be decrypted, slot_id={slot_id}") from e


class TenantRegistry:
    """全部运行时的登记处（单例），以槽位编号为键：一个用户可以有几个。同一个槽位的启停串行，不同槽位互不等待。"""

    def __init__(
        self,
        session_factory: SessionFactory,
        factory: RuntimeFactory,
        *,
        max_concurrency: int = TENANT_JOB_CONCURRENCY,
        job_timeout_seconds: float = TENANT_JOB_TIMEOUT_SECONDS,
    ) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            factory: 建运行时的工厂。
            max_concurrency: ``for_each_running`` 同时处理的用户数、``start_all`` 同时启动的运行时数上限。
            job_timeout_seconds: ``for_each_running`` 里单个运行时的总时限。
        """
        self._session_factory = session_factory
        self._factory = factory
        self._max_concurrency = max_concurrency
        self._job_timeout_seconds = job_timeout_seconds
        self._runtimes: dict[int, TenantRuntime] = {}
        self._starting: dict[int, int] = {}
        """正在启动、还没登记的槽位 → 占用者，``stop_user`` 靠它不漏掉这些槽位。"""
        self._locks: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._is_closed = False

    async def start_all(self) -> int:
        """启动全部可运行槽位的运行时，返回启动成功的个数；单个失败只记日志。

        Raises:
            DAOError: 读槽位列表失败。
        """
        async with self._session_factory() as session:
            runnable = await qq_slot_dao.list_runnable(session)
        semaphore = asyncio.Semaphore(self._max_concurrency)

        async def start_one(slot_id: int, user_id: int) -> bool:
            async with semaphore:
                try:
                    return await self.start(slot_id) is not None
                except Exception:
                    logger.exception("tenant runtime failed to start, user_id=%d, slot_id=%d", user_id, slot_id)
                    return False

        results = await asyncio.gather(*(start_one(slot.id, user_id) for slot, user_id in runnable))
        started = sum(results)
        logger.info("tenant runtimes started, count=%d, runnable=%d", started, len(runnable))
        return started

    async def start(self, slot_id: int) -> TenantRuntime | None:
        """启动某个槽位的运行时；已在运行就先停再起。槽位不可运行（或应用正在退出）返回 None。

        Raises:
            ServiceError: 槽位配置不足以建运行时。
            DAOError: 读库失败。
        """
        async with self._locks[slot_id]:
            await self._stop_locked(slot_id)
            if self._is_closed:
                return None
            async with self._session_factory() as session:
                runnable = await qq_slot_dao.list_runnable(session, slot_id=slot_id)
                if not runnable:
                    return None
                slot, user_id = runnable[0]
                self._starting[slot_id] = user_id
            try:
                runtime = await self._factory.build(user_id, slot_id)
                runtime.ordinal = slot.ordinal
                runtime.sync.is_slot_online = self.is_slot_online
                await runtime.start()
                self._runtimes[slot_id] = runtime
            finally:
                self._starting.pop(slot_id, None)
            logger.info("tenant runtime started, user_id=%d, slot_id=%d", user_id, slot_id)
            return runtime

    async def stop(self, slot_id: int) -> None:
        """停掉某个槽位的运行时；没有在运行时什么都不做，正在启动的等它启动完再停。"""
        async with self._locks[slot_id]:
            await self._stop_locked(slot_id)

    async def stop_user(self, user_id: int) -> None:
        """停掉某个用户的全部运行时，包括正在启动的；只看内存，数据库读不了时也能停。"""
        running = [slot_id for slot_id, runtime in self._runtimes.items() if runtime.user_id == user_id]
        starting = [slot_id for slot_id, owner_id in self._starting.items() if owner_id == user_id]
        await asyncio.gather(*(self.stop(slot_id) for slot_id in dict.fromkeys(running + starting)))

    def get(self, slot_id: int) -> TenantRuntime | None:
        """槽位的运行时；没有返回 None。"""
        return self._runtimes.get(slot_id)

    def for_user(self, user_id: int) -> tuple[TenantRuntime, ...]:
        """用户的全部运行时，按位置升序；没有时为空元组。"""
        owned = (runtime for runtime in self._runtimes.values() if runtime.user_id == user_id)
        return tuple(sorted(owned, key=_position))

    def require(self, user_id: int, ordinal: int | None = None) -> TenantRuntime:
        """用户在某个位置上的运行时。

        Args:
            user_id: 用户。
            ordinal: 位置，来自地址参数 ``slot``；None 表示用户只有一个运行时时取它。

        Raises:
            NoRuntimeError: 该用户没有运行中的槽位，或这个位置上没有（别人的位置同样查不到）。
            SlotSelectionRequiredError: 没有指明位置，而用户有几个运行时。
        """
        runtimes = self.for_user(user_id)
        if ordinal is not None:
            runtimes = tuple(runtime for runtime in runtimes if runtime.ordinal == ordinal)
        if not runtimes:
            raise NoRuntimeError(user_id)
        if len(runtimes) > 1:
            raise SlotSelectionRequiredError(f"slot ordinal is required, user_id={user_id}")
        return runtimes[0]

    def presence(self, user_id: int) -> Presence:
        """用户有几个 QQ 在线、几个在运行。只看内存，暂停、准备中的槽位不计入。"""
        runtimes = self.for_user(user_id)
        return Presence(online=sum(runtime.is_connected for runtime in runtimes), total=len(runtimes))

    def is_slot_online(self, slot_id: int) -> bool:
        """这个槽位的 OneBot 是否已连上。"""
        runtime = self._runtimes.get(slot_id)
        return runtime is not None and runtime.is_connected

    def is_online(self, user_id: int) -> bool:
        """该用户是否至少有一个 QQ 已连上。"""
        return self.presence(user_id).online > 0

    def online_user_ids(self) -> frozenset[int]:
        """至少有一个 QQ 已连上的全部用户。"""
        return frozenset(runtime.user_id for runtime in self._runtimes.values() if runtime.is_connected)

    async def for_each_running(self, func: Callable[[TenantRuntime], Awaitable[object]], *, job_name: str) -> None:
        """对每个运行时执行 ``func``；单个失败或超时只记该用户的日志。

        按用户分组：同一个用户的几个串行，不同用户并发（有上限），所以 QQ 多的用户不会占满并发。
        时限按单个运行时算。

        Args:
            func: 要执行的任务。
            job_name: 任务名，只用于日志。
        """
        semaphore = asyncio.Semaphore(self._max_concurrency)
        groups: defaultdict[int, list[TenantRuntime]] = defaultdict(list)
        for runtime in sorted(self._runtimes.values(), key=_position):
            groups[runtime.user_id].append(runtime)

        async def run_one(runtime: TenantRuntime) -> None:
            if self._runtimes.get(runtime.slot_id) is not runtime:
                # 排队期间已被停掉或换成新的
                return
            await func(runtime)

        async def run_group(user_id: int, runtimes: list[TenantRuntime]) -> None:
            for runtime in runtimes:
                await run_tenant_job(
                    partial(run_one, runtime),
                    job_name=job_name,
                    user_id=user_id,
                    semaphore=semaphore,
                    timeout_seconds=self._job_timeout_seconds,
                )

        await asyncio.gather(*(run_group(user_id, runtimes) for user_id, runtimes in groups.items()))

    async def record_presence(self) -> int:
        """把已连上的运行时对应槽位的「QQ 最近在线时间」更新为当前时间，返回个数。

        Raises:
            DAOError: 写库失败。
        """
        slot_ids = [slot_id for slot_id, runtime in self._runtimes.items() if runtime.is_connected]
        if not slot_ids:
            return 0
        async with self._session_factory() as session:
            await qq_slot_dao.touch_online(session, slot_ids, now_millis())
            await session.commit()
        return len(slot_ids)

    async def send_private_message(self, user_id: int, qq_user_id: int, text: str) -> None:
        """经某个用户位置最小的在线 QQ 发一条私聊消息；都不在线时按位置最小的那个报错。

        Raises:
            NoRuntimeError: 该用户没有运行中的槽位。
            OneBotError / OneBotConnectionError / TimeoutError: 发送失败。
        """
        runtimes = self.for_user(user_id)
        if not runtimes:
            raise NoRuntimeError(user_id)
        sender = next((runtime for runtime in runtimes if runtime.is_connected), runtimes[0])
        await sender.sync.send_private_message(qq_user_id, text)

    async def aclose(self) -> None:
        """同时停掉全部运行时，之后不再启动新的；要在网关池与数据库引擎关闭之前调用，可重复调用。"""
        self._is_closed = True
        await asyncio.gather(*(self.stop(slot_id) for slot_id in list(self._locks)))

    async def _stop_locked(self, slot_id: int) -> None:
        """停掉并移除运行时；调用方已持有该槽位的锁。

        收尾出错只记日志：监听任务此时已经结束，不应妨碍随后的重建、回收或其他槽位的停止。
        """
        runtime = self._runtimes.pop(slot_id, None)
        if runtime is None:
            return
        try:
            await runtime.stop()
        except Exception:
            logger.exception("tenant runtime cleanup failed, user_id=%d, slot_id=%d", runtime.user_id, slot_id)
            return
        logger.info("tenant runtime stopped, user_id=%d, slot_id=%d", runtime.user_id, slot_id)


def _position(runtime: TenantRuntime) -> tuple[bool, int, int]:
    """按位置升序的排序键；没有位置的排在最后。"""
    return runtime.ordinal is None, runtime.ordinal or 0, runtime.slot_id
