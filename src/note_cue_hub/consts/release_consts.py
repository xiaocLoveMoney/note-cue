"""版本发布与灰度相关的常量与枚举。"""

from enum import StrEnum


class ReleaseState(StrEnum):
    """一个版本在管理后台里的状态。"""

    AVAILABLE = "available"
    """已发现并验过签名，还没开始推荐。"""
    CANARY = "canary"
    """只推荐给初始 owner 的服务器。"""
    ROLLING = "rolling"
    """逐步推荐给其他自动更新的服务器。"""
    PAUSED = "paused"
    COMPLETED = "completed"
    WITHDRAWN = "withdrawn"
    SUPERSEDED = "superseded"
    """被更新的版本取代。"""


class PauseReason(StrEnum):
    """暂停推荐的原因。"""

    MANUAL = "manual"
    CANARY_FAILED = "canary_failed"
    ROLLOUT_FAILED = "rollout_failed"


RELEASE_SYNC_MINUTES = 30
ROLLOUT_TICK_MINUTES = 1
ROLLOUT_CONCURRENCY = 3
ROLLOUT_MAX_FAILED_USERS = 3
OFFER_TIMEOUT_MINUTES = 120

# ---------- 列宽 ----------
RELEASE_VERSION_LENGTH = 32
RELEASE_STATE_LENGTH = 16
PAUSE_REASON_LENGTH = 32
SHA256_HEX_LENGTH = 64
