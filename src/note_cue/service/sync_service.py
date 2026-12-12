"""连上 OneBot 后的同步：登录信息、群列表、历史消息补漏、群公告轮询。只调用读取类动作。"""

import logging
from typing import Any

from note_cue.consts.onebot_consts import HISTORY_FETCH_COUNT, ActionName
from note_cue.manager.onebot_client import OneBotClient, OneBotConnectionError, OneBotError
from note_cue.service.ingest_service import IngestService
from note_cue.service.sanitizer import mask_id

logger = logging.getLogger(__name__)

HISTORY_MESSAGES_KEY = "messages"
FORWARD_MESSAGES_KEYS = ("messages", "message")


class SyncService:
    """OneBot 同步服务。"""

    def __init__(self, ingest: IngestService) -> None:
        """
        Args:
            ingest: 消息接入服务。
        """
        self._ingest = ingest
        self._client: OneBotClient | None = None
        self._joined_group_ids: frozenset[int] = frozenset()
        """当前账号所在的群；库里可能留着已退出的群，对它们调用读取动作只会报「不是群成员」。"""

    @property
    def is_connected(self) -> bool:
        """当前是否已连上 OneBot 并完成登录信息获取。"""
        return self._client is not None and self._client.is_connected

    async def on_connected(self, client: OneBotClient) -> None:
        """每次（重新）连上后调用：获取登录账号、同步群列表、补漏历史消息与公告。

        Raises:
            OneBotError / OneBotConnectionError / TimeoutError: 获取登录信息或群列表失败。
        """
        login_info = await client.call(ActionName.GET_LOGIN_INFO) or {}
        self._ingest.self_id = int(login_info.get("user_id", 0)) or None
        groups = await client.call(ActionName.GET_GROUP_LIST) or []
        await self._ingest.sync_groups(groups)
        self._joined_group_ids = frozenset(
            int(group["group_id"]) for group in groups if str(group.get("group_id", "")).isdigit()
        )
        self._client = client
        self._ingest.forward_resolver = self._fetch_forward
        logger.info("onebot ready, account=%s, groups=%d", mask_id(self._ingest.self_id or 0), len(groups))
        backfilled = 0
        for group_id in await self._active_group_ids():
            backfilled += await self._backfill_group(client, group_id)
        logger.info("history backfill done, new_messages=%d", backfilled)
        await self.poll_announcements()

    async def poll_announcements(self) -> int:
        """轮询所有活跃群的公告（OneBot 11 没有新公告事件）。未连接时跳过。

        Returns:
            新落库的公告条数。
        """
        client = self._client
        if client is None or not client.is_connected:
            return 0
        inserted = 0
        for group_id in await self._active_group_ids():
            notices = await self._safe_call(client, ActionName.GET_GROUP_NOTICE, {"group_id": group_id})
            if isinstance(notices, list):
                inserted += await self._ingest.ingest_announcements(group_id, notices)
        return inserted

    async def send_private_message(self, user_id: int, text: str) -> None:
        """QQ 私聊推送（默认关闭的可选渠道）。

        Raises:
            OneBotConnectionError: 当前未连接。
            OneBotError: 发送失败。
        """
        client = self._client
        if client is None or not client.is_connected:
            raise OneBotConnectionError("onebot not connected")
        await client.call(ActionName.SEND_PRIVATE_MSG, {"user_id": user_id, "message": text})

    async def _active_group_ids(self) -> list[int]:
        """需要补漏与轮询公告的群：分级不是 ignore，且账号当前还在群里。"""
        group_ids = await self._ingest.list_active_group_ids()
        return [group_id for group_id in group_ids if group_id in self._joined_group_ids]

    async def _fetch_forward(self, forward_id: str) -> Any:
        """取回合并转发里的消息列表；未连接或失败时返回 None，消息照常落库，只是没有展开内容。"""
        client = self._client
        if client is None or not client.is_connected:
            return None
        try:
            data = await client.call(ActionName.GET_FORWARD_MSG, {"message_id": forward_id, "id": forward_id})
        except (OneBotError, OneBotConnectionError, TimeoutError) as e:
            logger.warning("onebot action failed, action=%s: %s", ActionName.GET_FORWARD_MSG, e)
            return None
        if isinstance(data, list):
            return data
        if not isinstance(data, dict):
            return None
        nodes = next((data[key] for key in FORWARD_MESSAGES_KEYS if isinstance(data.get(key), list)), None)
        logger.info("forward fetched, keys=%s, nodes=%d", sorted(data), len(nodes or []))
        return nodes

    async def _backfill_group(self, client: OneBotClient, group_id: int) -> int:
        params = {"group_id": group_id, "count": HISTORY_FETCH_COUNT}
        data = await self._safe_call(client, ActionName.GET_GROUP_MSG_HISTORY, params)
        messages = data.get(HISTORY_MESSAGES_KEY) if isinstance(data, dict) else None
        if not isinstance(messages, list):
            return 0
        return await self._ingest.ingest_history(group_id, messages)

    async def _safe_call(self, client: OneBotClient, action: ActionName, params: dict[str, Any]) -> Any:
        """单个群的读取失败只记录警告，不影响其他群。"""
        try:
            return await client.call(action, params)
        except (OneBotError, TimeoutError) as e:
            logger.warning("onebot action failed, action=%s, group=%s: %s", action, mask_id(params["group_id"]), e)
            return None
