"""消息接入：把 OneBot 群消息、历史消息、群公告解析、预筛后落库，并维护群列表与同步进度。

按槽位构造：一个 ``IngestService`` 只为一个用户的一个 QQ 落库，所有读写都带该用户的 ``user_id``，
来源与同步进度记在这个 QQ 的档案上。
"""

import asyncio
import html
import logging
from collections import deque
from collections.abc import Awaitable, Callable, Collection, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.clock import now_millis
from note_cue.consts.group_consts import DEFAULT_GROUP_TIER, GroupTier
from note_cue.consts.message_consts import (
    ADMIN_ROLES,
    ANNOUNCEMENT_MESSAGE_ID_PREFIX,
    GROUP_MESSAGE_TYPE,
    MAX_LEAD_IN_MESSAGES,
    PENDING_RESULTS,
    PrefilterResult,
    SegmentType,
)
from note_cue.consts.onebot_consts import PostType
from note_cue.consts.time_consts import MILLIS_PER_SECOND
from note_cue.dao import group_dao, raw_message_dao, user_qq_dao
from note_cue.dao.database import SessionFactory
from note_cue.dao.errors import DAOError
from note_cue.model.orm import NAME_LENGTH, GroupInfo, RawMessage
from note_cue.model.schemas import ParsedMessage
from note_cue.service.announcement_duty import IsSlotOnline, assigned_groups
from note_cue.service.correction_service import find_correction_target
from note_cue.service.ingest_locks import IngestLocks
from note_cue.service.message_parser import forward_ids, parse_segments, render_forward, segment_list
from note_cue.service.prefilter_service import prefilter
from note_cue.service.profile_service import ProfileService
from note_cue.service.quota_service import apply_group_limit, is_past_retention, load_retention_cutoff
from note_cue.service.sanitizer import clean_display_name, mask_id
from note_cue.service.user_qq_service import bind_on_login

logger = logging.getLogger(__name__)

ForwardResolver = Callable[[str], Awaitable[Any]]
"""按合并转发 id 取回其中的消息列表；取不到时返回 None。"""

DROPPED_RESULTS = frozenset({PrefilterResult.DROPPED_TIER, PrefilterResult.DROPPED_NOISE})
UNKNOWN_SENDER_ID = 0

INGEST_RETRY_QUEUE_SIZE = 200
"""实时消息落库失败（如数据库被锁）后等待重试的上限；满了丢最旧的并计数告警。"""
INGEST_RETRY_DELAY_SECONDS = 5.0
INGEST_RETRY_MAX_ATTEMPTS = 5
DEFERRED_EVENT_QUEUE_SIZE = 1000
"""登录账号未知（连上后的初始化未完成）时暂缓的事件上限；满了丢最旧的，靠之后的补漏取回。"""
QUEUE_DROP_LOG_INTERVAL = 100
"""暂缓 / 重试队列满时每丢这么多条记一次告警（首条必记）。"""


class MalformedMessageError(ValueError):
    """消息字段类型不对（如 sender 不是对象），无法解析。"""


class TenantNotBoundError(RuntimeError):
    """接入服务没有绑定用户（测试里没有 owner 时构造的应用），不能落库。"""


@dataclass(frozen=True)
class _PreparedMessage:
    """校验过的消息字段；之后的落库步骤不会再因字段类型出错。"""

    group_id: int
    message_id: str
    message_seq: int | None
    sender_id: int
    sender_name: str
    sent_at: int
    segments: list[dict[str, Any]]
    is_sender_admin: bool
    forward_ids: tuple[str, ...]
    self_id: int | None
    """收到它的 QQ 号；重试时可能已经换了号，来源仍记到这个号名下。"""


def _is_same_message(stored: RawMessage, values: dict[str, Any]) -> bool:
    """``message_id`` 相同的两条是不是同一条消息。编号只有 32 位，同群成员可以构造出相同的。

    群内序号由 QQ 服务器分配，发送者改不了，两边都有时用它；缺失或为 0（LLBot 有时不给）时改比发送时间。
    """
    if stored.sender_id != values["sender_id"]:
        return False
    if stored.message_seq and values["message_seq"]:
        return stored.message_seq == values["message_seq"]
    return stored.sent_at == values["sent_at"]


@dataclass(frozen=True, slots=True)
class _StoreScope:
    """一个写事务里各条消息共用的上下文：同一个群，由同一个 QQ 收到。"""

    alert_keywords: Collection[str]
    user_qq_id: int
    """实际收到消息的 QQ。"""
    self_ids: frozenset[int]
    """该账号全部 QQ 号，判断「@我」用，包括当时离线的。"""
    member_ids: tuple[int, ...]
    """现在在群里的该账号的 QQ，包括掉线、暂停的；新消息的来源要算上它们。"""


@dataclass
class _RetryEntry:
    message: _PreparedMessage
    attempts: int = 0


def int_or_none(value: Any) -> int | None:
    """把 OneBot 返回的数字字段（可能是字符串）转成 int；转不了时为 None。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _event_self_id(event: dict[str, Any]) -> int | None:
    """OneBot 事件由哪个 QQ 收到；没带合法的 ``self_id`` 时为 None。"""
    return int_or_none(event.get("self_id"))


def _prepare_message(message: Any, self_id: int | None, default_group_id: int | None = None) -> _PreparedMessage | None:
    """校验并取出落库需要的字段。

    Args:
        message: OneBot 消息事件或历史消息。
        self_id: 收到它的 QQ 号。
        default_group_id: 消息里没有 ``group_id`` 时使用（历史消息）。

    Returns:
        校验后的字段；缺 ``group_id`` 或 ``message_id`` 时为 None。

    Raises:
        MalformedMessageError: 消息、发送者或消息段的结构不对。
    """
    if not isinstance(message, dict):
        raise MalformedMessageError("message is not an object")
    group_id = int_or_none(message.get("group_id", default_group_id))
    message_id = message.get("message_id")
    if group_id is None or message_id is None:
        return None
    sender = message.get("sender") or {}
    if not isinstance(sender, dict):
        raise MalformedMessageError("sender is not an object")
    segments = segment_list(message.get("message"))
    if any(segment.get("data") and not isinstance(segment.get("data"), dict) for segment in segments):
        raise MalformedMessageError("segment data is not an object")
    role = sender.get("role")
    return _PreparedMessage(
        group_id=group_id,
        message_id=str(message_id),
        message_seq=int_or_none(message.get("message_seq")),
        sender_id=int_or_none(message.get("user_id")) or int_or_none(sender.get("user_id")) or UNKNOWN_SENDER_ID,
        sender_name=clean_display_name(str(sender.get("card") or sender.get("nickname") or "")),
        sent_at=(int_or_none(message.get("time")) or 0) * MILLIS_PER_SECOND or now_millis(),
        segments=segments,
        is_sender_admin=isinstance(role, str) and role in ADMIN_ROLES,
        forward_ids=tuple(forward_ids(segments)),
        self_id=self_id,
    )


class IngestService:
    """一个用户的消息接入服务。``self_id`` 在连上 OneBot 后由 ``get_login_info`` 填入。

    ``user_id`` 为 None（没有 owner 的测试应用）时不接入：实时事件直接丢弃，其余写库方法抛 ``TenantNotBoundError``。
    ``self_id`` 未知时到达的实时事件先暂缓，``flush_deferred`` 时再处理；实时消息落库失败时进有上限的重试队列。
    """

    def __init__(
        self,
        session_factory: SessionFactory,
        user_id: int | None,
        profiles: ProfileService,
        follow_up_window_millis: int = 0,
        *,
        slot_id: int | None = None,
        locks: IngestLocks | None = None,
    ) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            user_id: 本服务落库的用户；None 表示没有绑定用户（不接入）。
            profiles: 画像服务（落库时现取该用户的直通关键词）。
            follow_up_window_millis: 跟进窗口，与聚合窗口一致；为 0 时不识别跟进消息。
            slot_id: 消息来自哪个槽位，登录时把 QQ 档案绑到它上面；None 表示不绑定（测试与工具）。
            locks: 落库用的锁，同一账号的几个 QQ 必须共用一份；None 表示只有这一个 QQ。
        """
        self._session_factory = session_factory
        self.user_id = user_id
        self._profiles = profiles
        self._follow_up_window_millis = follow_up_window_millis
        self._slot_id = slot_id
        self._locks = locks or IngestLocks()
        self.self_id: int | None = None
        self._account: tuple[int | None, int] | None = None
        """（QQ 号, 档案 id），避免每条消息都查一次档案；``self_id`` 变了就重新取。"""
        self.forward_resolver: ForwardResolver | None = None
        """连上 OneBot 后由同步服务填入；为 None 时合并转发只留占位符。"""
        self._deferred_self_id: int | None = None
        """没带 ``self_id`` 的暂缓事件当作由这个号收到（最近一次绑定的号）；登录的号变了就丢弃，不记到新号名下。"""
        self._is_catching_up = False
        """正在补漏：实时消息照常落库，但不推进同步游标，否则补漏会误以为没有缺口。"""
        self._unfilled_group_ids: frozenset[int] = frozenset()
        """这次连上后没补成的群：游标留在原处，下次连上再补。"""
        self._event_lock = asyncio.Lock()
        """实时事件、暂缓事件与重试按顺序处理，跟进 / 前情识别依赖先后。"""
        self._deferred: deque[dict[str, Any]] = deque()
        self._retry_queue: deque[_RetryEntry] = deque()
        self._retry_task: asyncio.Task[None] | None = None
        self.deferred_dropped = 0
        """暂缓队列满时丢弃的事件累计数。"""
        self.retry_dropped = 0
        """重试队列满或重试次数用尽时放弃的消息累计数。"""

    def _uid(self) -> int:
        """本服务的用户 id。

        Raises:
            TenantNotBoundError: 没有绑定用户。
        """
        if self.user_id is None:
            raise TenantNotBoundError("ingest service is not bound to a user")
        return self.user_id

    async def bind_account(self, self_id: int) -> int | None:
        """连上 OneBot、拿到登录账号后调用：取得（或新建）这个号码的档案，并把槽位指向它。

        ``self_id`` 由同步服务在群列表就绪之后填入；这里只在换了号或号码重复时把它清空，
        此后到达的事件先暂缓，不会记到原来那个号名下。

        Returns:
            这个号码已在用户的另一个槽位登录时，那个槽位的位置，此时没有绑定，调用方不得采集；正常为 None。

        Raises:
            TenantNotBoundError: 没有绑定用户。
            DAOError: 读写库失败。
        """
        user_id = self._uid()
        now = now_millis()
        async with self._session_factory() as session:
            if self._slot_id is None:
                user_qq_id = (await user_qq_dao.ensure_account(session, user_id, self_id, now)).id
                duplicate_ordinal = None
            else:
                binding = await bind_on_login(session, user_id, self._slot_id, self_id, now)
                user_qq_id, duplicate_ordinal = binding.user_qq_id, binding.duplicate_ordinal
            await session.commit()
        self._account = None if duplicate_ordinal is not None else (self_id, user_qq_id)
        if duplicate_ordinal is not None or self.self_id != self_id:
            self.self_id = None
        fallback_id = self_id if self._deferred_self_id is None else self._deferred_self_id
        self._deferred = deque(event for event in self._deferred if (_event_self_id(event) or fallback_id) == self_id)
        self._deferred_self_id = self_id
        return duplicate_ordinal

    async def replace_joined_groups(self, group_ids: Collection[int]) -> None:
        """按最新的群列表更新「这个 QQ 在哪些群里」；须在 ``bind_account`` 之后调用。

        Raises:
            DAOError: 读写库失败。
        """
        user_qq_id = await self._user_qq_id(self.self_id)
        async with self._session_factory() as session:
            await user_qq_dao.replace_joined_groups(session, user_qq_id, group_ids, now_millis())
            await session.commit()

    def begin_catch_up(self) -> None:
        """每次连上后、补漏之前调用：到 ``finish_catch_up`` 为止，实时消息不推进同步游标。"""
        self._is_catching_up = True

    def finish_catch_up(self, unfilled_group_ids: Collection[int]) -> None:
        """补漏结束后调用。

        Args:
            unfilled_group_ids: 没补成的群；在下次补漏之前，实时消息仍不推进它们的游标。
        """
        self._is_catching_up = False
        self._unfilled_group_ids = frozenset(unfilled_group_ids)

    async def list_announcement_groups(self, group_ids: Sequence[int], is_slot_online: IsSlotOnline) -> list[int]:
        """``group_ids`` 里该由这个 QQ 轮询公告的群；没有绑定槽位时全部由它轮询。

        Raises:
            TenantNotBoundError: 没有绑定用户。
            DAOError: 读库失败。
        """
        if self._slot_id is None:
            return list(group_ids)
        async with self._session_factory() as session:
            members = await user_qq_dao.map_group_members(session, self._uid())
        return assigned_groups(group_ids, members, self._slot_id, is_slot_online)

    async def _user_qq_id(self, self_id: int | None) -> int:
        """某个 QQ 号的档案 id。没有经过 ``bind_account`` 时在独立的短事务里取得，不得在写事务中调用。

        Args:
            self_id: QQ 号；None 表示还不知道号码，用最近绑定的那个。
        """
        account = self._account
        if account is not None and self_id in (account[0], None):
            return account[1]
        async with self._session_factory() as session:
            user_qq_id = (await user_qq_dao.ensure_account(session, self._uid(), self_id, now_millis())).id
            await session.commit()
        if self_id == self.self_id:
            self._account = (self_id, user_qq_id)
        return user_qq_id

    async def _load_scope(
        self, session: AsyncSession, group_id: int, user_qq_id: int, alert_keywords: Collection[str]
    ) -> _StoreScope:
        """取一个写事务的上下文；须在持有该群的锁之后调用，读到的才是最新的。"""
        return _StoreScope(
            alert_keywords=alert_keywords,
            user_qq_id=user_qq_id,
            self_ids=await user_qq_dao.list_self_ids(session, self._uid()),
            member_ids=tuple(await user_qq_dao.list_group_member_ids(session, self._uid(), group_id)),
        )

    async def _alert_keywords(self) -> list[str]:
        """该用户画像里的直通关键词（每次现取，画像保存后立即生效）。"""
        return (await self._profiles.get_profile(self._uid())).alert_keywords

    async def _retention_cutoff(self) -> int:
        """该用户原始消息保留期的起点；补漏与公告轮询不再存回比它更早的消息。"""
        async with self._session_factory() as session:
            return await load_retention_cutoff(session, self._uid())

    @property
    def retry_backlog(self) -> int:
        """等待重试落库的实时消息条数。"""
        return len(self._retry_queue)

    async def sync_groups(self, groups: list[dict[str, Any]]) -> int:
        """同步 ``get_group_list`` 结果：更新群名；新群按默认分级建档，已有的群保留分级与备注。

        新群让关注的群数超过上限时，超出的设为「忽略」。

        Returns:
            同步的群数量（不是对象或没有合法群号的条目跳过）。

        Raises:
            TenantNotBoundError: 没有绑定用户。
        """
        now = now_millis()
        synced = 0
        new_group_ids: list[int] = []
        async with self._locks.for_account(self._uid()), self._session_factory() as session:
            for entry in groups:
                group_id = int_or_none(entry.get("group_id")) if isinstance(entry, dict) else None
                if group_id is None:
                    continue
                group, is_new = await self._ensure_group(session, group_id, now)
                if is_new:
                    new_group_ids.append(group_id)
                group.name = str(entry.get("group_name", ""))[:NAME_LENGTH]
                group.gmt_modified = now
                synced += 1
            await apply_group_limit(session, self._uid(), new_group_ids, now)
            await session.commit()
        return synced

    async def ingest_event(self, event: dict[str, Any]) -> int | None:
        """处理一个 OneBot 事件；只接收群消息事件。

        登录账号未知（连上后的初始化还没完成）时先暂缓：此时来源不明、合并转发也展开不了。
        事件自带的 ``self_id`` 与登录账号不同，说明已经换了号，也先暂缓，等重新确认登录账号，不记到旧号名下。
        落库失败（如数据库被锁）的消息进有上限的重试队列，稍后自动重试，不直接丢弃。

        Returns:
            新落库消息的 id；非群消息、重复、暂缓、畸形或落库失败的消息返回 None。
        """
        is_group_message = event.get("post_type") == PostType.MESSAGE and (
            event.get("message_type") == GROUP_MESSAGE_TYPE
        )
        if not is_group_message:
            return None
        if self.user_id is None:
            logger.warning("ingest service is not bound to a user, event dropped")
            return None
        async with self._event_lock:
            if self.self_id is None or self._is_from_other_account(event):
                self._defer(event)
                return None
            await self._drain_deferred()
            return await self._ingest_live(event)

    async def flush_deferred(self) -> int:
        """处理登录账号就绪前暂缓的事件；同步服务在填入 ``self_id`` 后调用。

        Returns:
            其中新落库的条数。
        """
        async with self._event_lock:
            return await self._drain_deferred()

    async def retry_failed(self) -> int:
        """把重试队列里的消息重新落库一轮；仍失败的放回队列，次数用尽的放弃并告警。

        Returns:
            本轮落库成功（含已存在而跳过）的条数。
        """
        async with self._event_lock:
            entries = list(self._retry_queue)
            self._retry_queue.clear()
            succeeded = 0
            for entry in entries:
                try:
                    await self._store_live(entry.message)
                except DAOError as e:
                    entry.attempts += 1
                    if entry.attempts < INGEST_RETRY_MAX_ATTEMPTS:
                        self._retry_queue.append(entry)
                        continue
                    self.retry_dropped += 1
                    logger.error(
                        "store message gave up after retries, group=%s, attempts=%d: %s",
                        mask_id(entry.message.group_id),
                        entry.attempts,
                        e,
                    )
                    continue
                succeeded += 1
            return succeeded

    async def close(self) -> None:
        """关闭应用时调用，须在数据库引擎释放之前：停止后台重试任务，再把重试队列里剩下的消息做最后一次落库。

        仍写不进去的只记一条带条数的告警（不带内容），由下次启动后的补漏取回。
        """
        task = self._retry_task
        self._retry_task = None
        if task is not None and not task.done():
            task.cancel()
            # 只等后台任务结束、不取它的结果：它被取消是预期的；若是调用方自己被取消，wait 会照常抛出
            await asyncio.wait([task])
        if not self._retry_queue:
            return
        pending = len(self._retry_queue)
        unsaved = pending - await self.retry_failed()
        self._retry_queue.clear()
        if unsaved:
            logger.warning("store message failed at shutdown, unsaved=%d, next backfill will recover them", unsaved)

    async def get_last_message_seq(self, group_id: int) -> int:
        """这个 QQ 在某个群已同步到的最大消息序号（同步游标）；没有记录时为 0。"""
        user_qq_id = await self._user_qq_id(self.self_id)
        async with self._session_factory() as session:
            return await user_qq_dao.get_last_message_seq(session, user_qq_id, group_id)

    async def ingest_history(self, group_id: int, messages: list[dict[str, Any]], *, is_gap_open: bool = False) -> int:
        """补漏：落库 ``get_group_msg_history`` 返回的消息，已存在的自动跳过。

        先在事务外把需要展开的合并转发取回来，再开一个短事务写库：取转发要等网络，
        不能在持有 SQLite 写锁时等。结构不对的消息跳过并计数，不让整批回滚。
        超过保留天数的消息不落库，但照常推进同步游标。

        Args:
            group_id: 群号。
            messages: 历史消息，按先后排列。
            is_gap_open: 往回翻页中途失败，更早的还没取到；为真时不推进同步游标，下次连上再补。

        Returns:
            新落库条数。

        Raises:
            DAOError: 写库失败（整批回滚，可在下次补漏时重来）。
        """
        self_id = self.self_id
        prepared_messages: list[_PreparedMessage] = []
        skipped = 0
        for message in messages:
            try:
                prepared = _prepare_message(message, self_id, group_id)
            except MalformedMessageError:
                prepared = None
            if prepared is None:
                skipped += 1
                continue
            prepared_messages.append(prepared)
        if skipped:
            logger.warning("skipped malformed history messages, group=%s, skipped=%d", mask_id(group_id), skipped)
        max_seq = max((prepared.message_seq or 0 for prepared in prepared_messages), default=0)
        cutoff = await self._retention_cutoff()
        prepared_messages = [
            prepared for prepared in prepared_messages if not is_past_retention(prepared.sent_at, cutoff)
        ]
        forward_texts = await self._resolve_forwards(prepared_messages)
        alert_keywords = await self._alert_keywords()
        user_qq_id = await self._user_qq_id(self_id)
        inserted = 0
        async with self._locks.for_group(self._uid(), group_id), self._session_factory() as session:
            scope = await self._load_scope(session, group_id, user_qq_id, alert_keywords)
            for prepared in prepared_messages:
                texts = forward_texts.get((prepared.group_id, prepared.message_id), {})
                if await self._store_prepared(session, prepared, texts, scope) is not None:
                    inserted += 1
            if not is_gap_open:
                await self._advance_cursor(session, user_qq_id, group_id, message_seq=max_seq)
            await session.commit()
        return inserted

    async def ingest_announcements(self, group_id: int, notices: list[dict[str, Any]]) -> int:
        """落库群公告。公告字段按 NapCat / LLBot 的 ``_get_group_notice`` 返回值解析。

        TODO(xiaocLoveMoney, 2026-12-11): 接入层恢复后用真实返回值核对字段名。

        Returns:
            新落库条数。
        """
        alert_keywords = await self._alert_keywords()
        cutoff = await self._retention_cutoff()
        user_qq_id = await self._user_qq_id(self.self_id)
        inserted = 0
        latest = 0
        async with self._locks.for_group(self._uid(), group_id), self._session_factory() as session:
            scope = await self._load_scope(session, group_id, user_qq_id, alert_keywords)
            tier = await self._tier_of(session, group_id)
            if tier == GroupTier.IGNORE:
                # 忽略的群（含超过群数上限的新群）不落库；提交是为了留下刚建的群档案
                await session.commit()
                return 0
            for notice in notices:
                notice_id = notice.get("notice_id") or notice.get("fid")
                body = notice.get("message") or notice.get("msg") or {}
                text = html.unescape(str(body.get("text", "") if isinstance(body, dict) else body)).strip()
                published = int_or_none(notice.get("publish_time")) or 0
                if not notice_id or not text or is_past_retention(published * MILLIS_PER_SECOND, cutoff):
                    continue
                segments = [{"type": SegmentType.TEXT, "data": {"text": text}}]
                parsed = parse_segments(segments, scope.self_ids)
                values = self._row_values(
                    group_id=group_id,
                    message_id=f"{ANNOUNCEMENT_MESSAGE_ID_PREFIX}{notice_id}",
                    message_seq=None,
                    sender_id=int_or_none(notice.get("sender_id")) or UNKNOWN_SENDER_ID,
                    sender_name="",
                    sent_at=published * MILLIS_PER_SECOND,
                    segments=segments,
                    parsed=parsed,
                    is_announcement=True,
                    tier=tier,
                    alert_keywords=scope.alert_keywords,
                )
                if await self._insert_with_source(session, values, scope) is not None:
                    inserted += 1
                latest = max(latest, published * MILLIS_PER_SECOND)
            await self._advance_cursor(session, user_qq_id, group_id, notice_at=latest)
            await session.commit()
        if inserted:
            logger.info("stored announcements, group=%s, count=%d", mask_id(group_id), inserted)
        return inserted

    async def list_active_group_ids(self) -> list[int]:
        """非 ignore 分级的群号，用于补漏与公告轮询。"""
        async with self._session_factory() as session:
            groups = await group_dao.list_groups(session, self._uid())
        return [group.group_id for group in groups if group.tier != GroupTier.IGNORE]

    def _defer(self, event: dict[str, Any]) -> None:
        if len(self._deferred) >= DEFERRED_EVENT_QUEUE_SIZE:
            self._deferred.popleft()
            self.deferred_dropped += 1
            if self.deferred_dropped % QUEUE_DROP_LOG_INTERVAL == 1:
                logger.warning("deferred event queue full, dropped oldest, total_dropped=%d", self.deferred_dropped)
        self._deferred.append(event)

    async def _drain_deferred(self) -> int:
        """处理暂缓的事件；不是当前登录的号收到的留在队列里，等换号确认。调用方须持有 ``_event_lock``。"""
        stored = 0
        for _ in range(len(self._deferred)):
            event = self._deferred.popleft()
            if self._is_from_other_account(event):
                self._deferred.append(event)
            elif await self._ingest_live(event) is not None:
                stored += 1
        return stored

    def _is_from_other_account(self, event: dict[str, Any]) -> bool:
        event_self_id = _event_self_id(event)
        return event_self_id is not None and event_self_id != self.self_id

    async def _ingest_live(self, event: dict[str, Any]) -> int | None:
        """落库一条实时消息；畸形的跳过，写库失败的进重试队列。调用方须持有 ``_event_lock``。"""
        try:
            prepared = _prepare_message(event, self.self_id)
        except MalformedMessageError as e:
            logger.warning("skip malformed message: %s", e)
            return None
        if prepared is None:
            logger.warning("skip message without group_id or message_id")
            return None
        try:
            return await self._store_live(prepared)
        except DAOError as e:
            self._enqueue_retry(_RetryEntry(prepared))
            logger.warning(
                "store message failed, queued for retry, group=%s, backlog=%d: %s",
                mask_id(prepared.group_id),
                len(self._retry_queue),
                e,
            )
            return None

    async def _store_live(self, prepared: _PreparedMessage) -> int | None:
        """先在事务外展开合并转发，再用短事务写入消息并推进同步游标（前面还有缺口没补上时不推进）。"""
        forward_texts = await self._resolve_forwards([prepared])
        alert_keywords = await self._alert_keywords()
        user_qq_id = await self._user_qq_id(prepared.self_id)
        async with self._locks.for_group(self._uid(), prepared.group_id), self._session_factory() as session:
            scope = await self._load_scope(session, prepared.group_id, user_qq_id, alert_keywords)
            texts = forward_texts.get((prepared.group_id, prepared.message_id), {})
            raw_id = await self._store_prepared(session, prepared, texts, scope)
            is_gap_open = self._is_catching_up or prepared.group_id in self._unfilled_group_ids
            if prepared.message_seq is not None and not is_gap_open:
                await self._advance_cursor(session, user_qq_id, prepared.group_id, message_seq=prepared.message_seq)
            await session.commit()
        return raw_id

    def _enqueue_retry(self, entry: _RetryEntry) -> None:
        if len(self._retry_queue) >= INGEST_RETRY_QUEUE_SIZE:
            dropped = self._retry_queue.popleft()
            self.retry_dropped += 1
            if self.retry_dropped % QUEUE_DROP_LOG_INTERVAL == 1:
                logger.warning(
                    "ingest retry queue full, dropped oldest, group=%s, total_dropped=%d",
                    mask_id(dropped.message.group_id),
                    self.retry_dropped,
                )
        self._retry_queue.append(entry)
        if self._retry_task is None or self._retry_task.done():
            self._retry_task = asyncio.create_task(self._retry_loop())

    async def _retry_loop(self) -> None:
        while self._retry_queue:
            await asyncio.sleep(INGEST_RETRY_DELAY_SECONDS)
            try:
                await self.retry_failed()
            except Exception:
                # 非数据库错误（如展开转发的回调出错）：记录后结束本轮，队列保留，下次失败入队时重新启动
                logger.exception("ingest retry loop failed, backlog=%d", len(self._retry_queue))
                return

    async def _resolve_forwards(
        self, prepared_messages: Sequence[_PreparedMessage]
    ) -> dict[tuple[int, str], dict[str, str]]:
        """展开消息里的合并转发：管理员把别的群的通知合并转发过来时，内容不在消息本身里。

        在任何写事务之外调用（取转发要等网络）。补漏时同一条消息会反复出现，已落库的不再取；忽略的群不取。

        Returns:
            (群号, 消息 id) → {转发 id: 展开文本}。
        """
        resolver = self.forward_resolver
        wanted = [prepared for prepared in prepared_messages if prepared.forward_ids]
        if resolver is None or not wanted:
            return {}
        to_fetch: list[_PreparedMessage] = []
        async with self._session_factory() as session:
            for group_id in {prepared.group_id for prepared in wanted}:
                if await self._peek_tier(session, group_id) == GroupTier.IGNORE:
                    continue
                in_group = [prepared for prepared in wanted if prepared.group_id == group_id]
                existing = await raw_message_dao.list_existing_message_ids(
                    session, self._uid(), group_id, [prepared.message_id for prepared in in_group]
                )
                to_fetch.extend(prepared for prepared in in_group if prepared.message_id not in existing)
        texts: dict[tuple[int, str], dict[str, str]] = {}
        for prepared in to_fetch:
            texts[(prepared.group_id, prepared.message_id)] = {
                forward_id: render_forward(await resolver(forward_id)) for forward_id in prepared.forward_ids
            }
        return texts

    async def _store_prepared(
        self,
        session: AsyncSession,
        prepared: _PreparedMessage,
        forward_texts: dict[str, str],
        scope: _StoreScope,
    ) -> int | None:
        tier = await self._tier_of(session, prepared.group_id)
        if tier == GroupTier.IGNORE:
            return None
        parsed = parse_segments(prepared.segments, scope.self_ids, forward_texts)
        values = self._row_values(
            group_id=prepared.group_id,
            message_id=prepared.message_id,
            message_seq=prepared.message_seq,
            sender_id=prepared.sender_id,
            sender_name=prepared.sender_name,
            sent_at=prepared.sent_at,
            segments=prepared.segments,
            parsed=parsed,
            is_announcement=False,
            tier=tier,
            alert_keywords=scope.alert_keywords,
            is_sender_admin=prepared.is_sender_admin,
        )
        if await self._is_follow_up(session, values):
            values["prefilter_result"] = PrefilterResult.FOLLOW_UP
        elif await self._is_correction(session, values):
            values["prefilter_result"] = PrefilterResult.CORRECTION
        raw_id = await self._insert_with_source(session, values, scope)
        if raw_id is not None:
            await self._promote_lead_in(session, values)
            logger.info(
                "stored message, group=%s, segments=%s, prefilter=%s",
                mask_id(prepared.group_id),
                list(parsed.segment_types),
                values["prefilter_result"],
            )
        return raw_id

    async def _insert_with_source(
        self, session: AsyncSession, values: dict[str, Any], scope: _StoreScope
    ) -> int | None:
        """落库一条消息并记下来源；已有的不新建，只补来源。

        新消息的来源是收到它的 QQ 加上现在在群里的其他 QQ：同群的 QQ 可能正好掉线，不应因此从它的视图里消失。
        重复到达时只补实际收到的那个，后来才进群的 QQ 不会被算进以前的消息。

        Returns:
            新落库消息的 id；重复时为 None。
        """
        user_id = self._uid()
        raw_id = await raw_message_dao.insert_ignore_duplicate(session, user_id, values)
        if raw_id is not None:
            await raw_message_dao.add_sources(session, user_id, raw_id, {scope.user_qq_id, *scope.member_ids})
            return raw_id
        stored = await raw_message_dao.get_by_message_id(session, user_id, values["group_id"], values["message_id"])
        if stored is None:
            return None
        await raw_message_dao.add_sources(session, user_id, stored.id, (scope.user_qq_id,))
        if not values["is_at_me"]:
            return None
        if not _is_same_message(stored, values):
            logger.warning("duplicate message id with different content, mention ignored, raw_id=%d", stored.id)
            return None
        # 被 @ 的 QQ 在消息落库之后才第一次登录：那时认不出是「@我」，这里补上
        if await raw_message_dao.mark_at_me(session, user_id, stored.id, values["prefilter_result"], now_millis()):
            await self._promote_lead_in(session, values)
        return None

    async def _is_follow_up(self, session: AsyncSession, values: dict[str, Any]) -> bool:
        """被丢弃的消息若紧跟同一发送者的上一条待处理消息（且尚未处理），视为补充说明。

        例：「@我 明天下午三点半开会」之后接着发「大概到五点半」「晚上一起吃饭」，后两条没有 @，
        在只看通知的群里本会被丢弃。
        """
        is_dropped = values["prefilter_result"] in DROPPED_RESULTS
        if self._follow_up_window_millis <= 0 or not is_dropped or not values["plain_text"].strip():
            return False
        previous = await raw_message_dao.get_latest_from_sender(
            session, self._uid(), values["group_id"], values["sender_id"], values["sent_at"]
        )
        if previous is None or previous.is_processed or previous.prefilter_result not in PENDING_RESULTS:
            return False
        return values["sent_at"] - previous.sent_at <= self._follow_up_window_millis

    async def _promote_lead_in(self, session: AsyncSession, values: dict[str, Any]) -> None:
        """@我 / @全体 之前，同一发送者刚发的、本会被丢弃的消息改为待处理，与这条 @ 并入同一候选。

        例：管理员先发「明天下午三点 A301 开会」，紧接着单独发一条「@全体成员」。
        在只看通知的群里，前一条没有 @ 会被丢弃，后一条又没有内容。
        往回逐条看：相邻两条间隔不超过聚合窗口才继续，与聚合时的合并条件一致。
        """
        is_mention = values["is_at_me"] or values["is_at_all"]
        if self._follow_up_window_millis <= 0 or not is_mention:
            return
        previous_messages = await raw_message_dao.list_recent_from_sender(
            session,
            self._uid(),
            values["group_id"],
            values["sender_id"],
            values["message_id"],
            values["sent_at"],
            MAX_LEAD_IN_MESSAGES,
        )
        next_sent_at = values["sent_at"]
        now = now_millis()
        for previous in previous_messages:
            if previous.is_processed or next_sent_at - previous.sent_at > self._follow_up_window_millis:
                break
            next_sent_at = previous.sent_at
            if previous.prefilter_result in DROPPED_RESULTS and previous.plain_text.strip():
                previous.prefilter_result = PrefilterResult.LEAD_IN
                previous.gmt_modified = now

    async def _is_correction(self, session: AsyncSession, values: dict[str, Any]) -> bool:
        """被丢弃的消息若像是在修改一个进行中的事务，留给模型判断，而不是直接丢掉。

        例：通知发出十分钟后，发通知的人又说一句「时间改到三点」，没有 @ 任何人。
        """
        if values["prefilter_result"] not in DROPPED_RESULTS or not values["plain_text"].strip():
            return False
        target = await find_correction_target(
            session,
            self._uid(),
            group_id=values["group_id"],
            sender_id=values["sender_id"],
            reply_to_message_id=values["reply_to_message_id"],
            text=values["plain_text"],
            is_wording_trusted=True,
            now=now_millis(),
        )
        return target is not None

    def _row_values(
        self,
        *,
        group_id: int,
        message_id: str,
        message_seq: int | None,
        sender_id: int,
        sender_name: str,
        sent_at: int,
        segments: list[dict[str, Any]],
        parsed: ParsedMessage,
        is_announcement: bool,
        tier: GroupTier,
        alert_keywords: Collection[str],
        is_sender_admin: bool = False,
    ) -> dict[str, Any]:
        now = now_millis()
        result = prefilter(parsed, tier, is_announcement, list(alert_keywords), is_sender_admin)
        return {
            "group_id": group_id,
            "message_id": message_id,
            "message_seq": message_seq,
            "sender_id": sender_id,
            "sender_name": sender_name,
            "sent_at": sent_at,
            "segments": segments,
            "plain_text": parsed.plain_text,
            "reply_to_message_id": parsed.reply_to_message_id,
            "is_at_me": parsed.is_at_me,
            "is_at_all": parsed.is_at_all,
            "is_announcement": is_announcement,
            "prefilter_result": result,
            "is_processed": False,
            "gmt_create": now,
            "gmt_modified": now,
        }

    async def _peek_tier(self, session: AsyncSession, group_id: int) -> GroupTier:
        """只读地取群分级：库里没有这个群时按默认分级推断，不插入。"""
        group = await group_dao.get_group(session, self._uid(), group_id)
        return GroupTier(group.tier) if group is not None else DEFAULT_GROUP_TIER

    async def _tier_of(self, session: AsyncSession, group_id: int) -> GroupTier:
        now = now_millis()
        group, is_new = await self._ensure_group(session, group_id, now)
        if is_new and group_id in await apply_group_limit(session, self._uid(), [group_id], now):
            return GroupTier.IGNORE
        return GroupTier(group.tier)

    async def _ensure_group(self, session: AsyncSession, group_id: int, now: int) -> tuple[GroupInfo, bool]:
        """取该用户的群，没有就按默认分级建档（并发插入由唯一键兜底）。

        Returns:
            （群, 是否刚建档）；刚建档的群由调用方在同一事务里执行群数上限。
        """
        user_id = self._uid()
        is_new = await group_dao.insert_if_absent(
            session, user_id, group_id, name="", note="", tier=DEFAULT_GROUP_TIER, now=now
        )
        group = await group_dao.get_group(session, user_id, group_id)
        if group is None:
            # 刚插入或已存在的行读不到，只可能是数据库出了问题
            raise DAOError(f"group row missing after insert, group={mask_id(group_id)}")
        return group, is_new

    async def _advance_cursor(
        self, session: AsyncSession, user_qq_id: int, group_id: int, *, message_seq: int = 0, notice_at: int = 0
    ) -> None:
        await user_qq_dao.advance_cursor(
            session, user_qq_id, group_id, message_seq=message_seq, notice_at=notice_at, now=now_millis()
        )
