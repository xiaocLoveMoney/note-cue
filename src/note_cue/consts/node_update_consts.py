"""节点模式的首次建管理员（``/setup``）与「系统更新」页的常量。

与更新程序共用的取值按 ``CONTRACT-P4.md``「节点本机文件」各自定义一份，不 import ``note_cue_node``（硬约束 38）。
"""

import re
from enum import StrEnum
from pathlib import Path

DEFAULT_NODE_STATUS_DIR = Path("/app/node/public")
DEFAULT_NODE_REQUEST_DIR = Path("/app/node/requests")
STATUS_FILE_NAME = "status.json"
REQUEST_FILE_NAME = "request.json"
REQUEST_TEMP_PREFIX = ".request-"
FILE_PROTOCOL = 1
MAX_STATUS_BYTES = 64 * 1024

# ---------- 首次建管理员 ----------
SETUP_CODE_HASH_ENV_VAR = "SETUP_CODE_HASH"
SETUP_CODE_HASH_PATTERN = re.compile(r"[0-9a-f]{64}")
"""开通码的 SHA-256，小写十六进制，用 ``fullmatch``。"""
MAX_SETUP_CODE_LENGTH = 128
"""开通码表单字段的粗上限；更新程序生成的远短于此。"""
SETUP_CODE_MAX_FAILURES = 5
SETUP_CODE_LOCK_MINUTES = 15

# ---------- 状态文件 ----------
VERSION_REGEX = r"^v(0|[1-9][0-9]{0,3})\.(0|[1-9][0-9]{0,3})\.(0|[1-9][0-9]{0,3})$"
OPTIONAL_VERSION_REGEX = r"^$|" + VERSION_REGEX
MAX_SEQUENCE = 10**6
MAX_NOTES_LENGTH = 2000
MAX_HISTORY_ENTRIES = 20
MAX_NOTICE_ENTRIES = 10
MAX_NOTICE_DAYS = 10**6
MAX_TIMESTAMP_MILLIS = 253_402_300_799_999
"""公元 9999 年末。"""
STATUS_STALE_MINUTES = 60
"""状态文件这么久没更新，就提示「更新程序没有在运行」。"""

# ---------- 请求文件 ----------
PENDING_REQUEST_MINUTES = 15
"""上一个请求还没被取走时，这么久之内不允许覆盖它；再久就当更新程序没在处理。"""
UPDATE_REQUEST_MAX_PER_HOUR = 30
"""「立即检查」「同意更新」「改更新方式」合计，每个账号每小时的上限。"""


class UpdatePolicy(StrEnum):
    """更新方式。"""

    AUTO = "auto"
    MANUAL = "manual"


class RequestAction(StrEnum):
    """前台能向更新程序提的三种请求（硬约束 48）。"""

    CHECK = "check"
    APPROVE = "approve"
    SET_POLICY = "set_policy"


class RunningStep(StrEnum):
    """正在进行的更新走到哪一步；空串表示没有在更新。"""

    NONE = ""
    DOWNLOAD = "download"
    BACKUP = "backup"
    MIGRATE = "migrate"
    START = "start"
    HEALTH = "health"


class UpdateOperation(StrEnum):
    """更新记录的种类。"""

    UPDATE = "update"
    ROLLBACK = "rollback"


class UpdateResult(StrEnum):
    """一次更新的结果。"""

    SUCCEEDED = "succeeded"
    FAILED = "failed"
    ROLLED_BACK = "rolled_back"


class UpdateErrorCode(StrEnum):
    """更新失败的原因；没有错误时是空串。"""

    NONE = ""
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


class NoticeCode(StrEnum):
    """更新程序给出的提示。"""

    WITHHELD = "withheld"
    """有新版本已发布多天，管理后台一直没有推荐。"""
    RELEASE_UNREACHABLE = "release_unreachable"
    """多天查不到新版本。"""
    HUB_REJECTED = "hub_rejected"
    """管理后台不再认识这台服务器。"""
