"""「QQ 接入」页上与槽位有关的枚举与常量：没有可用向导时显示哪一块内容、操作后的提示。"""

from enum import StrEnum

SLOT_REQUEST_ROUTE = "/qq/slot/request"
SLOT_CANCEL_ROUTE = "/qq/slot/cancel"
SLOT_RESUME_ROUTE = "/qq/slot/resume"
SLOT_STATUS_ROUTE = "/qq/slot/status"
SLOT_NOTICE_QUERY_KEY = "slot_notice"
SLOT_RETRY_SECONDS = 15
"""出口边车异常、LLBot 还没准备好时，页面隔多久整页刷新一次看是否恢复。"""
PROXY_SETTINGS_PATH = "/settings?tab=network"
"""改出口代理的地方。"""


class QqSlotPanel(StrEnum):
    """``/qq`` 不显示接入向导时显示的内容（``_qq_slot.html`` 按它分支）。"""

    APPLY = "apply"
    """没有槽位也没排队：说明与「开通」。"""
    QUEUED = "queued"
    PREPARING = "preparing"
    """正在分配。"""
    STARTING = "starting"
    """槽位已分配，但接收服务还没在运行。"""
    SUSPENDED = "suspended"
    MAINTENANCE = "maintenance"
    """回收中、槽位异常，或槽位口令出了问题：用户自己处理不了。"""
    EGRESS_FAULT = "egress_fault"
    """边车停了，或边车正常而 LLBot 连不上（多半是边车重启过）。"""
    LLBOT_NOT_READY = "llbot_not_ready"
    """LLBot 有回应但接口还不可用，例如实例正在启动或已停止。"""


class QqSlotNotice(StrEnum):
    """槽位操作后的提示（经查询参数 ``slot_notice`` 传递，取值走白名单）。"""

    ASSIGNED = "assigned"
    QUEUED = "queued"
    ALREADY_HAS_SLOT = "already_has_slot"
    TOO_FREQUENT = "too_frequent"
    CANCELLED = "cancelled"
    NOT_QUEUED = "not_queued"
    RESUMED = "resumed"
    NOT_SUSPENDED = "not_suspended"
    SLOT_BUSY = "slot_busy"
    RESUME_FAILED = "resume_failed"
    RESUME_EGRESS_FAILED = "resume_egress_failed"
    """恢复失败，原因在出口配置；代理与槽位不兼容时页面另外显示具体原因。"""
    PROXY_UNSUPPORTED = "proxy_unsupported"
    """没有开通：保存的代理不能用于槽位，具体原因由页面现查。"""
    NO_RUNTIME = "no_runtime"


PROXY_NOTICES = frozenset({QqSlotNotice.PROXY_UNSUPPORTED, QqSlotNotice.RESUME_EGRESS_FAILED})
"""与出口代理有关的提示：附上具体原因与设置页入口。"""
