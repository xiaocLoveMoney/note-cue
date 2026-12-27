"""QQ 档案与接入位置的常量（一个账号最多接三个 QQ）。规范见 ``docs/design/multi-user/CONTRACT-P2-multi-qq.md``。

两套编号不能混用：**位置**（``ordinal``，地址参数 ``slot``）释放后会再用，只用在 QQ 接入页；
**档案编号**（``seq``，地址参数 ``qq``）不复用，用在看板筛选、来源标注与导出。
"""

from enum import StrEnum

QQ_PARAM = "qq"
"""看板按 QQ 筛选的地址参数，值是 ``user_qq.seq``，可重复。"""
SLOT_PARAM = "slot"
"""QQ 接入页指定位置的地址参数，值是 ``qq_slot.ordinal``。"""

MIN_QQ_SEQ = 1
MAX_QQ_SEQ = 9999
"""地址里允许的最大档案编号；一个账号换号再多也到不了，只用来挡住异常输入。"""
MAX_QQ_FILTER_VALUES = 20
"""一次筛选最多勾选几个 QQ（含已停用的历史 QQ），去重之前计数。"""
MAX_QQ_LABEL_LENGTH = 32
"""备注名的长度上限。"""
QQ_DEFAULT_NAME = "QQ {seq}"
"""没写备注名时的显示名。"""

TOKEN_PUSH_TIMEOUT_SECONDS = 30
"""向一个槽位下发 Auth Token 的总时限。"""
TOKEN_SUBMIT_COOLDOWN_SECONDS = 10
"""同一账号两次保存 Auth Token 的最小间隔：每次都要占着槽位锁逐个下发。"""
ACCOUNT_EDIT_WINDOW_SECONDS = 600
ACCOUNT_EDIT_MAX_PER_WINDOW = 30
"""释放、改备注名、删除 Token、标记是否本人的号：同一账号在一个窗口内合计的次数上限。"""

QQ_TOKEN_ROUTE = "/qq/token"  # noqa: S105 -- 路由，不是凭据
QQ_TOKEN_CLEAR_ROUTE = "/qq/token/clear"  # noqa: S105 -- 路由，不是凭据
QQ_LABEL_ROUTE = "/qq/label"
QQ_OWNERSHIP_ROUTE = "/qq/ownership"
SLOT_RELEASE_ROUTE = "/qq/slot/release"
QQ_NOTICE_QUERY_KEY = "notice"
ACCOUNT_NOTICE_QUERY_KEY = "account_notice"
MIN_RELEASABLE_ORDINAL = 2
"""用户能主动释放的最小位置：第 1 个只能退出登录，不释放。"""


class QqAccountNotice(StrEnum):
    """账号级操作后的提示（经查询参数 ``account_notice`` 传递，取值走白名单）。"""

    TOKEN_PENDING = "token_pending"  # noqa: S105 -- 提示码
    """已保存，但还有槽位没下发成功。"""
    TOKEN_CLEARED = "token_cleared"  # noqa: S105 -- 提示码
    LABEL_SAVED = "label_saved"
    LABEL_INVALID = "label_invalid"
    DISOWNED = "disowned"
    """已标为「不再是我的号」。"""
    RECLAIMED = "reclaimed"
    """已改回本人的号。"""
    OWNERSHIP_REFUSED = "ownership_refused"
    """这个 QQ 正占着位置，不能标记。"""
    TOO_FREQUENT = "too_frequent"
    RELEASED = "released"
    RELEASE_CONFIRM_REQUIRED = "release_confirm_required"
    RELEASE_REFUSED = "release_refused"
    HOSTED_CLOSED = "hosted_closed"
    """站点没有开放托管槽位的申请。"""
    SLOT_REQUIRED = "slot_required"
    """有几个 QQ，而请求没有指明是哪一个。"""


class QqRowStatus(StrEnum):
    """QQ 列表里一个位置的状态。"""

    ONLINE = "online"
    LOGGED_IN = "logged_in"
    """QQ 已登录，接收服务还没连上。"""
    DUPLICATE = "duplicate"
    """登录的号已在自己的另一个位置登录，这里不接收消息。"""
    NEED_LOGIN = "need_login"
    NEED_TOKEN = "need_token"  # noqa: S105 -- 状态名
    CHECKING_TOKEN = "checking_token"  # noqa: S105 -- 状态名
    UNREACHABLE = "unreachable"
    EGRESS_FAULT = "egress_fault"
    PREPARING = "preparing"
    STARTING = "starting"
    SUSPENDED = "suspended"
    RECLAIMING = "reclaiming"
    MAINTENANCE = "maintenance"
    VACANT = "vacant"
