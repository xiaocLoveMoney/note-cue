"""更新程序的常量与枚举。取值要与管理后台、事务前台一致的，各自定义一份，由测试核对。"""

from enum import Enum


class UpdatePolicy(str, Enum):
    """更新方式。"""

    AUTO = "auto"
    MANUAL = "manual"


class UpdateResult(str, Enum):
    """一次更新的结果。"""

    SUCCEEDED = "succeeded"
    FAILED = "failed"
    """没改动任何东西就停下了；唯一的例外是 ``restore_failed``，表示改动后没能恢复。"""
    ROLLED_BACK = "rolled_back"
    """改动之后失败，已自动恢复。"""


class UpdateErrorCode(str, Enum):
    """更新失败的原因。"""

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


class Operation(str, Enum):
    """会改动正在运行的版本的操作。"""

    UPDATE = "update"
    ROLLBACK = "rollback"


class PendingStep(str, Enum):
    """进行中的操作走到了哪一步，决定被中断后怎样恢复。"""

    PREPARE = "prepare"
    """下载与核对，还没有改动正在运行的版本。"""
    DEPLOY = "deploy"
    """部署脚本已经或即将开始运行。"""
    REPLACE_SELF = "replace_self"
    """新版本已上线，只差替换更新程序自己。"""


class RunningStep(str, Enum):
    """显示在「系统更新」页上的步骤，取值与 ``deploy.sh`` 写的步骤文件一致。"""

    NONE = ""
    DOWNLOAD = "download"
    BACKUP = "backup"
    MIGRATE = "migrate"
    START = "start"
    HEALTH = "health"


class HubStatus(str, Enum):
    """最近一次联系管理后台的结果。"""

    NEVER = ""
    OK = "ok"
    UNAVAILABLE = "unavailable"
    REJECTED = "rejected"


class NoticeCode(str, Enum):
    """「系统更新」页上的提示。"""

    WITHHELD = "withheld"
    RELEASE_UNREACHABLE = "release_unreachable"
    HUB_REJECTED = "hub_rejected"


class RequestAction(str, Enum):
    """事务前台能请求的动作，只有这三种。"""

    CHECK = "check"
    APPROVE = "approve"
    SET_POLICY = "set_policy"


PROGRAM_NAME = "note-cue-node"

# ---------- 退出码 ----------
EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 64
EXIT_BUSY = 75

# ---------- 周期与上限 ----------
CHECK_INTERVAL_MINUTES = 10
CHECK_JITTER_MINUTES = 3
"""这两项写在 systemd 单元里，由测试核对一致。"""
LATEST_CHECK_HOURS = 24
LATEST_RETRY_HOURS = 1
"""查发布页失败后，隔这么久再试。"""
FORCED_CHECK_MINUTES = 5
"""页面请求「立即检查」时，距上次查发布页至少隔这么久。页面自己限制次数，但容器能绕过它直接写请求文件。"""
WITHHELD_NOTICE_DAYS = 14
HISTORY_KEEP = 20
MIN_FREE_DISK_GB = 10
BYTES_PER_GB = 1024**3
NODE_SLOT_LIMIT = 3
STATUS_STALE_MINUTES = 60
LOCK_WAIT_SECONDS = 20
"""拿不到锁时先等一会儿再退出。手动执行命令时常常碰上定时检查，它几秒就做完；``run`` 立即退出的话，
请求文件还在，systemd 的路径单元会马上再次触发，几次之后就因触发过于频繁被停用。"""
LOCK_POLL_SECONDS = 0.5

MILLIS_PER_SECOND = 1000
MILLIS_PER_MINUTE = 60_000
MILLIS_PER_HOUR = 3_600_000
MILLIS_PER_DAY = 86_400_000

# ---------- 文件 ----------
DEPLOY_DIR_VARIABLE = "NOTE_CUE_DEPLOY_DIR"
DEFAULT_DEPLOY_DIR = "/opt/note-cue"
CONFIG_DIR = "/etc/note-cue-node"
STATE_DIR = "/var/lib/note-cue-node"
LOG_DIR = "/var/log/note-cue-node"
PROGRAM_PATH = "/usr/local/sbin/note-cue-node"

STATE_FORMAT = 1
MAX_STATE_BYTES = 256 * 1024
MAX_CONFIG_BYTES = 8 * 1024
MAX_STATUS_BYTES = 64 * 1024
MAX_REQUEST_BYTES = 1024
MAX_RESULT_BYTES = 1024
MAX_ALLOWED_SIGNERS_BYTES = 16 * 1024
MAX_PROGRAM_BYTES = 8 * 1024 * 1024
MAX_ENV_FILE_BYTES = 256 * 1024
FILE_PROTOCOL = 1

PRIVATE_FILE_MODE = 0o600
PUBLIC_FILE_MODE = 0o644
PROGRAM_MODE = 0o755
PRIVATE_DIR_MODE = 0o700
PUBLIC_DIR_MODE = 0o755

MAX_LOG_BYTES = 1024 * 1024
LOG_BACKUPS = 3
DEPLOY_LOG_KEEP = 20

# ---------- 发布页与管理后台 ----------
DEFAULT_RELEASE_BASE_URL = "https://github.com/xiaocLoveMoney/note-cue/releases"
DEFAULT_IMAGE_PREFIX = "ghcr.io/xiaoclovemoney"
MANIFEST_FILE_NAME = "manifest.json"
SIGNATURE_FILE_NAME = "manifest.json.sig"
HUB_PROTOCOL = 1
HUB_REGISTER_PATH = "/api/node/register"
HUB_HEARTBEAT_PATH = "/api/node/heartbeat"
HUB_HEALTH_PATH = "/healthz"
HUB_TIMEOUT_SECONDS = 20
MAX_HUB_RESPONSE_BYTES = 16 * 1024
MAX_URL_LENGTH = 512
MAX_REPORTED_SLOTS = 999
SITE_HEALTH_PATH = "/healthz"

# ---------- 外部命令 ----------
BASH_PATH = "/bin/bash"
SYSTEMCTL_PATH = "/usr/bin/systemctl"
SAFE_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
TIMER_UNIT = "note-cue-node.timer"
WATCHDOG_TIMER_UNIT = "note-cue-slot-watchdog.timer"
REQUEST_PATH_UNIT = "note-cue-node.path"

COMMAND_TIMEOUT_SECONDS = 60
MAX_COMMAND_OUTPUT_BYTES = 64 * 1024
RESTART_TIMEOUT_SECONDS = 300
SELF_TEST_TIMEOUT_SECONDS = 30
DEPLOY_TIMEOUT_SECONDS = 2 * 3600
DEPLOY_STOP_GRACE_SECONDS = 15 * 60
"""部署超时后先请它停下；它要用这段时间恢复旧版本。"""
DEPLOY_POLL_SECONDS = 1.0
HEALTH_WAIT_SECONDS = 90
HEALTH_POLL_SECONDS = 3.0

# ---------- 安装向导 ----------
SETUP_CODE_BYTES = 24
DNS_POLL_SECONDS = 10.0
DNS_WAIT_SECONDS = 30 * 60
SITE_WAIT_SECONDS = 120
SITE_POLL_SECONDS = 5.0
