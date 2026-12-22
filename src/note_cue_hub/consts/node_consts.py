"""服务器节点相关的常量与枚举。"""

from enum import StrEnum


class UpdatePolicy(StrEnum):
    """节点的更新方式，在节点本机选择，管理后台只显示。"""

    AUTO = "auto"
    MANUAL = "manual"


class UpdateResult(StrEnum):
    """节点最近一次更新的结果。"""

    SUCCEEDED = "succeeded"
    FAILED = "failed"
    """没改动任何东西就停下了。"""
    ROLLED_BACK = "rolled_back"
    """改动之后失败，已自动恢复。"""


class UpdateErrorCode(StrEnum):
    """节点上报的更新错误。只收错误码，不收文字。"""

    SIGNATURE_INVALID = "signature_invalid"
    MANIFEST_INVALID = "manifest_invalid"
    BUNDLE_INVALID = "bundle_invalid"
    DOWNGRADE_REFUSED = "downgrade_refused"
    VERSION_TOO_OLD = "version_too_old"
    ARCH_UNSUPPORTED = "arch_unsupported"
    DOWNLOAD_FAILED = "download_failed"
    PULL_FAILED = "pull_failed"
    DISK_FULL = "disk_full"
    BACKUP_FAILED = "backup_failed"
    MIGRATE_FAILED = "migrate_failed"
    START_FAILED = "start_failed"
    HEALTH_FAILED = "health_failed"
    RESTORE_FAILED = "restore_failed"
    INTERRUPTED = "interrupted"
    INTERNAL = "internal"


MAX_NODES_PER_USER = 3
MAX_NODE_NAME_LENGTH = 32
NODE_TOKEN_BYTES = 32
"""安装令牌与节点令牌明文的随机字节数。"""
INSTALL_TOKEN_TTL_MINUTES = 30
INSTALL_COMMAND_MAX_PER_HOUR = 10
"""生成安装命令：每个用户每小时的上限。"""
REGISTER_MAX_PER_HOUR = 20
"""节点登记：每个来源每小时的上限。"""
HEARTBEAT_MAX_PER_HOUR = 30
"""上报状态：每个令牌每小时的上限；正常约 6 次。"""
INVALID_TOKEN_MAX_PER_HOUR = 60
"""拿无效令牌来试：每个来源每小时的上限。"""
NODE_REQUEST_MAX_BYTES = 4096
NODE_STALE_MINUTES = 60
"""超过这么久没有消息，页面显示「很久没有消息」。"""

# ---------- 列宽 ----------
NODE_PUBLIC_ID_BYTES = 16
NODE_PUBLIC_ID_LENGTH = NODE_PUBLIC_ID_BYTES * 2
"""``secrets.token_hex`` 每个字节输出两个字符。"""
NODE_ARCH_LENGTH = 16
UPDATE_POLICY_LENGTH = 16
UPDATE_RESULT_LENGTH = 16
UPDATE_ERROR_LENGTH = 32
