"""接入向导：由库里的事实推出当前该显示哪一屏，以及这一屏的进展。

只有纯函数，不读库也不看用户点过什么：退出再进来、换一台电脑打开，看到的都是同一屏。
"""

from dataclasses import dataclass
from enum import IntEnum, StrEnum

from note_cue.consts.time_consts import MILLIS_PER_MINUTE, MILLIS_PER_SECOND
from note_cue_hub.consts.node_consts import NODE_STALE_MINUTES, WIZARD_SLOW_MINUTES, UpdateResult
from note_cue_hub.model.orm import Node, NodeInstallToken

FAILED_RESULTS = frozenset({UpdateResult.FAILED, UpdateResult.ROLLED_BACK})


class WizardStep(IntEnum):
    """向导的五屏。"""

    NAME = 1
    COMMAND = 2
    WAIT = 3
    DOMAIN = 4
    ACCOUNT = 5


class WizardStatus(StrEnum):
    """当前屏的进展。页面轮询时，它变了就重新加载。"""

    TODO = "todo"
    """等用户在网页上操作。"""
    WAITING = "waiting"
    SLOW = "slow"
    """等了很久还没有消息。"""
    EXPIRED = "expired"
    """安装码过期了，也没有用过。"""
    CONNECTED = "connected"
    """安装码已经用掉，还差第一次上报。"""
    FAILED = "failed"
    """服务器报告安装失败，原因见 ``error``。"""
    STARTING = "starting"
    """已经装好，还没有正常运行。"""


class NodeStatus(StrEnum):
    """「我的服务器」里一台服务器的状态。"""

    REVOKED = "revoked"
    NOT_READY = "not_ready"
    """还没装好。"""
    STALE = "stale"
    """很久没有消息。"""
    UNHEALTHY = "unhealthy"
    HEALTHY = "healthy"


@dataclass(frozen=True, slots=True)
class WizardState:
    """当前该显示的屏与它的进展。"""

    step: WizardStep
    status: WizardStatus = WizardStatus.TODO
    error: str = ""
    """``FAILED`` 时的 ``UpdateErrorCode``；其余为空。"""
    waited_seconds: int = 0
    """第 3 屏已经等了多久。"""


def wizard_step(node: Node | None, token: NodeInstallToken | None, now: int) -> WizardState:
    """推出当前屏。

    「已报到」要求安装令牌用过、且之后收到过上报：重新接入时旧的节点令牌还在上报，不能算数。

    Args:
        node: 节点；还没有建为 None。
        token: 这个节点最近一次生成的安装令牌；没有生成过为 None。
        now: 当前时间，毫秒时间戳。
    """
    if node is None:
        return WizardState(WizardStep.NAME)
    # 吊销会删掉没用过的安装令牌，所以吊销之后还留着的「已用过」令牌属于上一次接入
    if token is None or (node.revoked_at is not None and token.used_at is not None):
        return WizardState(WizardStep.COMMAND)
    if token.used_at is None or node.last_seen_at is None or node.last_seen_at < token.used_at:
        return _waiting_state(token, now)
    if node.version and node.is_healthy:
        return WizardState(WizardStep.ACCOUNT)
    if node.last_update_result in FAILED_RESULTS:
        return WizardState(WizardStep.DOMAIN, WizardStatus.FAILED, node.last_update_error)
    return WizardState(WizardStep.DOMAIN, WizardStatus.STARTING if node.version else WizardStatus.WAITING)


def _waiting_state(token: NodeInstallToken, now: int) -> WizardState:
    if token.used_at is None and token.expires_at <= now:
        return WizardState(WizardStep.WAIT, WizardStatus.EXPIRED)
    waited = max(0, now - (token.used_at or token.gmt_create))
    if waited > WIZARD_SLOW_MINUTES * MILLIS_PER_MINUTE:
        status = WizardStatus.SLOW
    else:
        status = WizardStatus.WAITING if token.used_at is None else WizardStatus.CONNECTED
    return WizardState(WizardStep.WAIT, status, waited_seconds=waited // MILLIS_PER_SECOND)


def resolve_step(state: WizardState, requested: int | None) -> WizardStep | None:
    """用户想看某一屏时，决定能不能给看。

    只允许从第 3、4 屏退回第 2 屏重新生成安装命令；其余跳步都要带回当前屏。

    Args:
        state: 当前屏。
        requested: 网址里要求的屏；没有要求为 None。

    Returns:
        要显示的屏；返回 None 表示跳步，调用方重定向到当前屏。
    """
    if requested is None or requested == state.step:
        return state.step
    can_go_back = state.step in (WizardStep.WAIT, WizardStep.DOMAIN)
    if requested == WizardStep.COMMAND and can_go_back:
        return WizardStep.COMMAND
    return None


def node_status(node: Node, now: int) -> NodeStatus:
    """一台服务器在列表与详情页上的状态。

    Args:
        node: 节点。
        now: 当前时间，毫秒时间戳。
    """
    if node.revoked_at is not None:
        return NodeStatus.REVOKED
    if not node.version or node.last_seen_at is None:
        return NodeStatus.NOT_READY
    if now - node.last_seen_at > NODE_STALE_MINUTES * MILLIS_PER_MINUTE:
        return NodeStatus.STALE
    return NodeStatus.HEALTHY if node.is_healthy else NodeStatus.UNHEALTHY
