"""QQ 档案：登录时把槽位绑到档案、看板切换与筛选所需的列表、备注名。

页面与接口只用账号内编号 ``seq``；档案的内部 id 不出现在地址、页面与接口里。
"""

import logging
from collections.abc import Collection
from dataclasses import dataclass
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.clock import now_millis
from note_cue.consts.qq_consts import (
    MAX_QQ_FILTER_VALUES,
    MAX_QQ_LABEL_LENGTH,
    MAX_QQ_SEQ,
    MIN_QQ_SEQ,
    QQ_DEFAULT_NAME,
)
from note_cue.dao import qq_slot_dao, user_qq_dao
from note_cue.dao.database import SessionFactory
from note_cue.dao.item_dao import ALL_QQ, QqFilter
from note_cue.service.errors import InvalidInputError, ServiceError
from note_cue.service.sanitizer import mask_id

logger = logging.getLogger(__name__)


class QqNotFoundError(ServiceError):
    """没有这个编号的 QQ，或不属于当前用户（两者不区分，一律 404）。"""


class SlotPresence(Protocol):
    """查槽位是否在线；``TenantRegistry`` 满足这个协议。"""

    def is_slot_online(self, slot_id: int) -> bool:
        """这个槽位的 OneBot 是否已连上。"""
        ...


@dataclass(frozen=True, slots=True)
class QqBinding:
    """登录时的绑定结果。"""

    user_qq_id: int
    """这个号码的档案 id。"""
    duplicate_ordinal: int | None = None
    """号码已绑在用户的另一个槽位上时，那个槽位的位置；此时没有绑定，不得采集。"""


@dataclass(frozen=True, slots=True)
class QqAccountView:
    """用户的一个 QQ，供切换器、筛选与 QQ 接入页展示。

    Attributes:
        user_qq_id: 档案 id，只在服务端内部用，不得输出到页面。
        seq: 账号内编号，地址参数 ``qq`` 用它。
        label: 用户写的备注名；没写为 None。
        masked_id: 脱敏后的号码；还不知道号码时为空串。
        ordinal: 现在登录在哪个位置；没有占着槽位为 None。
        is_online: 是否在线。
        is_disowned: 用户已标为「不再是我的号」。
    """

    user_qq_id: int
    seq: int
    label: str | None
    masked_id: str
    ordinal: int | None
    is_online: bool
    is_disowned: bool = False

    @property
    def name(self) -> str:
        """显示名：备注名，没有则为「QQ 1」。"""
        return self.label or QQ_DEFAULT_NAME.format(seq=self.seq)

    @property
    def is_retired(self) -> bool:
        """已停用：没有登录在任何槽位上，只剩历史。"""
        return self.ordinal is None


async def bind_on_login(session: AsyncSession, user_id: int, slot_id: int, self_id: int, now: int) -> QqBinding:
    """槽位登录了 ``self_id``：取得（或新建）档案并把槽位指向它（调用方负责提交）。

    槽位原来登录的是另一个号时，旧档案保留，但不再算在任何群里。号码已绑在用户的另一个槽位上时不改绑定。

    Raises:
        DAOError: 读写库失败。
    """
    account = await user_qq_dao.ensure_account(session, user_id, self_id, now)
    slots = await qq_slot_dao.list_by_user(session, user_id)
    previous_id = next((slot.user_qq_id for slot in slots if slot.id == slot_id), None)
    if not await qq_slot_dao.bind_user_qq(session, slot_id, user_id, account.id, now):
        slots = await qq_slot_dao.list_by_user(session, user_id)
        other = next((slot for slot in slots if slot.user_qq_id == account.id and slot.id != slot_id), None)
        if other is not None:
            await _leave_previous(session, slot_id, user_id, previous_id, now)
            return QqBinding(account.id, other.ordinal)
        # 槽位刚被回收或换人：运行时随即会被停掉，这里只是不改绑定
        logger.warning("slot is no longer owned by this user, not bound, user_id=%d, slot_id=%d", user_id, slot_id)
        return QqBinding(account.id)
    await user_qq_dao.clear_disowned(session, account.id, now)
    if previous_id != account.id and previous_id is not None:
        await user_qq_dao.mark_all_left(session, previous_id, now)
    return QqBinding(account.id)


async def _leave_previous(session: AsyncSession, slot_id: int, user_id: int, previous_id: int | None, now: int) -> None:
    """槽位登录了重复的号码：原来那个号已经不在这个槽位上了。"""
    if previous_id is None:
        return
    if await qq_slot_dao.unbind_user_qq(session, slot_id, user_id, previous_id, now):
        await user_qq_dao.mark_all_left(session, previous_id, now)


class UserQqService:
    """QQ 档案服务（单例）。"""

    def __init__(self, session_factory: SessionFactory, presence: SlotPresence) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            presence: 查槽位是否在线。
        """
        self._session_factory = session_factory
        self._presence = presence

    async def list_accounts(self, user_id: int) -> tuple[QqAccountView, ...]:
        """用户的全部 QQ（含已停用的），按编号升序。

        Raises:
            DAOError: 读库失败。
        """
        async with self._session_factory() as session:
            accounts = await user_qq_dao.list_accounts(session, user_id)
            slots = await qq_slot_dao.list_by_user(session, user_id)
        by_account = {slot.user_qq_id: slot for slot in slots if slot.user_qq_id is not None}
        views = []
        for account in accounts:
            slot = by_account.get(account.id)
            views.append(
                QqAccountView(
                    user_qq_id=account.id,
                    seq=account.seq,
                    label=account.label,
                    masked_id="" if account.self_id is None else mask_id(account.self_id),
                    ordinal=None if slot is None else slot.ordinal,
                    is_online=slot is not None and self._presence.is_slot_online(slot.id),
                    is_disowned=account.is_disowned,
                )
            )
        return tuple(views)

    async def resolve_filter(self, user_id: int, seqs: Collection[int]) -> QqFilter:
        """把地址参数 ``qq`` 的取值换成查询条件；没有取值时为 ``ALL_QQ``，重复的去重。

        Raises:
            InvalidInputError: 个数超过 ``MAX_QQ_FILTER_VALUES``，或编号越界。
            QqNotFoundError: 有任何一个编号不存在或不属于该用户；不悄悄忽略。
            DAOError: 读库失败。
        """
        if not seqs:
            return ALL_QQ
        if len(seqs) > MAX_QQ_FILTER_VALUES or not all(MIN_QQ_SEQ <= seq <= MAX_QQ_SEQ for seq in seqs):
            raise InvalidInputError("qq filter out of range")
        wanted = sorted(set(seqs))
        async with self._session_factory() as session:
            found = await user_qq_dao.map_seqs(session, user_id, wanted)
        if len(found) != len(wanted):
            raise QqNotFoundError("qq not found")
        return QqFilter(tuple(found[seq] for seq in wanted))

    async def rename(self, user_id: int, seq: int, label: str) -> None:
        """改备注名；空白表示清除，恢复成「QQ 1」。

        Raises:
            InvalidInputError: 太长，或含控制字符、换行等不可见字符。
            QqNotFoundError: 编号不存在或不属于该用户。
            DAOError: 写库失败。
        """
        text = label.strip()
        if len(text) > MAX_QQ_LABEL_LENGTH or not text.isprintable():
            raise InvalidInputError("invalid qq label")
        async with self._session_factory() as session:
            is_found = await user_qq_dao.set_label(session, user_id, seq, text or None, now_millis())
            await session.commit()
        if not is_found:
            raise QqNotFoundError("qq not found")

    async def set_disowned(self, user_id: int, seq: int, is_disowned: bool) -> bool:
        """标记一个停用的 QQ「不再是我的号」，或改回来；标记后 @ 它不再算「@我」，历史不变。

        Returns:
            是否改了；这个 QQ 正占着位置时为 False。

        Raises:
            QqNotFoundError: 编号不存在或不属于该用户。
            DAOError: 读写库失败。
        """
        async with self._session_factory() as session:
            if await user_qq_dao.get_by_seq(session, user_id, seq) is None:
                raise QqNotFoundError("qq not found")
            is_changed = await user_qq_dao.set_disowned(session, user_id, seq, is_disowned, now_millis())
            await session.commit()
        return is_changed

    async def bound_account_id(self, slot_id: int, user_id: int) -> int | None:
        """槽位现在登录的 QQ 档案 id；没有登录过，或槽位不是该用户的，返回 None。

        退出登录之前读，供 ``unbind_slot`` 核对。

        Raises:
            DAOError: 读库失败。
        """
        async with self._session_factory() as session:
            slot = await qq_slot_dao.get_slot(session, slot_id)
        return slot.user_qq_id if slot is not None and slot.user_id == user_id else None

    async def unbind_slot(self, slot_id: int, user_id: int, user_qq_id: int) -> bool:
        """槽位退出了 QQ 登录：档案与历史保留，标为已停用，不再算在任何群里。

        退出要等 LLBot 响应，其间槽位可能已被回收并分给别人，所以只在仍是这个用户、这个 QQ 时才改。

        Args:
            slot_id: 槽位。
            user_id: 退出前的占用者。
            user_qq_id: 退出前登录的 QQ 档案，由 ``bound_account_id`` 取得。

        Returns:
            是否改了。

        Raises:
            DAOError: 读写库失败。
        """
        now = now_millis()
        async with self._session_factory() as session:
            is_unbound = await qq_slot_dao.unbind_user_qq(session, slot_id, user_id, user_qq_id, now)
            if is_unbound:
                await user_qq_dao.mark_all_left(session, user_qq_id, now)
                await session.commit()
        return is_unbound
