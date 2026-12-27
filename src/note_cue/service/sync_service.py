"""连上 OneBot 后的同步：登录信息、群列表、历史消息补漏、群公告轮询。只调用读取类动作。"""

import asyncio
import logging
from typing import Any

from note_cue.clock import now_millis
from note_cue.consts.message_consts import SegmentType
from note_cue.consts.onebot_consts import (
    HISTORY_BACKFILL_MAX_MESSAGES,
    HISTORY_BACKFILL_MAX_PAGES,
    HISTORY_BACKFILL_MAX_SPAN_MILLIS,
    HISTORY_FETCH_COUNT,
    ActionName,
)
from note_cue.consts.time_consts import MILLIS_PER_SECOND
from note_cue.dao.errors import DAOError
from note_cue.manager.onebot_client import OneBotClient, OneBotConnectionError, OneBotError
from note_cue.service.announcement_duty import IsSlotOnline
from note_cue.service.errors import ServiceError
from note_cue.service.ingest_service import IngestService, int_or_none
from note_cue.service.sanitizer import mask_id

logger = logging.getLogger(__name__)

HISTORY_MESSAGES_KEY = "messages"
NO_CURSOR_SEQ = 0
FORWARD_MESSAGES_KEYS = ("messages", "message")


class DuplicateQqError(ServiceError):
    """登录的 QQ 已在同一账号的另一个槽位登录：这个槽位不采集，由用户退出其中一个。"""

    def __init__(self, ordinal: int) -> None:
        super().__init__(f"this qq is already online in another slot, ordinal={ordinal}")
        self.ordinal = ordinal


class SyncService:
    """OneBot 同步服务。"""

    def __init__(self, ingest: IngestService) -> None:
        """
        Args:
            ingest: 消息接入服务。
        """
        self._ingest = ingest
        self._client: OneBotClient | None = None
        self._latest_client: OneBotClient | None = None
        """最近一次连上的客户端，不论初始化是否完成；定时刷新时靠它重新确认登录账号。"""
        self._connect_lock = asyncio.Lock()
        """连上后的初始化与定时刷新群列表排队执行。"""
        self.is_slot_online: IsSlotOnline | None = None
        """判断槽位是否在线，由 ``TenantRegistry`` 在启动时填入；为 None 时不分工，公告全部由自己轮询。"""
        self._poll_lock = asyncio.Lock()
        """连上后的首次公告轮询与定时轮询可能撞在一起，排队执行，不并发。"""
        self._joined_group_ids: frozenset[int] = frozenset()
        """当前账号所在的群；库里可能留着已退出的群，对它们调用读取动作只会报「不是群成员」。"""
        self.duplicate_ordinal: int | None = None
        """最近一次连上时，发现登录的 QQ 已在用户的另一个位置登录：那个位置；没有重复为 None。"""

    @property
    def is_connected(self) -> bool:
        """当前是否已连上 OneBot 并完成登录信息获取。"""
        return self._client is not None and self._client.is_connected

    async def on_connected(self, client: OneBotClient) -> None:
        """每次（重新）连上后调用：获取登录账号、同步群列表、处理暂缓的事件、补漏历史消息与公告。

        失败时由 OneBot 客户端退避重试整个流程；各步骤都可重入（已落库的消息跳过）。

        Raises:
            OneBotError / OneBotConnectionError / TimeoutError: 获取登录信息或群列表失败。
            ValueError: 登录信息里没有合法的账号，或群列表不是列表。
            DuplicateQqError: 登录的 QQ 已在用户的另一个槽位登录；重试时会重新判断。
        """
        # 重连后先当作不在线：上次连接留下的登录状态不算数，QQ 可能已经掉线
        self._client = None
        self._latest_client = client
        self._ingest.begin_catch_up()
        async with self._connect_lock:
            await self._initialize(client)
        await self.poll_announcements()

    async def _initialize(self, client: OneBotClient) -> None:
        """确认登录账号、同步群列表、补漏历史消息。调用方须持有 ``_connect_lock``。"""
        self._client = None
        self._ingest.begin_catch_up()
        self_id = await self._bind_current_account(client)
        group_count = await self._refresh_groups(client)
        self._client = client
        self._ingest.forward_resolver = self._fetch_forward
        self._ingest.self_id = self_id
        logger.info("onebot ready, account=%s, groups=%d", mask_id(self_id), group_count)
        deferred = await self._ingest.flush_deferred()
        if deferred:
            logger.info("deferred events stored, new_messages=%d", deferred)
        backfilled = 0
        unfilled: list[int] = []
        for group_id in await self._active_group_ids():
            inserted = await self._backfill_group_safely(client, group_id)
            if inserted is None:
                unfilled.append(group_id)
            else:
                backfilled += inserted
        self._ingest.finish_catch_up(unfilled)
        logger.info("history backfill done, new_messages=%d, unfilled_groups=%d", backfilled, len(unfilled))

    async def _bind_current_account(self, client: OneBotClient) -> int:
        """取当前登录的 QQ 号，把槽位绑到它的档案。

        Raises:
            DuplicateQqError: 这个号已在用户的另一个槽位登录。
        """
        self_id = _parse_self_id(await client.call(ActionName.GET_LOGIN_INFO))
        self.duplicate_ordinal = await self._ingest.bind_account(self_id)
        if self.duplicate_ordinal is not None:
            self._client = None
            logger.warning("qq already online in another slot, ordinal=%d, not ingesting", self.duplicate_ordinal)
            raise DuplicateQqError(self.duplicate_ordinal)
        return self_id

    async def refresh_groups(self) -> int:
        """重新拉一遍群列表，更新群名与「这个 QQ 在哪些群里」；长期不断线时由定时任务调用。未连接时跳过。

        同时重新确认登录账号：没断线就换了号，或上次初始化没成功时，在这里重新走一遍连上后的流程。

        Returns:
            群的数量；未连接时为 0。

        Raises:
            OneBotError / OneBotConnectionError / TimeoutError: 获取群列表失败。
            ValueError: 群列表不是列表。
            DAOError: 写库失败。
            DuplicateQqError: 登录的 QQ 已在用户的另一个槽位登录。
        """
        client = self._latest_client
        if client is None or not client.is_connected:
            return 0
        async with self._connect_lock:
            previous_id = self._ingest.self_id
            if self._client is not None and await self._bind_current_account(client) == previous_id:
                return await self._refresh_groups(client)
            await self._initialize(client)
            return len(self._joined_group_ids)

    async def _refresh_groups(self, client: OneBotClient) -> int:
        groups = await client.call(ActionName.GET_GROUP_LIST)
        if not isinstance(groups, list):
            raise ValueError("get_group_list returned a non-list result")
        group_entries = [group for group in groups if isinstance(group, dict)]
        await self._ingest.sync_groups(group_entries)
        joined = frozenset(
            int(group["group_id"]) for group in group_entries if str(group.get("group_id", "")).isdigit()
        )
        await self._ingest.replace_joined_groups(joined)
        self._joined_group_ids = joined
        return len(group_entries)

    async def poll_announcements(self) -> int:
        """轮询活跃群的公告（OneBot 11 没有新公告事件）。未连接时跳过；已有一次在跑时排在它后面。

        同一账号的几个 QQ 同群时，只由在线的、编号最小的那个轮询。

        Returns:
            新落库的公告条数。
        """
        async with self._poll_lock:
            return await self._poll_announcements()

    async def _poll_announcements(self) -> int:
        client = self._client
        if client is None or not client.is_connected:
            return 0
        inserted = 0
        group_ids = await self._active_group_ids()
        if self.is_slot_online is not None:
            group_ids = await self._ingest.list_announcement_groups(group_ids, self.is_slot_online)
        for group_id in group_ids:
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
        # 发消息段数组而不是字符串：字符串会按 CQ 码解析，模型输出里的 [CQ:image,file=...] 会被执行
        message = [{"type": SegmentType.TEXT.value, "data": {"text": text}}]
        await client.call(ActionName.SEND_PRIVATE_MSG, {"user_id": user_id, "message": message})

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

    async def _backfill_group_safely(self, client: OneBotClient, group_id: int) -> int | None:
        """单个群补漏写库失败只记录，不影响后面的群和公告轮询；没补成时返回 None。"""
        try:
            return await self._backfill_group(client, group_id)
        except DAOError as e:
            logger.warning("history backfill failed, group=%s: %s", mask_id(group_id), e)
            return None

    async def _backfill_group(self, client: OneBotClient, group_id: int) -> int | None:
        """补漏：先取最近一页；有同步游标时按 message_seq 往回翻页，直到接上游标或达到上限。

        各实现的分页行为未实测，所以写得保守：某页没有更早的消息（含与上一页相同、实现不认分页参数）就停，
        翻页次数、条数、时间跨度都有上限；第一页与原来一样，不会比以前拉得更少。
        没有游标（第一次同步）时只取一页，不把很久以前的历史整个拉进来。
        有游标却中途取不到历史时，已取到的照常落库，但不推进游标，下次连上再补。

        Returns:
            新落库条数；缺口没补上、需要保留游标时为 None。
        """
        last_seq = await self._ingest.get_last_message_seq(group_id)
        collected: dict[str, dict[str, Any]] = {}
        anchor_seq: int | None = None
        is_connected = last_seq == NO_CURSOR_SEQ
        is_interrupted = False
        oldest_allowed = now_millis() - HISTORY_BACKFILL_MAX_SPAN_MILLIS
        for _ in range(HISTORY_BACKFILL_MAX_PAGES):
            page = await self._fetch_history_page(client, group_id, anchor_seq)
            if not page:
                is_interrupted = page is None and not is_connected
                break
            for message in page:
                collected.setdefault(str(message.get("message_id")), message)
            seqs = [seq for seq in (int_or_none(message.get("message_seq")) for message in page) if seq is not None]
            if is_connected or not seqs:
                break
            page_oldest = min(seqs)
            if page_oldest <= last_seq:
                is_connected = True
                break
            made_progress = anchor_seq is None or page_oldest < anchor_seq
            sent_times = [int_or_none(message.get("time")) or 0 for message in page]
            is_too_old = min(sent_times) * MILLIS_PER_SECOND < oldest_allowed
            if not made_progress or is_too_old or len(collected) >= HISTORY_BACKFILL_MAX_MESSAGES:
                break
            anchor_seq = page_oldest
        if not is_connected:
            logger.warning(
                "history gap: backfill stopped before reaching the sync cursor, group=%s, fetched=%d",
                mask_id(group_id),
                len(collected),
            )
        ordered = sorted(collected.values(), key=_seq_sort_key)
        inserted = await self._ingest.ingest_history(group_id, ordered, is_gap_open=is_interrupted) if ordered else 0
        return None if is_interrupted else inserted

    async def _fetch_history_page(
        self, client: OneBotClient, group_id: int, anchor_seq: int | None
    ) -> list[dict[str, Any]] | None:
        """取一页历史消息；``anchor_seq`` 为 None 时取最近一页。失败或结构不对时返回 None。"""
        params: dict[str, Any] = {"group_id": group_id, "count": HISTORY_FETCH_COUNT}
        if anchor_seq is not None:
            params["message_seq"] = anchor_seq
        data = await self._safe_call(client, ActionName.GET_GROUP_MSG_HISTORY, params)
        messages = data.get(HISTORY_MESSAGES_KEY) if isinstance(data, dict) else None
        if not isinstance(messages, list):
            return None
        return [message for message in messages if isinstance(message, dict)]

    async def _safe_call(self, client: OneBotClient, action: ActionName, params: dict[str, Any]) -> Any:
        """单个群的读取失败只记录警告，不影响其他群。"""
        try:
            return await client.call(action, params)
        except (OneBotError, TimeoutError) as e:
            logger.warning("onebot action failed, action=%s, group=%s: %s", action, mask_id(params["group_id"]), e)
            return None


def _seq_sort_key(message: dict[str, Any]) -> tuple[bool, int]:
    """按 message_seq 升序落库（跟进 / 前情识别依赖先后），没有序号的排在最后。"""
    seq = int_or_none(message.get("message_seq"))
    return seq is None, seq or 0


def _parse_self_id(login_info: Any) -> int:
    """从 ``get_login_info`` 结果取登录账号。

    Raises:
        ValueError: 结果不是对象，或 user_id 不是正整数（QQ 还没登录完成时可能出现）。
    """
    user_id = int_or_none(login_info.get("user_id")) if isinstance(login_info, dict) else None
    if user_id is None or user_id <= 0:
        raise ValueError("get_login_info returned no valid user_id")
    return user_id
