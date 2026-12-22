"""LLBot Auth Token：按账号保存一份（加密），逐个下发到名下的槽位。

明文只在加解密与发给 LLBot 的那一次请求里出现：不回显、不进日志、不进异常信息。没有下发成功的槽位标
``is_token_sync_pending``，由 ``SlotService.reconcile`` 调用 ``retry_pending`` 重试。
"""

import asyncio
import logging
from collections.abc import Collection
from dataclasses import dataclass

from note_cue.clock import now_millis
from note_cue.consts.auth_consts import UserStatus
from note_cue.consts.qq_consts import TOKEN_PUSH_TIMEOUT_SECONDS
from note_cue.consts.setting_consts import SecretSource, UserSettingKey
from note_cue.consts.slot_consts import SlotState
from note_cue.dao import qq_slot_dao, user_dao, user_setting_dao
from note_cue.dao.database import SessionFactory
from note_cue.dao.errors import DAOError
from note_cue.manager.llbot_client import LlbotError
from note_cue.manager.secret_box import SecretBox, SecretDecryptError
from note_cue.model.orm import QqSlot
from note_cue.service.slot_gateways import LlbotGatewayPool
from note_cue.service.slot_password_store import SlotNotFoundError

logger = logging.getLogger(__name__)

HOLDING_STATES = frozenset({SlotState.PROVISIONING, SlotState.ASSIGNED, SlotState.SUSPENDED})
"""换了 Token 之后要重新下发的状态；回收中的槽位反正要清空。"""


@dataclass(frozen=True, slots=True)
class _PendingPush:
    """一次下发：发出去的是哪一份密文，发完要核对它是不是还是最新的。"""

    user_id: int
    cipher: str


@dataclass(slots=True)
class _ActivePush:
    """正在进行的一次下发，供 ``interrupt`` 叫停。"""

    is_interrupted: bool = False
    deadline: asyncio.Timeout | None = None
    """请求发出之后才有。"""


class QqTokenService:
    """Auth Token 的保存与下发（单例）。"""

    def __init__(self, session_factory: SessionFactory, box: SecretBox, gateways: LlbotGatewayPool) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            box: 全局 ``SecretBox``，按用户派生后加密 ``UserSettingKey.LLBOT_AUTH_TOKEN``。
            gateways: 槽位网关池，下发时取客户端与槽位锁。
        """
        self._session_factory = session_factory
        self._box = box
        self._gateways = gateways
        self._db_lock = asyncio.Lock()
        """只在读写库的短事务里持有：换 Token 与「下发成功、清掉标记」不能交错，否则新 Token 会漏发。"""
        self._distributing: set[int] = set()
        """正在逐个下发的账号。同一账号同时只有一轮，后来的提交只留标记，不去排队等槽位锁。"""
        self._active: dict[int, _ActivePush] = {}
        """槽位 → 正在进行的下发；槽位锁保证同一槽位只有一次。"""

    async def source(self, user_id: int) -> SecretSource:
        """该账号保存的 Token 的来源状态；不返回明文。

        Raises:
            DAOError: 读库失败。
        """
        async with self._session_factory() as session:
            cipher = await user_setting_dao.get_value(session, user_id, UserSettingKey.LLBOT_AUTH_TOKEN)
        if not cipher:
            return SecretSource.UNSET
        try:
            self._box.for_user(user_id).decrypt(cipher)
        except SecretDecryptError:
            return SecretSource.UNREADABLE
        return SecretSource.DASHBOARD

    async def save(self, user_id: int, token: str) -> tuple[int, ...]:
        """保存或更换，再逐个下发到该账号的全部槽位（自己取槽位锁，不同时操作几个槽位）。

        暂停中、准备中的槽位现在下发不了，只做标记：准备中的由分配流程下发，暂停的恢复后由 ``retry_pending`` 补上。
        该账号上一次保存还在下发时同样只做标记：反复提交不会排起长队，占着槽位锁不放。

        Args:
            user_id: 账号。
            token: 已由 Web 层校验格式的 Token。

        Returns:
            没有下发成功、已标为待下发的槽位位置；全部成功时为空。

        Raises:
            DAOError: 保存失败，此时没有下发。
        """
        now = now_millis()
        cipher = self._box.for_user(user_id).encrypt(token)
        async with self._db_lock, self._session_factory() as session:
            await user_setting_dao.upsert_value(session, user_id, UserSettingKey.LLBOT_AUTH_TOKEN, cipher, now)
            slots = [slot for slot in await qq_slot_dao.list_by_user(session, user_id) if slot.state in HOLDING_STATES]
            for slot in slots:
                await qq_slot_dao.set_token_sync_pending(session, slot.id, True, now)
            await session.commit()
        logger.info("llbot auth token saved, user_id=%d, slots=%d", user_id, len(slots))
        if user_id in self._distributing:
            failed = slots
        else:
            self._distributing.add(user_id)
            try:
                failed = [slot for slot in slots if not await self._push_saved(slot, user_id)]
            finally:
                self._distributing.discard(user_id)
        return tuple(slot.ordinal for slot in failed if slot.ordinal is not None)

    def interrupt(self, slot_ids: Collection[int]) -> None:
        """叫停这些槽位上正在进行的下发，让出槽位锁；没有完成的留着待下发标记。

        账号被禁用后调用：停实例不能等一个没有响应的 LLBot 到超时。
        """
        for slot_id in slot_ids:
            push = self._active.get(slot_id)
            if push is None:
                continue
            push.is_interrupted = True
            if push.deadline is not None and not push.deadline.expired():
                push.deadline.reschedule(asyncio.get_running_loop().time())

    async def clear(self, user_id: int) -> None:
        """只删 note-cue 里的副本；已登录的槽位里仍有文件。

        Raises:
            DAOError: 读写库失败。
        """
        async with self._db_lock, self._session_factory() as session:
            await user_setting_dao.delete_values(session, user_id, {UserSettingKey.LLBOT_AUTH_TOKEN})
            for slot in await qq_slot_dao.list_by_user(session, user_id):
                await qq_slot_dao.set_token_sync_pending(session, slot.id, False, now_millis())
            await session.commit()
        logger.info("llbot auth token cleared, user_id=%d", user_id)

    async def push_to_slot(self, slot_id: int) -> bool:
        """把占用者保存的 Token 下发到一个槽位，失败时标为待下发、不抛异常；没有保存过时不做事。

        供 ``SlotService`` 在分配流程里、槽位通过「全新状态」校验之后调用：调用方已持有该槽位的锁，这里不取锁。

        Returns:
            是否下发成功。
        """
        try:
            return await self._push(slot_id)
        except DAOError:
            logger.exception("llbot auth token not pushed, slot_id=%d", slot_id)
            return False

    async def retry_pending(self) -> int:
        """重试待下发的槽位，返回这次成功的个数；供 ``SlotService.reconcile`` 调用。

        逐个槽位自己取锁（不可重入），调用方不得持有任何一把。单个失败不影响其余的，下次再试。

        Raises:
            DAOError: 读待下发列表失败。
        """
        async with self._session_factory() as session:
            pending = await qq_slot_dao.list_token_sync_pending(session)
        pushed = 0
        for slot in pending:
            if not _is_pushable(slot):
                continue
            async with self._gateways.slot_lock(slot.id):
                pushed += await self._push_if_pending(slot.id)
        return pushed

    async def _push_saved(self, slot: QqSlot, user_id: int) -> bool:
        """保存之后下发到一个槽位；等锁期间槽位换了人时不算失败。"""
        if not _is_pushable(slot):
            return False
        async with self._gateways.slot_lock(slot.id):
            current = await self._reload(slot.id)
            if current is not None and current.user_id != user_id:
                return True
            return current is not None and _is_pushable(current) and await self.push_to_slot(slot.id)

    async def _push_if_pending(self, slot_id: int) -> bool:
        """拿到锁之后重新核对再下发；调用方持有该槽位的锁。"""
        slot = await self._reload(slot_id)
        if slot is None or not slot.is_token_sync_pending or not _is_pushable(slot):
            return False
        return await self.push_to_slot(slot_id)

    async def _reload(self, slot_id: int) -> QqSlot | None:
        """重新读槽位；读不到时返回 None 并记日志，标记还在，留给下一次重试。"""
        try:
            async with self._session_factory() as session:
                return await qq_slot_dao.get_slot(session, slot_id)
        except DAOError:
            logger.exception("slot not readable, auth token push postponed, slot_id=%d", slot_id)
            return None

    async def _push(self, slot_id: int) -> bool:
        # 先登记再读账号状态：在这之后禁用的由 interrupt 叫停，之前禁用的 _load 读得到
        active = self._active[slot_id] = _ActivePush()
        try:
            return await self._push_active(slot_id, active)
        finally:
            del self._active[slot_id]

    async def _push_active(self, slot_id: int, active: _ActivePush) -> bool:
        push = await self._load(slot_id)
        if push is None:
            return False
        try:
            token = self._box.for_user(push.user_id).decrypt(push.cipher)
            client = await self._gateways.client_for(slot_id)
            if active.is_interrupted:
                raise TimeoutError
            try:
                async with asyncio.timeout(TOKEN_PUSH_TIMEOUT_SECONDS) as active.deadline:
                    await client.set_auth_token(token)
            finally:
                # 退出之后的 Timeout 不能再改时限
                active.deadline = None
        except (SecretDecryptError, SlotNotFoundError, LlbotError, TimeoutError) as e:
            # 只记类型：LLBot 的提示不可信，可能带着提交的内容
            logger.warning("llbot auth token not pushed, slot_id=%d, error=%s", slot_id, type(e).__name__)
            await self._mark_pending(slot_id)
            return False
        await self._finish(slot_id, push)
        logger.info("llbot auth token pushed, slot_id=%d", slot_id)
        return True

    async def _load(self, slot_id: int) -> _PendingPush | None:
        """槽位占用者保存的密文；没有占用者、账号不是正常状态，或没保存过时返回 None。"""
        async with self._session_factory() as session:
            slot = await qq_slot_dao.get_slot(session, slot_id)
            if slot is None or slot.user_id is None:
                return None
            user = await user_dao.get_user(session, slot.user_id)
            if user is None or user.status != UserStatus.ACTIVE:
                return None
            cipher = await user_setting_dao.get_value(session, slot.user_id, UserSettingKey.LLBOT_AUTH_TOKEN)
        return _PendingPush(slot.user_id, cipher) if cipher else None

    async def _finish(self, slot_id: int, push: _PendingPush) -> None:
        """下发成功：发出去的仍是最新的那一份才清标记；期间又换过的，留给下一次下发。"""
        async with self._db_lock, self._session_factory() as session:
            latest = await user_setting_dao.get_value(session, push.user_id, UserSettingKey.LLBOT_AUTH_TOKEN)
            if latest not in (None, push.cipher):
                return
            await qq_slot_dao.set_token_sync_pending(session, slot_id, False, now_millis())
            await session.commit()

    async def _mark_pending(self, slot_id: int) -> None:
        async with self._session_factory() as session:
            await qq_slot_dao.set_token_sync_pending(session, slot_id, True, now_millis())
            await session.commit()


def _is_pushable(slot: QqSlot) -> bool:
    """实例应当在运行、可以接收 Token；准备中的由分配流程在合适的时机下发。"""
    return slot.state == SlotState.ASSIGNED and slot.fault is None
