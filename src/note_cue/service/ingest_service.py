"""消息接入：把 OneBot 群消息、历史消息、群公告解析、预筛后落库，并维护群列表与同步进度。"""

import html
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.clock import now_millis
from note_cue.consts.group_consts import GroupTier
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
from note_cue.dao import group_dao, raw_message_dao, sync_cursor_dao
from note_cue.dao.database import SessionFactory
from note_cue.model.orm import NAME_LENGTH, GroupInfo, SyncCursor
from note_cue.model.schemas import GroupsConfig, ParsedMessage, ProfileConfig
from note_cue.service.correction_service import find_correction_target
from note_cue.service.message_parser import forward_ids, parse_segments, render_forward, segment_list
from note_cue.service.prefilter_service import prefilter
from note_cue.service.sanitizer import clean_display_name, mask_id

logger = logging.getLogger(__name__)

ForwardResolver = Callable[[str], Awaitable[Any]]
"""按合并转发 id 取回其中的消息列表；取不到时返回 None。"""

DROPPED_RESULTS = frozenset({PrefilterResult.DROPPED_TIER, PrefilterResult.DROPPED_NOISE})
UNKNOWN_SENDER_ID = 0


def _int_or_none(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


class IngestService:
    """消息接入服务。``self_id`` 在连上 OneBot 后由 ``get_login_info`` 填入。"""

    def __init__(
        self,
        session_factory: SessionFactory,
        profile: ProfileConfig,
        groups_config: GroupsConfig,
        follow_up_window_millis: int = 0,
    ) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            profile: 个人画像（使用其中的直通关键词）。
            groups_config: 群分级配置文件内容。
            follow_up_window_millis: 跟进窗口，与聚合窗口一致；为 0 时不识别跟进消息。
        """
        self._session_factory = session_factory
        self._profile = profile
        self._groups_config = groups_config
        self._follow_up_window_millis = follow_up_window_millis
        self.self_id: int | None = None
        self.forward_resolver: ForwardResolver | None = None
        """连上 OneBot 后由同步服务填入；为 None 时合并转发只留占位符。"""

    async def sync_groups(self, groups: list[dict[str, Any]]) -> int:
        """同步 ``get_group_list`` 结果：更新群名；配置文件中列出的群以配置为准，其余保留已有分级。

        Returns:
            同步的群数量。
        """
        now = now_millis()
        async with self._session_factory() as session:
            for entry in groups:
                group_id = _int_or_none(entry.get("group_id"))
                if group_id is None:
                    continue
                group = await self._ensure_group(session, group_id, now)
                group.name = str(entry.get("group_name", ""))[:NAME_LENGTH]
                group.gmt_modified = now
            await session.commit()
        return len(groups)

    async def ingest_event(self, event: dict[str, Any]) -> int | None:
        """处理一个 OneBot 事件；只接收群消息事件。

        Returns:
            新落库消息的 id；非群消息或重复消息返回 None。
        """
        is_group_message = event.get("post_type") == PostType.MESSAGE and (
            event.get("message_type") == GROUP_MESSAGE_TYPE
        )
        if not is_group_message:
            return None
        async with self._session_factory() as session:
            raw_id = await self._store_message(session, event)
            await session.commit()
        return raw_id

    async def ingest_history(self, group_id: int, messages: list[dict[str, Any]]) -> int:
        """补漏：落库 ``get_group_msg_history`` 返回的消息，已存在的自动跳过。

        Returns:
            新落库条数。
        """
        inserted = 0
        max_seq = 0
        async with self._session_factory() as session:
            for message in messages:
                message.setdefault("group_id", group_id)
                if await self._store_message(session, message) is not None:
                    inserted += 1
                max_seq = max(max_seq, _int_or_none(message.get("message_seq")) or 0)
            await self._advance_cursor(session, group_id, message_seq=max_seq)
            await session.commit()
        return inserted

    async def ingest_announcements(self, group_id: int, notices: list[dict[str, Any]]) -> int:
        """落库群公告。公告字段按 NapCat / LLBot 的 ``_get_group_notice`` 返回值解析。

        TODO(xiaocLoveMoney, 2026-12-11): 接入层恢复后用真实返回值核对字段名。

        Returns:
            新落库条数。
        """
        inserted = 0
        latest = 0
        async with self._session_factory() as session:
            tier = await self._tier_of(session, group_id)
            for notice in notices:
                notice_id = notice.get("notice_id") or notice.get("fid")
                body = notice.get("message") or notice.get("msg") or {}
                text = html.unescape(str(body.get("text", "") if isinstance(body, dict) else body)).strip()
                published = _int_or_none(notice.get("publish_time")) or 0
                if not notice_id or not text:
                    continue
                segments = [{"type": SegmentType.TEXT, "data": {"text": text}}]
                parsed = parse_segments(segments, self.self_id)
                values = self._row_values(
                    group_id=group_id,
                    message_id=f"{ANNOUNCEMENT_MESSAGE_ID_PREFIX}{notice_id}",
                    message_seq=None,
                    sender_id=_int_or_none(notice.get("sender_id")) or UNKNOWN_SENDER_ID,
                    sender_name="",
                    sent_at=published * MILLIS_PER_SECOND,
                    segments=segments,
                    parsed=parsed,
                    is_announcement=True,
                    tier=tier,
                )
                if await raw_message_dao.insert_ignore_duplicate(session, values) is not None:
                    inserted += 1
                latest = max(latest, published * MILLIS_PER_SECOND)
            await self._advance_cursor(session, group_id, notice_at=latest)
            await session.commit()
        if inserted:
            logger.info("stored announcements, group=%s, count=%d", mask_id(group_id), inserted)
        return inserted

    async def list_active_group_ids(self) -> list[int]:
        """非 ignore 分级的群号，用于补漏与公告轮询。"""
        async with self._session_factory() as session:
            groups = await group_dao.list_groups(session)
        return [group.group_id for group in groups if group.tier != GroupTier.IGNORE]

    async def _store_message(self, session: AsyncSession, message: dict[str, Any]) -> int | None:
        group_id = _int_or_none(message.get("group_id"))
        message_id = message.get("message_id")
        if group_id is None or message_id is None:
            logger.warning("skip message without group_id or message_id")
            return None
        tier = await self._tier_of(session, group_id)
        if tier == GroupTier.IGNORE:
            return None
        segments = segment_list(message.get("message"))
        forward_texts = await self._forward_texts(session, group_id, str(message_id), segments)
        parsed = parse_segments(segments, self.self_id, forward_texts)
        sender = message.get("sender") or {}
        sender_id = _int_or_none(message.get("user_id")) or _int_or_none(sender.get("user_id")) or UNKNOWN_SENDER_ID
        sent_at = (_int_or_none(message.get("time")) or 0) * MILLIS_PER_SECOND or now_millis()
        sender_name = clean_display_name(str(sender.get("card") or sender.get("nickname") or ""))
        values = self._row_values(
            group_id=group_id,
            message_id=str(message_id),
            message_seq=_int_or_none(message.get("message_seq")),
            sender_id=sender_id,
            sender_name=sender_name,
            sent_at=sent_at,
            segments=segments,
            parsed=parsed,
            is_announcement=False,
            tier=tier,
            is_sender_admin=sender.get("role") in ADMIN_ROLES,
        )
        if await self._is_follow_up(session, values):
            values["prefilter_result"] = PrefilterResult.FOLLOW_UP
        elif await self._is_correction(session, values):
            values["prefilter_result"] = PrefilterResult.CORRECTION
        raw_id = await raw_message_dao.insert_ignore_duplicate(session, values)
        if raw_id is not None:
            await self._promote_lead_in(session, values)
            logger.info(
                "stored message, group=%s, segments=%s, prefilter=%s",
                mask_id(group_id),
                list(parsed.segment_types),
                values["prefilter_result"],
            )
        return raw_id

    async def _forward_texts(
        self, session: AsyncSession, group_id: int, message_id: str, segments: list[dict[str, Any]]
    ) -> dict[str, str]:
        """展开消息里的合并转发：管理员把别的群的通知合并转发过来时，内容不在消息本身里。

        补漏时同一条消息会反复出现，已落库的不再取。
        """
        ids = forward_ids(segments)
        resolver = self.forward_resolver
        if not ids or resolver is None:
            return {}
        if await raw_message_dao.get_by_message_id(session, group_id, message_id) is not None:
            return {}
        texts: dict[str, str] = {}
        for forward_id in ids:
            texts[forward_id] = render_forward(await resolver(forward_id))
        return texts

    async def _is_follow_up(self, session: AsyncSession, values: dict[str, Any]) -> bool:
        """被丢弃的消息若紧跟同一发送者的上一条待处理消息（且尚未处理），视为补充说明。

        例：「@我 明天下午三点半开会」之后接着发「大概到五点半」「晚上一起吃饭」，后两条没有 @，
        在只看通知的群里本会被丢弃。
        """
        is_dropped = values["prefilter_result"] in DROPPED_RESULTS
        if self._follow_up_window_millis <= 0 or not is_dropped or not values["plain_text"].strip():
            return False
        previous = await raw_message_dao.get_latest_from_sender(
            session, values["group_id"], values["sender_id"], values["sent_at"]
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

    @staticmethod
    async def _is_correction(session: AsyncSession, values: dict[str, Any]) -> bool:
        """被丢弃的消息若像是在修改一个进行中的事务，留给模型判断，而不是直接丢掉。

        例：通知发出十分钟后，发通知的人又说一句「时间改到三点」，没有 @ 任何人。
        """
        if values["prefilter_result"] not in DROPPED_RESULTS or not values["plain_text"].strip():
            return False
        target = await find_correction_target(
            session,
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
        is_sender_admin: bool = False,
    ) -> dict[str, Any]:
        now = now_millis()
        result = prefilter(parsed, tier, is_announcement, self._profile.alert_keywords, is_sender_admin)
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

    async def _tier_of(self, session: AsyncSession, group_id: int) -> GroupTier:
        group = await self._ensure_group(session, group_id, now_millis())
        return GroupTier(group.tier)

    async def _ensure_group(self, session: AsyncSession, group_id: int, now: int) -> GroupInfo:
        group = await group_dao.get_group(session, group_id)
        rule = self._groups_config.rule_for(group_id)
        if group is None:
            group = GroupInfo(
                group_id=group_id,
                name="",
                note=rule.note if rule else "",
                tier=rule.tier if rule else self._groups_config.default_tier,
                gmt_create=now,
                gmt_modified=now,
            )
            session.add(group)
            await session.flush()
        return group

    async def apply_config_rules(self) -> None:
        """启动时把配置文件中的分级与备注写入数据库（配置文件优先于看板上的修改）。"""
        now = now_millis()
        async with self._session_factory() as session:
            for rule in self._groups_config.groups:
                group = await self._ensure_group(session, rule.group_id, now)
                group.tier = rule.tier
                group.note = rule.note
                group.gmt_modified = now
            await session.commit()

    async def _advance_cursor(
        self, session: AsyncSession, group_id: int, message_seq: int = 0, notice_at: int = 0
    ) -> None:
        cursor = await sync_cursor_dao.get_cursor(session, group_id)
        if cursor is None:
            cursor = SyncCursor(group_id=group_id, last_message_seq=0, last_notice_at=0, gmt_modified=now_millis())
        cursor.last_message_seq = max(cursor.last_message_seq, message_seq)
        cursor.last_notice_at = max(cursor.last_notice_at, notice_at)
        cursor.gmt_modified = now_millis()
        await sync_cursor_dao.save_cursor(session, cursor)
