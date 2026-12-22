"""「QQ 接入」页的状态判断：一个槽位该显示哪块内容、QQ 列表里每个位置的状态。

只读，不改任何东西；页面与轮询接口共用，免得两边的口径不一致。
"""

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from note_cue.app_context import AppContext
from note_cue.clock import now_millis
from note_cue.consts.llbot_consts import QqLoginStage
from note_cue.consts.qq_consts import QqRowStatus
from note_cue.consts.qq_slot_consts import QqSlotPanel
from note_cue.consts.slot_consts import MAX_ACCOUNT_SLOTS, MIN_SLOT_ORDINAL, SlotState
from note_cue.service.qq_login_service import QqLoginView
from note_cue.service.slot_service import UserSlotsView, UserSlotView
from note_cue.service.tenant_runtime import TenantRuntime
from note_cue.service.user_qq_service import QqAccountView

PASSWORD_PROBLEM_STAGES = frozenset(
    {QqLoginStage.WEBUI_PASSWORD_REQUIRED, QqLoginStage.WEBUI_PASSWORD_REJECTED, QqLoginStage.WEBUI_LOCKED}
)
"""槽位口令出了问题的阶段：只有 0 号槽位的用户能自己处理。"""
SLOT_STATE_PANELS = {
    SlotState.PROVISIONING: QqSlotPanel.PREPARING,
    SlotState.SUSPENDED: QqSlotPanel.SUSPENDED,
}
"""没有异常时各状态对应的内容；``assigned`` 另行判断，其余一律「维护中」。"""
PANEL_ROW_STATUSES: Mapping[QqSlotPanel, QqRowStatus] = {
    QqSlotPanel.PREPARING: QqRowStatus.PREPARING,
    QqSlotPanel.STARTING: QqRowStatus.STARTING,
    QqSlotPanel.SUSPENDED: QqRowStatus.SUSPENDED,
    QqSlotPanel.EGRESS_FAULT: QqRowStatus.EGRESS_FAULT,
    QqSlotPanel.LLBOT_NOT_READY: QqRowStatus.UNREACHABLE,
}
"""单个槽位的内容在列表里对应的状态；其余一律「维护中」。"""
STAGE_ROW_STATUSES: Mapping[QqLoginStage, QqRowStatus] = {
    QqLoginStage.NEED_AUTH_TOKEN: QqRowStatus.NEED_TOKEN,
    QqLoginStage.CHECKING_AUTH_TOKEN: QqRowStatus.CHECKING_TOKEN,
    QqLoginStage.NEED_SCAN: QqRowStatus.NEED_LOGIN,
    QqLoginStage.ONLINE: QqRowStatus.LOGGED_IN,
}
"""LLBot 的阶段在列表里对应的状态；其余一律「暂时连不上」。"""
POLLED_ROW_STATUSES = frozenset(
    {QqRowStatus.PREPARING, QqRowStatus.STARTING, QqRowStatus.RECLAIMING, QqRowStatus.LOGGED_IN}
)
"""自己会变化、列表页要跟着刷新的状态。"""

LOGGED_IN_ROW_STATUSES = frozenset({QqRowStatus.ONLINE, QqRowStatus.LOGGED_IN, QqRowStatus.DUPLICATE})
"""QQ 正登录着的状态：此时更换 Auth Token 要先勾选确认。"""


@dataclass(frozen=True, slots=True)
class QqSlotRow:
    """QQ 列表里的一个位置。

    Attributes:
        ordinal: 位置，地址参数 ``slot`` 用它。
        status: 状态。
        slot: 占着的槽位；空位为 None。
        account: 登录在这个位置的 QQ 档案；没有登录过为 None。
        message: LLBot 给出的提示（已限长、号码已打码）。
        duplicate_ordinal: 登录的号已在另一个位置登录时，那个位置。
    """

    ordinal: int
    status: QqRowStatus
    slot: UserSlotView | None = None
    account: QqAccountView | None = None
    message: str = ""
    duplicate_ordinal: int | None = None


def has_slot_list(view: UserSlotsView) -> bool:
    """``/qq`` 要不要先列出各个位置：能接几个 QQ，或已经占着几个。只有一个位置时直接显示它。"""
    return view.limit > MIN_SLOT_ORDINAL or len(view.slots) > MIN_SLOT_ORDINAL


def slot_panel(slot: UserSlotView, *, is_running: bool, is_sidecar_stale: bool) -> QqSlotPanel | None:
    """不用访问 LLBot 就能判断的分支。

    Args:
        slot: 用户的槽位状态。
        is_running: 用户的运行时是否在。
        is_sidecar_stale: 边车是否已停止更新状态。

    Returns:
        要显示的内容；None 表示槽位可用，接着看 LLBot 的状态。
    """
    if not slot.has_slot:
        return QqSlotPanel.APPLY if slot.queue_position is None else QqSlotPanel.QUEUED
    if slot.has_fault:
        return QqSlotPanel.MAINTENANCE
    if slot.state != SlotState.ASSIGNED:
        return SLOT_STATE_PANELS.get(slot.state, QqSlotPanel.MAINTENANCE)
    if is_sidecar_stale:
        return QqSlotPanel.EGRESS_FAULT
    return None if is_running else QqSlotPanel.STARTING


def llbot_panel(slot: UserSlotView, login: QqLoginView) -> QqSlotPanel | None:
    """LLBot 用不了、而用户自己又处理不了时显示的内容；0 号槽位由部署者自己维护，一律走向导。

    Args:
        slot: 用户的槽位状态。
        login: LLBot 的登录状态。

    Returns:
        要显示的内容；None 表示显示接入向导。
    """
    if slot.is_legacy:
        return None
    if login.stage in PASSWORD_PROBLEM_STAGES:
        return QqSlotPanel.MAINTENANCE
    if login.stage != QqLoginStage.UNREACHABLE:
        return None
    is_egress_suspected = slot.has_egress and not login.is_llbot_responding
    return QqSlotPanel.EGRESS_FAULT if is_egress_suspected else QqSlotPanel.LLBOT_NOT_READY


def slot_snapshot(slot: UserSlotView, *, is_running: bool) -> dict[str, Any]:
    """单个槽位的页面轮询比对的内容；只有当前用户自己的状态，不含槽位编号与异常类别。"""
    return {
        "state": slot.state.value if slot.state is not None else None,
        "queue_position": slot.queue_position,
        "queue_length": slot.queue_length,
        "has_fault": slot.has_fault,
        "is_running": is_running,
    }


def list_snapshot(context: AppContext, view: UserSlotsView) -> dict[str, Any]:
    """列表页轮询比对的内容。各位置拼成一个字符串：页面脚本逐项用 ``===`` 比较，不比较嵌套结构。"""
    parts = [
        f"{slot.ordinal}:{slot.state}:{int(slot.has_fault)}:{int(is_online)}:{int(is_running)}"
        for slot in view.slots
        for is_running, is_online in [_runtime_flags(context, slot)]
    ]
    return {"slots": ",".join(parts), "queue_position": view.queue_position, "queue_length": view.queue_length}


def _runtime_flags(context: AppContext, slot: UserSlotView) -> tuple[bool, bool]:
    """（运行时是否在, OneBot 是否已连上）。"""
    runtime = None if slot.slot_id is None else context.tenants.get(slot.slot_id)
    return runtime is not None, runtime is not None and runtime.is_connected


async def load_slot_rows(
    context: AppContext, user_id: int, view: UserSlotsView, accounts: tuple[QqAccountView, ...]
) -> tuple[QqSlotRow, ...]:
    """列表页的各个位置：占着的，加上还能申请的空位，按位置升序。

    几个槽位的 LLBot 同时问，一个连不上不会拖慢其余的；个数不超过 ``MAX_ACCOUNT_SLOTS``。

    Args:
        context: 应用容器。
        user_id: 当前用户。
        view: 该用户的全部槽位。
        accounts: 该用户的全部 QQ 档案。

    Raises:
        DAOError: 读库失败。
    """
    by_ordinal = {account.ordinal: account for account in accounts if account.ordinal is not None}
    occupied = [(slot, slot.ordinal) for slot in view.slots if slot.ordinal is not None]
    rows = await asyncio.gather(
        *(_load_row(context, user_id, slot, ordinal, by_ordinal.get(ordinal)) for slot, ordinal in occupied)
    )
    taken = {ordinal for _, ordinal in occupied}
    vacant = [ordinal for ordinal in range(MIN_SLOT_ORDINAL, MAX_ACCOUNT_SLOTS + 1) if ordinal not in taken]
    vacant_rows = [QqSlotRow(ordinal, QqRowStatus.VACANT) for ordinal in vacant[: max(0, view.limit - len(taken))]]
    return tuple(sorted([*rows, *vacant_rows], key=lambda row: row.ordinal))


async def _load_row(
    context: AppContext, user_id: int, slot: UserSlotView, ordinal: int, account: QqAccountView | None
) -> QqSlotRow:
    if slot.state == SlotState.RECLAIMING and not slot.has_fault:
        return QqSlotRow(ordinal, QqRowStatus.RECLAIMING, slot, account)
    runtime = None if slot.slot_id is None else context.tenants.get(slot.slot_id)
    is_sidecar_stale = False
    if slot.has_egress:
        sidecar = await context.slot_egress.sidecar_status(user_id, ordinal)
        is_sidecar_stale = sidecar is not None and sidecar.is_stale(now_millis())
    panel = slot_panel(slot, is_running=runtime is not None, is_sidecar_stale=is_sidecar_stale)
    if panel is not None or runtime is None:
        status = PANEL_ROW_STATUSES.get(panel or QqSlotPanel.STARTING, QqRowStatus.MAINTENANCE)
        return QqSlotRow(ordinal, status, slot, account)
    if runtime.duplicate_ordinal is not None:
        duplicate = runtime.duplicate_ordinal
        return QqSlotRow(ordinal, QqRowStatus.DUPLICATE, slot, account, duplicate_ordinal=duplicate)
    if runtime.is_connected:
        return QqSlotRow(ordinal, QqRowStatus.ONLINE, slot, account)
    return await _load_offline_row(runtime, slot, ordinal, account)


async def _load_offline_row(
    runtime: TenantRuntime, slot: UserSlotView, ordinal: int, account: QqAccountView | None
) -> QqSlotRow:
    """没连上的槽位：问一次 LLBot 卡在哪一步，不取二维码。"""
    login = await runtime.qq_login.view(should_load_qrcode=False)
    panel = llbot_panel(slot, login)
    if panel is not None:
        status = PANEL_ROW_STATUSES.get(panel, QqRowStatus.MAINTENANCE)
    else:
        status = STAGE_ROW_STATUSES.get(login.stage, QqRowStatus.UNREACHABLE)
    return QqSlotRow(ordinal, status, slot, account, login.message)
