"""LuckyLilliaBot（LLBot）WebUI 接口相关常量。

接口与鉴权方式在 linyuchen/llbot:9.0.13 与插件 @luckylillia-dev/plugin-nt-protocol 1.1.9 的源码中核对（2026-12-12）：
请求头 ``x-webui-token`` 为 WebUI 口令的 SHA-256 十六进制；拒绝时响应头 ``x-webui-auth`` 给出原因。

鉴权细节（2026-12-18 对照 9.0.13 的 llbot-manager.js ``GatewayAuth.check`` 与 llbot-core.js 实例级实现）：
口令存在 LLBot 数据目录的 ``webui_token.txt``，文件 mtime 变化时重读；没带口令（required）不计错误；
口令错（wrong）连续 4 次锁定 1 小时，不分来源地址，计数只在 LLBot 进程内存里；口令对时清零。
"""

import re
from enum import StrEnum

WEBUI_TOKEN_HEADER = "x-webui-token"
WEBUI_AUTH_REASON_HEADER = "x-webui-auth"
SET_PASSWORD_PATH = "/api/set-token"
INSTANCE_API_PREFIX = "/i/{instance}/api"
AUTH_TOKEN_STATUS_PATH = "/auth-token/status"
AUTH_TOKEN_PATH = "/auth-token"
LOGIN_INFO_PATH = "/login-info"
LOGIN_QRCODE_PATH = "/login-qrcode"
QUICK_LOGIN_LIST_PATH = "/quick-login-list"
QUICK_LOGIN_PATH = "/quick-login"
LOGOUT_PATH = "/logout"
QRCODE_REFRESH_PARAM = "refresh"
QRCODE_REFRESH_ON = "1"

DEFAULT_LLBOT_WEBUI_URL = "http://127.0.0.1:3080"
DEFAULT_LLBOT_WEBUI_PASSWORD_FILE = "data/llbot/webui_token.txt"
"""LLBot 的口令文件。compose 里 app 工作目录是 /app、./data 挂在 /app/data、LLBot 数据在 ./data/llbot，
所以这个相对路径在容器里和本机直接运行时指向同一个文件。"""
MAX_WEBUI_PASSWORD_FILE_BYTES = 4096
"""口令文件读取上限；超过按「没有」处理。"""
LOCK_REMAINING_MINUTES_FIELD = "remainingMinutes"
MIN_LOCK_MINUTES = 1
MAX_LOCK_MINUTES = 60
"""LLBot 锁定时长是 1 小时；响应体里的剩余分钟数不合法时按这个上限处理。"""
WEBUI_PASSWORD_FINGERPRINT_CONTEXT = b"note-cue/llbot-rejected-webui-password/v1"
"""被拒口令指纹（HMAC）的域分隔前缀。"""
DEFAULT_LLBOT_INSTANCE = "default"
WEBUI_PASSWORD_FILE_NAME = "webui_token.txt"
"""LLBot 数据目录里的口令文件名。"""
LLBOT_INSTANCE_NAME_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
"""实例名必须整串匹配，用 ``fullmatch``；与 LLBot 9.0.13 ``common/instanceName.ts`` 的规则相同。"""
MANAGER_INSTANCES_PATH = "/api/manager/instances"
MANAGER_INSTANCE_PATH = "/api/manager/instances/{name}"
MANAGER_START_PATH = "/api/manager/instances/{name}/start"
MANAGER_STOP_PATH = "/api/manager/instances/{name}/stop"
MANAGER_RESTART_PATH = "/api/manager/instances/{name}/restart"
MANAGER_LOGS_PATH = "/api/manager/instances/{name}/logs"
PLUGIN_NOT_READY_MESSAGE = "接口不存在，或者提供它的插件未启用 / 尚未就绪"
"""插件还没加载完时网关回 404 的提示；LLBot 没有给错误码，只能按这段文本识别。"""
INSTANCE_READY_POLL_SECONDS = 0.5
LLBOT_HTTP_TIMEOUT_SECONDS = 10.0
WEBUI_PASSWORD_BYTES = 24
MAX_AUTH_TOKEN_LENGTH = 512
MAX_QUICK_LOGIN_ACCOUNTS = 20
MAX_QRCODE_DATA_URL_LENGTH = 200_000
QRCODE_DATA_URL_PATTERN = re.compile(r"data:image/png;base64,[A-Za-z0-9+/]+={0,2}")
"""二维码图片：只接受 PNG base64 数据，字符类单一、无嵌套量词，不会回溯爆炸。"""
QQ_UIN_PATTERN = re.compile(r"[1-9][0-9]{4,11}")
QQ_STATUS_POLL_SECONDS = 3


class LlbotInstancePhase(StrEnum):
    """LLBot 实例的运行阶段；``running`` 只表示实例的 WebUI 就绪，不代表插件已加载或 QQ 在线。"""

    STOPPED = "stopped"
    STARTING = "starting"
    RUNNING = "running"
    STOPPING = "stopping"
    FAILED = "failed"


class WebuiAuthReason(StrEnum):
    """LLBot 拒绝请求时 ``x-webui-auth`` 响应头的取值。"""

    UNSET = "unset"
    """LLBot 还没有设置口令（401）。"""
    REQUIRED = "required"
    """请求没带口令（403，不计入错误次数）。"""
    WRONG = "wrong"
    """口令错误（403，计入错误次数，连续 4 次锁定）。"""
    LOCKED = "locked"
    """锁定中（403，响应体带 ``remainingMinutes``）。"""


class WebuiPasswordSource(StrEnum):
    """note-cue 发给 LLBot 的管理口令来自哪里（取值带前缀，避免与其他枚举在显示名表里重名）。"""

    DASHBOARD = "llbot_password_dashboard"
    """用户在看板上填写，加密存库。"""
    GENERATED = "llbot_password_generated"
    """LLBot 未设置口令时 note-cue 生成并设置，加密存库。"""
    FILE = "llbot_password_file"
    """自动读取 LLBot 的口令文件。"""
    UNSET = "llbot_password_unset"


class WebuiPasswordSlot(StrEnum):
    """口令的两个来源位置；被拒口令的指纹按位置分别记录，位置里的口令变了才会再试。"""

    STORED = "stored"
    FILE = "file"


class AuthTokenValidation(StrEnum):
    """LLBot 对 Auth Token 的校验状态。"""

    IDLE = "idle"
    VALIDATING = "validating"
    VALID = "valid"
    INVALID = "invalid"
    ERROR = "error"


class QqLoginStage(StrEnum):
    """QQ 接入页展示的阶段，决定页面上出现哪些操作。"""

    UNREACHABLE = "unreachable"
    WEBUI_PASSWORD_REJECTED = "webui_password_rejected"
    WEBUI_PASSWORD_REQUIRED = "webui_password_required"
    WEBUI_LOCKED = "webui_locked"
    NEED_AUTH_TOKEN = "need_auth_token"
    CHECKING_AUTH_TOKEN = "checking_auth_token"
    NEED_SCAN = "need_scan"
    ONLINE = "online"
