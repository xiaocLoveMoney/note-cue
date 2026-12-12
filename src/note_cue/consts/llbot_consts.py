"""LuckyLilliaBot（LLBot）WebUI 接口相关常量。

接口与鉴权方式在 linyuchen/llbot:9.0.13 与插件 @luckylillia-dev/plugin-nt-protocol 1.1.9 的源码中核对（2026-12-12）：
请求头 ``x-webui-token`` 为 WebUI 口令的 SHA-256 十六进制；拒绝时响应头 ``x-webui-auth`` 给出原因。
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
DEFAULT_LLBOT_INSTANCE = "default"
LLBOT_HTTP_TIMEOUT_SECONDS = 10.0
WEBUI_PASSWORD_BYTES = 24
MAX_AUTH_TOKEN_LENGTH = 512
MAX_QUICK_LOGIN_ACCOUNTS = 20
MAX_QRCODE_DATA_URL_LENGTH = 200_000
QRCODE_DATA_URL_PATTERN = re.compile(r"data:image/png;base64,[A-Za-z0-9+/]+={0,2}")
"""二维码图片：只接受 PNG base64 数据，字符类单一、无嵌套量词，不会回溯爆炸。"""
QQ_UIN_PATTERN = re.compile(r"[1-9][0-9]{4,11}")
QQ_STATUS_POLL_SECONDS = 3


class WebuiAuthReason(StrEnum):
    """LLBot 拒绝请求时 ``x-webui-auth`` 响应头的取值。"""

    UNSET = "unset"
    REQUIRED = "required"
    INVALID = "invalid"
    LOCKED = "locked"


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
    NEED_AUTH_TOKEN = "need_auth_token"
    CHECKING_AUTH_TOKEN = "checking_auth_token"
    NEED_SCAN = "need_scan"
    ONLINE = "online"
