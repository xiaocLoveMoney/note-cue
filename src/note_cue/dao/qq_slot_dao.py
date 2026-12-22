"""qq_slot / qq_slot_request 表数据访问：槽位分配、状态迁移、槽位口令与排队。

槽位表是系统表，不按用户隔离；按用户查的函数都带 ``user_id`` 条件。所有函数都不提交，由调用方提交。
状态迁移一律是带条件的 UPDATE，返回是否真的改到了行，并发下不会把一个槽位分给两个人。
"""

from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from sqlalchemy import ColumnElement, and_, delete, exists, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.consts.auth_consts import UserStatus
from note_cue.consts.llbot_consts import WebuiPasswordSource
from note_cue.consts.slot_consts import LEGACY_SLOT_ID, SlotFault, SlotState, SlotStep
from note_cue.dao.dialect import upsert_insert
from note_cue.dao.errors import wrap_dao_errors
from note_cue.model.orm import AppUser, QqSlot, QqSlotRequest

DELETABLE_STATES = (SlotState.FREE, SlotState.DISABLED)
"""没有占用者、也没有异常时，只有这两种状态的槽位能随清单删除。"""


class SlotSpecLike(Protocol):
    """清单里的一个槽位；``manager.slot_manifest.SlotSpec`` 满足这个协议（DAO 不依赖 Manager）。"""

    @property
    def id(self) -> int:
        """槽位编号。"""
        ...

    @property
    def service_name(self) -> str:
        """compose 服务名。"""
        ...

    @property
    def webui_url(self) -> str:
        """LLBot WebUI 地址。"""
        ...

    @property
    def onebot_ws_url(self) -> str:
        """OneBot 正向 WebSocket 地址。"""
        ...

    @property
    def data_dir(self) -> Path:
        """LLBot 数据目录。"""
        ...

    @property
    def egress_dir(self) -> Path | None:
        """边车配置目录；None 表示不带边车。"""
        ...

    @property
    def is_reclaimable(self) -> bool:
        """是否可回收。"""
        ...


@dataclass(frozen=True, slots=True)
class SlotMetaRow:
    """管理端用户列表要的槽位元数据（硬约束 25：不含 QQ 号、代理地址等）。"""

    slot_id: int
    state: str
    fault: str | None
    has_egress: bool
    assigned_at: int | None
    suspended_at: int | None
    qq_last_online_at: int | None


@dataclass(frozen=True, slots=True)
class SlotQueueRow:
    """排队列表的一行。"""

    user_id: int
    username: str
    nickname: str
    requested_at: int


async def _update(session: AsyncSession, *conditions: ColumnElement[bool], **values: Any) -> bool:
    """按条件更新槽位，返回是否改到了行。会话里已加载的 ``QqSlot`` 对象不会同步，需要时重新查询。"""
    statement = update(QqSlot).where(*conditions).values(**values).execution_options(synchronize_session=False)
    result = await session.execute(statement)
    return result.rowcount > 0


# ---------------------------------------------------------------- 查询


@wrap_dao_errors
async def get_slot(session: AsyncSession, slot_id: int) -> QqSlot | None:
    """按编号取槽位；不存在返回 None。会话里已有的旧对象会刷新成库里的值。"""
    return await session.scalar(select(QqSlot).where(QqSlot.id == slot_id).execution_options(populate_existing=True))


@wrap_dao_errors
async def get_by_user(session: AsyncSession, user_id: int) -> QqSlot | None:
    """用户当前占用的槽位（任何状态）；没有返回 None。"""
    return await session.scalar(
        select(QqSlot).where(QqSlot.user_id == user_id).execution_options(populate_existing=True)
    )


@wrap_dao_errors
async def list_slots(session: AsyncSession) -> list[QqSlot]:
    """全部槽位，按编号升序。"""
    return list(await session.scalars(select(QqSlot).order_by(QqSlot.id).execution_options(populate_existing=True)))


@wrap_dao_errors
async def list_runnable(session: AsyncSession, user_id: int | None = None) -> list[tuple[QqSlot, int]]:
    """能建运行时的槽位：已分配、没有异常、占用者账号 active。返回（槽位, 占用者 id），按编号升序。

    Args:
        session: 数据库会话。
        user_id: 只看这个用户的槽位；None 表示全部。
    """
    statement = (
        select(QqSlot, AppUser.id)
        .join(AppUser, AppUser.id == QqSlot.user_id)
        .where(QqSlot.state == SlotState.ASSIGNED, QqSlot.fault.is_(None), AppUser.status == UserStatus.ACTIVE)
        .order_by(QqSlot.id)
        .execution_options(populate_existing=True)
    )
    if user_id is not None:
        statement = statement.where(QqSlot.user_id == user_id)
    return [(slot, owner_id) for slot, owner_id in await session.execute(statement)]


@wrap_dao_errors
async def list_by_state(session: AsyncSession, states: Collection[SlotState]) -> list[QqSlot]:
    """处于这些状态的槽位（含带异常的），按编号升序。"""
    statement = select(QqSlot).where(QqSlot.state.in_(sorted(states))).order_by(QqSlot.id)
    return list(await session.scalars(statement.execution_options(populate_existing=True)))


@wrap_dao_errors
async def list_sync_pending(session: AsyncSession) -> list[QqSlot]:
    """代理没同步成功、等待重试的槽位，按编号升序。"""
    statement = select(QqSlot).where(QqSlot.is_proxy_sync_pending.is_(True)).order_by(QqSlot.id)
    return list(await session.scalars(statement.execution_options(populate_existing=True)))


# ---------------------------------------------------------------- 清单同步


@wrap_dao_errors
async def upsert_from_spec(
    session: AsyncSession, spec: SlotSpecLike, now: int, *, new_state: SlotState = SlotState.FREE
) -> None:
    """按清单新增或刷新一个槽位：新增时状态为 ``new_state``（数据目录里有残留时传回收中）；
    已存在时只更新服务名、地址、目录、是否带边车与是否可回收，不改状态。

    异常标记不在这里改：清掉 ``manifest_missing``、标记 ``egress_removed`` 由 ``SlotService.sync_manifest`` 决定。
    0 号槽位首次插入用 ``insert_legacy_slot``，之后同样经这里刷新。
    """
    described = {
        "service_name": spec.service_name,
        "webui_url": spec.webui_url,
        "onebot_ws_url": spec.onebot_ws_url,
        "data_dir": spec.data_dir.as_posix(),
        "egress_dir": None if spec.egress_dir is None else spec.egress_dir.as_posix(),
        "has_egress": spec.egress_dir is not None,
        "is_reclaimable": spec.is_reclaimable,
        "gmt_modified": now,
    }
    insert = upsert_insert(session, QqSlot)
    await session.execute(
        insert.values(id=spec.id, state=new_state, gmt_create=now, **described).on_conflict_do_update(
            index_elements=[QqSlot.id], set_=described
        )
    )


@wrap_dao_errors
async def insert_legacy_slot(session: AsyncSession, spec: SlotSpecLike, user_id: int | None, now: int) -> bool:
    """库里还没有 0 号槽位时插入（正常由迁移建好，这里兜住直接建表的库）。已存在返回 False，不改绑定。

    Args:
        session: 数据库会话。
        spec: 环境变量合成的 0 号槽位。
        user_id: 初始 owner；None 表示没有归属，状态为停用。
        now: 当前毫秒时间戳。
    """
    insert = upsert_insert(session, QqSlot)
    result = await session.execute(
        insert.values(
            id=LEGACY_SLOT_ID,
            service_name=spec.service_name,
            webui_url=spec.webui_url,
            onebot_ws_url=spec.onebot_ws_url,
            data_dir=spec.data_dir.as_posix(),
            has_egress=False,
            is_reclaimable=False,
            state=SlotState.DISABLED if user_id is None else SlotState.ASSIGNED,
            user_id=user_id,
            assigned_at=None if user_id is None else now,
            gmt_create=now,
            gmt_modified=now,
        ).on_conflict_do_nothing(index_elements=[QqSlot.id])
    )
    return result.rowcount > 0


@wrap_dao_errors
async def delete_unassigned(session: AsyncSession, slot_id: int) -> bool:
    """删除没有占用者的空闲或停用槽位；其余状态与 0 号不删，返回 False。

    回收没完成的（含失败的）必须留着：删掉就忘了数据还没清，槽位再加回清单时会被当成新的分给别人。
    """
    result = await session.execute(
        delete(QqSlot)
        .where(QqSlot.id == slot_id, QqSlot.id != LEGACY_SLOT_ID, QqSlot.user_id.is_(None))
        .where(QqSlot.state.in_(DELETABLE_STATES))
        .execution_options(synchronize_session=False)
    )
    return result.rowcount > 0


# ---------------------------------------------------------------- 状态迁移


@wrap_dao_errors
async def claim_free(session: AsyncSession, slot_id: int, user_id: int, now: int) -> bool:
    """占住一个空闲槽位（``free`` → ``provisioning``）。槽位已被占、有异常、是 0 号，或用户已有槽位时返回 False。

    Raises:
        DAOError: 同一个用户并发占两个槽位，被唯一约束 ``uq_qq_slot_user`` 挡下。
    """
    occupied = QqSlot.__table__.alias("occupied")
    return await _update(
        session,
        QqSlot.id == slot_id,
        QqSlot.id != LEGACY_SLOT_ID,
        QqSlot.state == SlotState.FREE,
        QqSlot.fault.is_(None),
        QqSlot.user_id.is_(None),
        ~exists().where(occupied.c.user_id == user_id),
        user_id=user_id,
        state=SlotState.PROVISIONING,
        assigned_at=now,
        gmt_modified=now,
    )


@wrap_dao_errors
async def transition(
    session: AsyncSession,
    slot_id: int,
    *,
    from_states: Collection[SlotState],
    to_state: SlotState,
    now: int,
    user_id: int | None = None,
    clear_fault: bool = False,
) -> bool:
    """带条件地切换状态，返回是否切换成功。

    不改占用者：占用者由 ``claim_free`` 写入、``reset_after_reclaim`` 清空。目标是 ``assigned`` 时一并清空
    ``suspended_at`` 与 ``reclaim_warned_at``；切到 ``suspended`` 后由调用方在同一事务里调 ``set_suspended`` 记时间。

    Args:
        session: 数据库会话。
        slot_id: 槽位编号。
        from_states: 只有当前处于这些状态之一才切换。
        to_state: 目标状态。
        now: 当前毫秒时间戳。
        user_id: 非空时附加条件「仍由这个用户占用」，防止处理期间槽位换了人。
        clear_fault: 为真时一并清掉异常；为假时异常原样保留。
    """
    conditions = [QqSlot.id == slot_id, QqSlot.state.in_(sorted(from_states))]
    if user_id is not None:
        conditions.append(QqSlot.user_id == user_id)
    values: dict[str, Any] = {"state": to_state, "gmt_modified": now}
    if to_state == SlotState.ASSIGNED:
        values |= {"suspended_at": None, "reclaim_warned_at": None}
    if clear_fault:
        values |= {"fault": None, "fault_step": ""}
    return await _update(session, *conditions, **values)


@wrap_dao_errors
async def set_fault(session: AsyncSession, slot_id: int, fault: SlotFault, step: SlotStep | None, now: int) -> None:
    """标记异常；``step`` 为 None 表示不是某个步骤出的错。状态与占用者不变。"""
    await _update(session, QqSlot.id == slot_id, fault=fault, fault_step="" if step is None else step, gmt_modified=now)


@wrap_dao_errors
async def clear_fault(session: AsyncSession, slot_id: int, now: int) -> bool:
    """清掉异常；本来就没有异常时返回 False。"""
    return await _update(
        session, QqSlot.id == slot_id, QqSlot.fault.is_not(None), fault=None, fault_step="", gmt_modified=now
    )


@wrap_dao_errors
async def reset_after_reclaim(session: AsyncSession, slot_id: int, now: int) -> bool:
    """回收校验通过后回到空闲：清空占用者、OneBot token、各时间与待同步标记。只对 ``reclaiming`` 有效。

    WebUI 口令属于槽位本身，保留给下一个占用者继续用。
    """
    return await _update(
        session,
        QqSlot.id == slot_id,
        QqSlot.id != LEGACY_SLOT_ID,
        QqSlot.state == SlotState.RECLAIMING,
        state=SlotState.FREE,
        fault=None,
        fault_step="",
        user_id=None,
        onebot_token_cipher=None,
        assigned_at=None,
        suspended_at=None,
        resumed_at=None,
        reclaim_warned_at=None,
        qq_last_online_at=None,
        is_proxy_sync_pending=False,
        gmt_modified=now,
    )


# ---------------------------------------------------------------- 单字段更新


@wrap_dao_errors
async def set_onebot_token(session: AsyncSession, slot_id: int, cipher: str, now: int) -> None:
    """保存 OneBot token 密文。"""
    await _update(session, QqSlot.id == slot_id, onebot_token_cipher=cipher, gmt_modified=now)


@wrap_dao_errors
async def touch_online(session: AsyncSession, slot_ids: Collection[int], now: int) -> None:
    """把这些槽位的「QQ 最近在线时间」更新为当前时间。"""
    if not slot_ids:
        return
    await _update(session, QqSlot.id.in_(sorted(slot_ids)), qq_last_online_at=now, gmt_modified=now)


@wrap_dao_errors
async def set_proxy_sync_pending(session: AsyncSession, slot_id: int, is_pending: bool, now: int) -> None:
    """标记或清除「代理待同步」。"""
    await _update(session, QqSlot.id == slot_id, is_proxy_sync_pending=is_pending, gmt_modified=now)


@wrap_dao_errors
async def set_suspended(session: AsyncSession, slot_id: int, now: int) -> None:
    """记下暂停时间，并清掉上一次的回收通知时间。"""
    await _update(session, QqSlot.id == slot_id, suspended_at=now, reclaim_warned_at=None, gmt_modified=now)


@wrap_dao_errors
async def set_resumed(session: AsyncSession, slot_id: int, now: int) -> None:
    """记下从暂停恢复的时间，不活跃的天数从这时重新算起。"""
    await _update(session, QqSlot.id == slot_id, resumed_at=now, gmt_modified=now)


@wrap_dao_errors
async def set_reclaim_warned(session: AsyncSession, slot_id: int, now: int) -> None:
    """记下发出回收通知的时间。"""
    await _update(session, QqSlot.id == slot_id, reclaim_warned_at=now, gmt_modified=now)


# ---------------------------------------------------------------- WebUI 口令


@wrap_dao_errors
async def get_webui_password(session: AsyncSession, slot_id: int) -> tuple[str | None, str, str, str]:
    """返回（口令密文, 来历, 库里口令被拒指纹, 口令文件被拒指纹）；槽位不存在时全为空。"""
    row = (
        await session.execute(
            select(
                QqSlot.webui_password_cipher,
                QqSlot.webui_password_origin,
                QqSlot.rejected_stored_fingerprint,
                QqSlot.rejected_file_fingerprint,
            ).where(QqSlot.id == slot_id)
        )
    ).first()
    return (None, "", "", "") if row is None else (row[0], row[1], row[2], row[3])


@wrap_dao_errors
async def save_generated_webui_password(session: AsyncSession, slot_id: int, cipher: str, now: int) -> bool:
    """保存 note-cue 生成的口令密文；已有密文（包括解不开的）或槽位不存在时不写，返回 False。"""
    has_no_cipher = or_(QqSlot.webui_password_cipher.is_(None), QqSlot.webui_password_cipher == "")
    return await _update(
        session,
        QqSlot.id == slot_id,
        has_no_cipher,
        webui_password_cipher=cipher,
        webui_password_origin=WebuiPasswordSource.GENERATED,
        gmt_modified=now,
    )


@wrap_dao_errors
async def set_webui_password(
    session: AsyncSession, slot_id: int, cipher: str, origin: WebuiPasswordSource, now: int
) -> bool:
    """覆盖保存口令密文，并清除库里口令的被拒记录（重新填写就是要求再试一次）。槽位不存在返回 False。"""
    return await _update(
        session,
        QqSlot.id == slot_id,
        webui_password_cipher=cipher,
        webui_password_origin=origin,
        rejected_stored_fingerprint="",
        gmt_modified=now,
    )


@wrap_dao_errors
async def clear_webui_password(session: AsyncSession, slot_id: int, now: int) -> None:
    """清除库里的口令（包括解不开的密文）、来历与它的被拒记录。"""
    await _update(
        session,
        QqSlot.id == slot_id,
        webui_password_cipher=None,
        webui_password_origin="",
        rejected_stored_fingerprint="",
        gmt_modified=now,
    )


@wrap_dao_errors
async def save_rejections(session: AsyncSession, slot_id: int, stored: str, file: str, now: int) -> None:
    """覆盖保存两个来源位置的被拒指纹；空串表示清除。"""
    await _update(
        session,
        QqSlot.id == slot_id,
        rejected_stored_fingerprint=stored,
        rejected_file_fingerprint=file,
        gmt_modified=now,
    )


# ---------------------------------------------------------------- 排队


@wrap_dao_errors
async def enqueue_request(session: AsyncSession, user_id: int, now: int) -> bool:
    """排到队尾；已在队列里时不改原来的位置，返回 False。"""
    insert = upsert_insert(session, QqSlotRequest)
    result = await session.execute(
        insert.values(user_id=user_id, requested_at=now, gmt_create=now).on_conflict_do_nothing(
            index_elements=[QqSlotRequest.user_id]
        )
    )
    return result.rowcount > 0


@wrap_dao_errors
async def delete_request(session: AsyncSession, user_id: int) -> bool:
    """离开队列；本来就不在队列里返回 False。"""
    result = await session.execute(
        delete(QqSlotRequest).where(QqSlotRequest.user_id == user_id).execution_options(synchronize_session=False)
    )
    return result.rowcount > 0


@wrap_dao_errors
async def queue_position(session: AsyncSession, user_id: int) -> int | None:
    """排队位置（从 1 开始）：比自己早的条数加一；不在队列里返回 None。"""
    requested_at = await session.scalar(select(QqSlotRequest.requested_at).where(QqSlotRequest.user_id == user_id))
    if requested_at is None:
        return None
    is_earlier = or_(
        QqSlotRequest.requested_at < requested_at,
        and_(QqSlotRequest.requested_at == requested_at, QqSlotRequest.user_id < user_id),
    )
    ahead = await session.scalar(select(func.count()).select_from(QqSlotRequest).where(is_earlier))
    return (ahead or 0) + 1


@wrap_dao_errors
async def queue_length(session: AsyncSession) -> int:
    """排队总人数。"""
    return await session.scalar(select(func.count()).select_from(QqSlotRequest)) or 0


@wrap_dao_errors
async def list_queue(session: AsyncSession, limit: int) -> list[SlotQueueRow]:
    """管理端排队列表：先来的在前，最多 ``limit`` 条。"""
    statement = (
        select(QqSlotRequest.user_id, AppUser.username, AppUser.nickname, QqSlotRequest.requested_at)
        .join(AppUser, AppUser.id == QqSlotRequest.user_id)
        .order_by(QqSlotRequest.requested_at, QqSlotRequest.user_id)
        .limit(limit)
    )
    return [SlotQueueRow(*row) for row in await session.execute(statement)]


@wrap_dao_errors
async def next_requests(session: AsyncSession, limit: int) -> list[int]:
    """接下来该分配的用户 id，先来的在前；账号不是 active 的跳过（仍留在队列里）。"""
    statement = (
        select(QqSlotRequest.user_id)
        .join(AppUser, AppUser.id == QqSlotRequest.user_id)
        .where(AppUser.status == UserStatus.ACTIVE)
        .order_by(QqSlotRequest.requested_at, QqSlotRequest.user_id)
        .limit(limit)
    )
    return list(await session.scalars(statement))


# ---------------------------------------------------------------- 管理端


@wrap_dao_errors
async def slot_meta_by_users(session: AsyncSession, user_ids: Collection[int]) -> dict[int, SlotMetaRow]:
    """这些用户各自槽位的元数据；没有槽位的用户不在结果里。"""
    if not user_ids:
        return {}
    statement = select(
        QqSlot.user_id,
        QqSlot.id,
        QqSlot.state,
        QqSlot.fault,
        QqSlot.has_egress,
        QqSlot.assigned_at,
        QqSlot.suspended_at,
        QqSlot.qq_last_online_at,
    ).where(QqSlot.user_id.in_(sorted(user_ids)))
    return {user_id: SlotMetaRow(*row) for user_id, *row in await session.execute(statement)}
