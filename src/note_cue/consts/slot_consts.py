"""LLBot 槽位相关的枚举与常量（多用户第二期）。规范见 ``docs/design/multi-user/CONTRACT-P2.md``。"""

import math
from enum import StrEnum

from note_cue.consts.auth_consts import AccountReleaseReason
from note_cue.consts.time_consts import MILLIS_PER_DAY, MILLIS_PER_SECOND
from note_cue.consts.web_consts import SESSION_MAX_AGE_SECONDS


class SlotState(StrEnum):
    """槽位状态。"""

    FREE = "free"
    PROVISIONING = "provisioning"
    ASSIGNED = "assigned"
    SUSPENDED = "suspended"
    RECLAIMING = "reclaiming"
    DISABLED = "disabled"


class SlotFault(StrEnum):
    """槽位异常；非空时不参与分配，也不建运行时。"""

    MANIFEST_MISSING = "manifest_missing"
    """有占用者，但清单里没有它了。"""
    PROVISION_FAILED = "provision_failed"
    RECLAIM_FAILED = "reclaim_failed"
    EGRESS_REMOVED = "egress_removed"
    """占用者配了代理，而槽位不再带边车。"""


class SlotStep(StrEnum):
    """分配、回收、暂停流程的步骤，出错时记在 ``qq_slot.fault_step``。"""

    LOGOUT = "logout"
    DELETE_INSTANCE = "delete_instance"
    WIPE_FILES = "wipe_files"
    CREATE_INSTANCE = "create_instance"
    WAIT_READY = "wait_ready"
    VERIFY_FRESH = "verify_fresh"
    WRITE_EGRESS = "write_egress"
    EGRESS_APPLY = "egress_apply"
    CONFIGURE_ONEBOT = "configure_onebot"
    SET_PROXY = "set_proxy"
    START_INSTANCE = "start_instance"
    STOP_INSTANCE = "stop_instance"


class SlotRequestOutcome(StrEnum):
    """用户点「开通」的结果。"""

    ASSIGNED = "assigned"
    QUEUED = "queued"
    ALREADY_HAS_SLOT = "already_has_slot"


class SidecarMode(StrEnum):
    """写进 ``egress.conf`` 的出站模式。"""

    DIRECT = "direct"
    PROXY = "proxy"


class SidecarState(StrEnum):
    """边车写进 ``status.json`` 的 ``state``，与 ``deploy/proxy-slot/proxy-slot.sh`` 一一对应。"""

    STARTING = "starting"
    DIRECT = "direct"
    ACTIVE = "active"
    PROXY_UNREACHABLE = "proxy_unreachable"
    PROXY_AUTH_FAILED = "proxy_auth_failed"
    PROXY_PROTOCOL_ERROR = "proxy_protocol_error"
    PROXY_UNRESOLVABLE = "proxy_unresolvable"
    PROXY_ADDRESS_BLOCKED = "proxy_address_blocked"
    INVALID_CONFIG = "invalid_config"
    NO_CONFIG = "no_config"
    RELAY_ERROR = "relay_error"
    FIREWALL_ERROR = "firewall_error"


SlotReleaseReason = AccountReleaseReason
"""槽位被释放的原因（进审计）；与账号服务共用同一个枚举，这里保留原来的名字。"""

LEGACY_SLOT_ID = 0
"""owner 原有的 llbot：地址来自环境变量，不出现在清单里，永不回收、不参与分配。"""
LEGACY_SLOT_SERVICE = "llbot"
"""0 号槽位的 compose 服务名；清单里的槽位不得使用。"""
MAX_SLOT_ID = 999
MANIFEST_VERSION = 1
MAX_MANIFEST_BYTES = 1024 * 1024
"""清单文件读取上限；``MAX_SLOT_ID`` 个槽位约 250 KB。"""
MAX_SLOT_SERVICE_LENGTH = 64
MAX_SLOT_URL_LENGTH = 255
MAX_SLOT_PATH_LENGTH = 255
SLOT_INSTANCE_NAME = "default"

MIN_SLOT_ORDINAL = 1
MAX_ACCOUNT_SLOTS = 3
"""一个账号最多占几个槽位（位置 1 到 3）；配额 ``QuotaKey.SLOT_LIMIT`` 的上限也是它。"""
ACCOUNT_SLOT_LIMIT_CAP = 1
"""多 QQ 功能的总闸：账号槽位数的生效值不超过它。各部分都合入之后由收尾会话改成 ``MAX_ACCOUNT_SLOTS``。"""
NODE_MODE_ENV_VAR = "NODE_MODE"
NODE_SLOT_LIMIT = 3
"""节点模式（``NODE_MODE=true``）下整台服务器的槽位总数上限，不管归谁；与每个账号的上限同时生效。"""

SLOT_ONEBOT_WS_HOST = "0.0.0.0"  # noqa: S104 -- 容器内的监听地址，端口不对外发布
SLOT_ONEBOT_WS_PORT = 3001
SLOT_ONEBOT_TOKEN_BYTES = 32
"""每次分配重新生成的 OneBot token；WebUI 口令沿用 ``llbot_consts.WEBUI_PASSWORD_BYTES``。"""

SLOT_READY_TIMEOUT_SECONDS = 30
SLOT_STOP_TIMEOUT_SECONDS = 40
"""管理器 stop 最多等 25 秒，HTTP 超时要比它长。"""
EGRESS_APPLY_TIMEOUT_SECONDS = 15
"""边车每 2 秒轮询一次配置（``proxy-slot.md`` §8.3 建议 15 秒）。"""
EGRESS_STATUS_POLL_SECONDS = 1
SIDECAR_STALE_SECONDS = 60
"""``status.json`` 的 ``checked_at`` 超过这么久没更新，视为边车不在运行。"""
EGRESS_DIR_MODE = 0o700
EGRESS_CONFIG_MODE = 0o600
MAX_SIDECAR_STATUS_BYTES = 4096
MAX_EGRESS_CONFIG_BYTES = 4096
"""与边车的上限一致。"""

DEFAULT_SLOT_IDLE_DAYS = 30
DEFAULT_SLOT_RECLAIM_DAYS = 30
MAX_SLOT_DAYS = 365
SLOT_POLICY_OFF = 0
"""不活跃策略的天数填 0 表示关闭对应的一步。"""
SLOT_IDLE_SESSION_FACTOR = 2
MIN_SLOT_IDLE_DAYS = math.ceil(SLOT_IDLE_SESSION_FACTOR * SESSION_MAX_AGE_SECONDS * MILLIS_PER_SECOND / MILLIS_PER_DAY)
"""会话最长有效期的两倍：一直在用的人至少每个会话周期登录一次，不会被误判为不活跃。"""
SLOT_RECLAIM_NOTICE_DAYS = 3
"""回收前几天发通知邮件。"""

TENANT_JOB_CONCURRENCY = 4
TENANT_JOB_TIMEOUT_SECONDS = 300
"""单个用户的单个调度任务的总时限。"""
QQ_PRESENCE_MINUTES = 5
SLOT_QUEUE_MINUTES = 1
SLOT_CONVERGE_MINUTES = 1
"""多久核对一次实例该不该在运行；实例都不自动启动，容器重启后最多过这么久 QQ 才重新上线。"""
SLOT_CONVERGE_CONCURRENCY = 8
SLOT_RECONCILE_MINUTES = 10
SLOT_INACTIVITY_HOUR = 4
SLOT_REQUEST_COOLDOWN_SECONDS = 10
DEFAULT_HOSTED_SLOTS_ENABLED = False
"""没保存过时是否允许用户申请托管槽位。"""
QQ_GROUP_REFRESH_MINUTES = 60
"""长期不断线时，隔多久重新取一次群列表。"""
