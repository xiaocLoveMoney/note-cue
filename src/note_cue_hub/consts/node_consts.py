"""服务器节点相关的常量与枚举。"""

from enum import StrEnum

from note_cue.consts.time_consts import MILLIS_PER_MINUTE


class NodeStatus(StrEnum):
    """一台服务器的状态；文案与语气在 ``nodes/_nodes.html``，判断在 ``service/node_state.py``。"""

    REVOKED = "revoked"
    NOT_READY = "not_ready"
    """还没装好。"""
    STALE = "stale"
    """很久没有消息。"""
    UNHEALTHY = "unhealthy"
    HEALTHY = "healthy"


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


FAILURE_RESULTS = frozenset({UpdateResult.FAILED, UpdateResult.ROLLED_BACK})
"""算作更新失败的结果。"""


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


class NodeArch(StrEnum):
    """服务器的 CPU 架构，取值与发布清单一致。"""

    AMD64 = "amd64"
    ARM64 = "arm64"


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
HEARTBEAT_MAX_PER_SOURCE_PER_HOUR = 3600
"""上报状态：每个来源每小时的总上限，不分令牌对不对，在查库之前就挡下。

同一出口地址后面可能有几十台正常的服务器，每台每小时约 6 次，离这个数很远；它只用来挡住不停查库的来源。
"""
NODE_REQUEST_MAX_BYTES = 4096
NODE_STALE_MINUTES = 60
"""超过这么久没有消息，页面显示「很久没有消息」。"""
NODE_STALE_MILLIS = NODE_STALE_MINUTES * MILLIS_PER_MINUTE

MAX_VERSION_OPTIONS = 50
"""服务器列表的版本下拉最多列出几个；版本号由服务器上报，不能让它无限变长。"""

# ---------- 列宽 ----------
NODE_PUBLIC_ID_BYTES = 16
NODE_PUBLIC_ID_LENGTH = NODE_PUBLIC_ID_BYTES * 2
"""``secrets.token_hex`` 每个字节输出两个字符。"""
NODE_ARCH_LENGTH = 16
UPDATE_POLICY_LENGTH = 16
UPDATE_RESULT_LENGTH = 16
UPDATE_ERROR_LENGTH = 32

# ---------- 节点接口 ----------
NODE_API_PROTOCOL = 1
"""上报与响应里 ``protocol`` 的固定值。"""
NODE_TOKEN_REGEX = r"[A-Za-z0-9_-]{43}"  # noqa: S105 -- 格式，不是令牌
"""安装令牌与节点令牌明文的格式，即 ``secrets.token_urlsafe(NODE_TOKEN_BYTES)`` 的输出。"""
MAX_REPORTED_SLOTS = 999

# ---------- 接入向导与「我的服务器」 ----------
NODE_PUBLIC_ID_REGEX = rf"[0-9a-f]{{{NODE_PUBLIC_ID_LENGTH}}}"
MAX_NODE_NAME_INPUT_LENGTH = 200
"""名字输入框提交内容的硬上限；超过 ``MAX_NODE_NAME_LENGTH`` 但没到这里的，给一句友好的提示。"""
WIZARD_POLL_SECONDS = 3
WIZARD_SLOW_MINUTES = 5
"""等服务器报到超过这么久，提示去看终端。"""
