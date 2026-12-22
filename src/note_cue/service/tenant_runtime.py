"""按用户的 QQ 接入运行时：一个用户的槽位对应一套 OneBot 监听、接入、同步与 QQ 登录服务。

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


@dataclass(slots=True)
class TenantRuntime:
    """一个用户的运行时；各服务都只连自己的槽位。"""

    user_id: int
    slot_id: int
    llbot: LlbotClient
    onebot: OneBotClient
    ingest: IngestService
    sync: SyncService
    qq_login: QqLoginService
    qq_device: QqDeviceService
    qq_password_login: QqPasswordLoginService
    _listener: asyncio.Task[None] | None = field(default=None, init=False, repr=False)

    @property
    def is_connected(self) -> bool:
        """OneBot 是否已连上并拿到登录信息。"""
        return self.sync.is_connected

    async def start(self) -> None:
        """开始监听 OneBot（后台任务，断线自动重连）；已在监听时什么都不做。"""
        if self._listener is None:
            self._listener = asyncio.create_task(self._listen(), name=f"onebot-listener-{self.user_id}")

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

    async def build(self, user_id: int, slot_id: int) -> TenantRuntime:
        """建一个还没开始监听的运行时。

        Raises:
            SlotNotFoundError: 库里没有这个槽位。
            RuntimeConfigError: 槽位没有 OneBot token，或解不开。
            DAOError: 读库失败。
        """
        ws_url, token = await self._onebot_endpoint(slot_id)
        llbot = await self._gateways.client_for(slot_id)
        ingest = IngestService(self._session_factory, user_id, self._profiles, self._follow_up_window_millis)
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
    """全部用户运行时的登记处（单例）。同一个用户的启停串行，不同用户互不等待。"""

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
            max_concurrency: ``for_each_running`` 与 ``start_all`` 同时处理的用户数上限。
            job_timeout_seconds: ``for_each_running`` 里单个用户的总时限。
        """
        self._session_factory = session_factory
        self._factory = factory
        self._max_concurrency = max_concurrency
        self._job_timeout_seconds = job_timeout_seconds
        self._runtimes: dict[int, TenantRuntime] = {}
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

        async def start_one(user_id: int) -> bool:
            async with semaphore:
                try:
                    return await self.start(user_id) is not None
                except Exception:
                    logger.exception("tenant runtime failed to start, user_id=%d", user_id)
                    return False

        results = await asyncio.gather(*(start_one(user_id) for _, user_id in runnable))
        started = sum(results)
        logger.info("tenant runtimes started, count=%d, runnable=%d", started, len(runnable))
        return started

    async def start(self, user_id: int) -> TenantRuntime | None:
        """启动某个用户的运行时；已在运行就先停再起。没有可运行的槽位（或应用正在退出）返回 None。

        Raises:
            ServiceError: 槽位配置不足以建运行时。
            DAOError: 读库失败。
        """
        async with self._locks[user_id]:
            await self._stop_locked(user_id)
            if self._is_closed:
                return None
            async with self._session_factory() as session:
                runnable = await qq_slot_dao.list_runnable(session, user_id)
            if not runnable:
                return None
            slot, _ = runnable[0]
            runtime = await self._factory.build(user_id, slot.id)
            await runtime.start()
            self._runtimes[user_id] = runtime
            logger.info("tenant runtime started, user_id=%d, slot_id=%d", user_id, slot.id)
            return runtime

    async def stop(self, user_id: int) -> None:
        """停掉某个用户的运行时；没有在运行时什么都不做。"""
        async with self._locks[user_id]:
            await self._stop_locked(user_id)

    def get(self, user_id: int) -> TenantRuntime | None:
        """用户的运行时；没有返回 None。"""
        return self._runtimes.get(user_id)

    def require(self, user_id: int) -> TenantRuntime:
        """用户的运行时。

        Raises:
            NoRuntimeError: 该用户没有运行中的槽位。
        """
        runtime = self._runtimes.get(user_id)
        if runtime is None:
            raise NoRuntimeError(user_id)
        return runtime

    def is_online(self, user_id: int) -> bool:
        """该用户的 OneBot 是否已连上。"""
        runtime = self._runtimes.get(user_id)
        return runtime is not None and runtime.is_connected

    def online_user_ids(self) -> frozenset[int]:
        """OneBot 已连上的全部用户。"""
        return frozenset(user_id for user_id, runtime in self._runtimes.items() if runtime.is_connected)

    async def for_each_running(self, func: Callable[[TenantRuntime], Awaitable[object]], *, job_name: str) -> None:
        """对每个运行时并发执行 ``func``（有并发上限，每个用户有总时限）；单个失败或超时只记该用户的日志。

        Args:
            func: 要执行的任务。
            job_name: 任务名，只用于日志。
        """
        semaphore = asyncio.Semaphore(self._max_concurrency)

        async def run_one(runtime: TenantRuntime) -> None:
            if self._runtimes.get(runtime.user_id) is not runtime:
                # 排队期间已被停掉或换成新的
                return
            await func(runtime)

        await asyncio.gather(
            *(
                run_tenant_job(
                    partial(run_one, runtime),
                    job_name=job_name,
                    user_id=runtime.user_id,
                    semaphore=semaphore,
                    timeout_seconds=self._job_timeout_seconds,
                )
                for runtime in list(self._runtimes.values())
            )
        )

    async def record_presence(self) -> int:
        """把已连上的运行时对应槽位的「QQ 最近在线时间」更新为当前时间，返回个数。

        Raises:
            DAOError: 写库失败。
        """
        slot_ids = [runtime.slot_id for runtime in self._runtimes.values() if runtime.is_connected]
        if not slot_ids:
            return 0
        async with self._session_factory() as session:
            await qq_slot_dao.touch_online(session, slot_ids, now_millis())
            await session.commit()
        return len(slot_ids)

    async def send_private_message(self, user_id: int, qq_user_id: int, text: str) -> None:
        """经某个用户的 QQ 发一条私聊消息。

        Raises:
            NoRuntimeError: 该用户没有运行中的槽位。
            OneBotError / OneBotConnectionError / TimeoutError: 发送失败。
        """
        await self.require(user_id).sync.send_private_message(qq_user_id, text)

    async def aclose(self) -> None:
        """同时停掉全部运行时，之后不再启动新的；要在网关池与数据库引擎关闭之前调用，可重复调用。"""
        self._is_closed = True
        await asyncio.gather(*(self.stop(user_id) for user_id in list(self._locks)))

    async def _stop_locked(self, user_id: int) -> None:
        """停掉并移除运行时；调用方已持有该用户的锁。

        收尾出错只记日志：监听任务此时已经结束，不应妨碍随后的重建、回收或其他用户的停止。
        """
        runtime = self._runtimes.pop(user_id, None)
        if runtime is None:
            return
        try:
            await runtime.stop()
        except Exception:
            logger.exception("tenant runtime cleanup failed, user_id=%d, slot_id=%d", user_id, runtime.slot_id)
            return
        logger.info("tenant runtime stopped, user_id=%d, slot_id=%d", user_id, runtime.slot_id)
