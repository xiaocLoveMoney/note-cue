"""槽位网关池：每个槽位一个 ``LlbotGateway``，锁定状态与口令互不影响。"""

import asyncio
import logging
from dataclasses import dataclass
from pathlib import Path

import httpx

from note_cue.config import Settings
from note_cue.consts.llbot_consts import WEBUI_PASSWORD_FILE_NAME
from note_cue.consts.slot_consts import LEGACY_SLOT_ID, SLOT_INSTANCE_NAME, SLOT_STOP_TIMEOUT_SECONDS
from note_cue.dao import qq_slot_dao
from note_cue.dao.database import SessionFactory
from note_cue.manager.llbot_client import LlbotClient, LlbotGateway, WebuiPasswordFile
from note_cue.manager.secret_box import SecretBox
from note_cue.service.slot_password_store import SlotNotFoundError, SlotPasswordStore

logger = logging.getLogger(__name__)

RETIRED_GATEWAY_CLOSE_DELAY_SECONDS = SLOT_STOP_TIMEOUT_SECONDS + 20
"""换下来的网关过这么久才关闭，让进行中的请求（最长的是停止实例）先结束。"""


@dataclass(frozen=True, slots=True)
class _CachedGateway:
    location: tuple[str, Path]
    """建网关时用的 WebUI 地址与口令文件路径；变了就重建。"""
    gateway: LlbotGateway


class LlbotGatewayPool:
    """按槽位缓存网关。网关由本对象管理，调用方不要关闭取到的网关或客户端。"""

    def __init__(
        self,
        session_factory: SessionFactory,
        box: SecretBox,
        settings: Settings,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            box: 系统级 ``SecretBox``。
            settings: 0 号槽位的地址、实例名、口令文件，以及计算被拒指纹的会话密钥。
            client: 测试注入的 HTTP 客户端，全部槽位共用；为空时每个网关自建。
        """
        self._session_factory = session_factory
        self._box = box
        self._settings = settings
        self._client = client
        self._cached: dict[int, _CachedGateway] = {}
        self._lock = asyncio.Lock()
        self._slot_locks: dict[int, asyncio.Lock] = {}
        self._closing: set[asyncio.Task[None]] = set()

    def slot_lock(self, slot_id: int) -> asyncio.Lock:
        """串行化对同一个槽位操作的锁（硬约束 21）；同一个编号始终返回同一把，个数不超过槽位编号上限。

        ``asyncio.Lock`` 不可重入：``SlotService`` 在分配、暂停、恢复、回收全程持有它，并在持锁时调用
        ``SlotEgressService`` 的 ``write_for_slot``、``clear_for_slot``、``apply_builtin_proxy``（这三个不取锁）；
        ``on_proxy_changed`` 与 ``retry_pending`` 自己取锁，持锁时不得调用。
        """
        return self._slot_locks.setdefault(slot_id, asyncio.Lock())

    def password_store(self, slot_id: int) -> SlotPasswordStore:
        """某个槽位的管理口令仓库（「LLBot 管理口令」卡片用 0 号的）。"""
        return SlotPasswordStore(
            self._session_factory, self._box, slot_id, self._settings.session_secret.get_secret_value()
        )

    async def for_slot(self, slot_id: int) -> LlbotGateway:
        """取槽位的网关；地址或数据目录变了就换新的，旧的延迟关闭。

        Raises:
            SlotNotFoundError: 库里没有这个槽位。
            DAOError: 读库失败。
        """
        location = await self._location(slot_id)
        async with self._lock:
            cached = self._cached.get(slot_id)
            if cached is not None and cached.location == location:
                return cached.gateway
            if cached is not None:
                self._retire(cached.gateway)
            webui_url, password_file = location
            gateway = LlbotGateway(
                webui_url,
                self.password_store(slot_id),
                # 0 号的路径由部署者配置；其他槽位的数据目录由各自的 LLBot 写，不能跟随里面的符号链接
                WebuiPasswordFile(password_file, should_follow_symlinks=slot_id == LEGACY_SLOT_ID),
                self._client,
            )
            self._cached[slot_id] = _CachedGateway(location, gateway)
            return gateway

    async def client_for(self, slot_id: int) -> LlbotClient:
        """取槽位的实例级客户端：0 号用配置的实例名，其他槽位固定为 ``default``。

        Raises:
            SlotNotFoundError: 库里没有这个槽位。
            DAOError: 读库失败。
        """
        instance = self._settings.llbot_instance if slot_id == LEGACY_SLOT_ID else SLOT_INSTANCE_NAME
        return LlbotClient(await self.for_slot(slot_id), instance)

    async def invalidate(self, slot_id: int) -> None:
        """丢弃槽位的网关，下次取时重建；内存里的锁定倒计时随之丢失。"""
        async with self._lock:
            cached = self._cached.pop(slot_id, None)
            if cached is not None:
                self._retire(cached.gateway)

    async def aclose(self) -> None:
        """关闭全部网关（含等待延迟关闭的），应用退出时调用；可重复调用。"""
        async with self._lock:
            gateways = [cached.gateway for cached in self._cached.values()]
            self._cached.clear()
        closing = list(self._closing)
        for task in closing:
            task.cancel()
        await asyncio.gather(*closing, return_exceptions=True)
        if self._client is not None:
            await self._client.aclose()
            return
        for gateway in gateways:
            await gateway.close()

    async def _location(self, slot_id: int) -> tuple[str, Path]:
        """槽位的 WebUI 地址与口令文件；0 号直接取环境变量，不依赖库里刷新过没有。"""
        if slot_id == LEGACY_SLOT_ID:
            return self._settings.llbot_webui_url, self._settings.llbot_webui_password_file
        async with self._session_factory() as session:
            slot = await qq_slot_dao.get_slot(session, slot_id)
        if slot is None:
            raise SlotNotFoundError(slot_id)
        return slot.webui_url, Path(slot.data_dir) / WEBUI_PASSWORD_FILE_NAME

    def _retire(self, gateway: LlbotGateway) -> None:
        if self._client is not None:
            # 注入的客户端全部槽位共用，只在 aclose 里关
            return
        task = asyncio.create_task(self._close_later(gateway))
        self._closing.add(task)
        task.add_done_callback(self._closing.discard)

    @staticmethod
    async def _close_later(gateway: LlbotGateway) -> None:
        try:
            await asyncio.sleep(RETIRED_GATEWAY_CLOSE_DELAY_SECONDS)
        finally:
            await gateway.close()
