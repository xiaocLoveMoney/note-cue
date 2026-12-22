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

# ---------- 灰度与同步 ----------
ROLLOUT_ABSENT_HOURS = 24
"""这么久没有消息的服务器，不再等它的更新结果。取得比 ``NODE_STALE_MINUTES`` 长，管理后台短暂停机后不会误判。"""
MANIFEST_FILE_NAME = "manifest.json"
MANIFEST_SIGNATURE_FILE_NAME = "manifest.json.sig"
LATEST_DOWNLOAD_PATH = "latest/download"
"""发布页上最新版本文件的路径，拼在 ``RELEASE_BASE_URL`` 后面。"""


class RejectReason(StrEnum):
    """没有接受某个发布清单的原因。"""

    SIGNATURE_INVALID = "signature_invalid"
    SIGNATURE_TOOL = "signature_tool"
    """验签工具不可用，没有得出结论；同样不接受。"""
    MANIFEST_INVALID = "manifest_invalid"
    CONFLICT = "conflict"
    """序号或版本号与已有版本相同，内容却不同。"""
    OTHER = "other"


class SyncOutcome(StrEnum):
    """最近一次同步发布页的结果。"""

    DISCOVERED = "discovered"
    UNCHANGED = "unchanged"
    REJECTED = "rejected"
    UNREACHABLE = "unreachable"
    NOT_CONFIGURED = "not_configured"
    """验签公钥还没有放好，没有去取发布页。"""
