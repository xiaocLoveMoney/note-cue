"""看板可修改的运行设置：个人设置存 ``user_setting`` 表，系统设置存 ``app_setting`` 表。"""

from decimal import Decimal
from enum import StrEnum


class UserSettingKey(StrEnum):
    """个人设置项的键（``user_setting`` 表，按用户隔离）。"""

    MAIL_TO = "mail_to"
    MAIL_ENABLED = "mail_enabled"
    LLM_KEY = "llm_api_key"
    """模型 API Key，密文。"""
    LLM_BASE_URL = "llm_base_url"
    LLM_MODEL = "llm_model"
    LLM_DAILY_BUDGET_USD = "llm_daily_budget_usd"
    SMTP_HOST = "smtp_host"
    SMTP_PORT = "smtp_port"
    SMTP_SECURITY = "smtp_security"
    SMTP_USER = "smtp_user"
    SMTP_AUTH_CODE = "smtp_password"
    """个人 SMTP 口令（授权码），密文。"""
    BARK_KEY = "bark_key"
    BARK_SERVER = "bark_server"
    MAIL_HTML_TEMPLATE = "mail_html_template"
    UI_LAYOUT = "ui_layout"
    UI_DEFAULT_HOME = "ui_default_home"
    CALENDAR_SHOW_IGNORED = "calendar_show_ignored"
    PROXY_URL = "proxy_url"
    """出口代理的完整地址（可能带账号口令），密文。"""


class SystemSettingKey(StrEnum):
    """系统设置项的键（``app_setting`` 表，全站共用）。"""

    SYSTEM_SMTP_HOST = "system_smtp_host"
    SYSTEM_SMTP_PORT = "system_smtp_port"
    SYSTEM_SMTP_SECURITY = "system_smtp_security"
    SYSTEM_SMTP_USER = "system_smtp_user"
    SYSTEM_SMTP_AUTH_CODE = "system_smtp_password"
    """系统 SMTP 口令（授权码），密文。"""
    SYSTEM_MAIL_FROM_NAME = "system_mail_from_name"
    REGISTRATION_OPEN = "registration_open"
    INITIAL_OWNER_ID = "initial_owner_id"
    """初始 owner（部署者本人）的用户 id：首次启动时写入、之后不变。环境变量里的个人项、``CALENDAR_TOKEN``、
    第一期的 QQ 接入都只归这个账号，不跟着 owner 角色转让；该账号删除后这些默认值不再给任何人。"""
    LEGACY_CALENDAR_TOKEN = "calendar_token"
    """单用户版在看板上生成的日历订阅 token（全局密钥加密的密文；空串表示关闭了订阅）。启动时把它的摘要转给
    初始 owner 后改存空串：只要这一行在，``CALENDAR_TOKEN`` 环境变量就不再导入，已作废的旧地址不会复活。"""
    LLBOT_WEBUI_PASSWORD_ENC = "llbot_webui_password"
    """LLBot 管理口令，密文。"""
    LLBOT_WEBUI_PASSWORD_ORIGIN = "llbot_webui_password_origin"
    """库里口令的来历：看板填写或 note-cue 生成。"""
    LLBOT_REJECTED_STORED_FINGERPRINT = "llbot_rejected_stored_fingerprint"
    """库里口令被 LLBot 判错后的指纹（以会话密钥为键的 HMAC），不是口令摘要。"""
    LLBOT_REJECTED_FILE_FINGERPRINT = "llbot_rejected_file_fingerprint"
    """口令文件里的口令被 LLBot 判错后的指纹。"""


USER_SECRET_SETTING_KEYS = frozenset(
    {UserSettingKey.LLM_KEY, UserSettingKey.SMTP_AUTH_CODE, UserSettingKey.BARK_KEY, UserSettingKey.PROXY_URL}
)
"""这些个人设置项用 ``SecretBox.for_user`` 加密后入库，页面上从不回显。"""
SYSTEM_SECRET_SETTING_KEYS = frozenset(
    {SystemSettingKey.SYSTEM_SMTP_AUTH_CODE, SystemSettingKey.LLBOT_WEBUI_PASSWORD_ENC}
)
"""这些系统设置项用全局 ``SecretBox`` 加密后入库。"""
UI_SETTING_KEYS = frozenset(
    {UserSettingKey.UI_LAYOUT, UserSettingKey.UI_DEFAULT_HOME, UserSettingKey.CALENDAR_SHOW_IGNORED}
)
"""读外观偏好只需要这几项，不必把邮件模板和密文一起读出来。"""
LLM_SETTING_KEYS = frozenset(
    {
        UserSettingKey.LLM_KEY,
        UserSettingKey.LLM_BASE_URL,
        UserSettingKey.LLM_MODEL,
        UserSettingKey.LLM_DAILY_BUDGET_USD,
    }
)
SMTP_SETTING_KEYS = frozenset(
    {
        UserSettingKey.SMTP_HOST,
        UserSettingKey.SMTP_PORT,
        UserSettingKey.SMTP_SECURITY,
        UserSettingKey.SMTP_USER,
        UserSettingKey.SMTP_AUTH_CODE,
    }
)
BARK_SETTING_KEYS = frozenset({UserSettingKey.BARK_KEY, UserSettingKey.BARK_SERVER})
MAIL_SETTING_KEYS = frozenset({UserSettingKey.MAIL_TO, UserSettingKey.MAIL_ENABLED})
SYSTEM_SMTP_SETTING_KEYS = frozenset(
    {
        SystemSettingKey.SYSTEM_SMTP_HOST,
        SystemSettingKey.SYSTEM_SMTP_PORT,
        SystemSettingKey.SYSTEM_SMTP_SECURITY,
        SystemSettingKey.SYSTEM_SMTP_USER,
        SystemSettingKey.SYSTEM_SMTP_AUTH_CODE,
        SystemSettingKey.SYSTEM_MAIL_FROM_NAME,
    }
)
LLBOT_SETTING_KEYS = frozenset(
    {
        SystemSettingKey.LLBOT_WEBUI_PASSWORD_ENC,
        SystemSettingKey.LLBOT_WEBUI_PASSWORD_ORIGIN,
        SystemSettingKey.LLBOT_REJECTED_STORED_FINGERPRINT,
        SystemSettingKey.LLBOT_REJECTED_FILE_FINGERPRINT,
    }
)
"""LLBot 管理口令相关的系统设置项；设置页不读、不展示。"""


class SecretSource(StrEnum):
    """密钥类设置当前生效值的来源。"""

    DASHBOARD = "dashboard"
    ENV = "env"
    """来自环境变量：个人设置只对 owner 生效。"""
    UNSET = "unset"
    UNREADABLE = "unreadable"
    """库里有值但解不开（通常是 SESSION_SECRET 换过），按未设置处理。"""


SETTING_KEY_LENGTH = 64
MAX_EMAIL_LENGTH = 254
"""RFC 5321 规定的邮箱地址长度上限。"""
MAX_MAIL_TEMPLATE_LENGTH = 65536
MAX_URL_LENGTH = 200
MAX_HOSTNAME_LENGTH = 253
MAX_MODEL_NAME_LENGTH = 64
MAX_SECRET_LENGTH = 512
MAX_PROXY_URL_LENGTH = 512
MAX_MAIL_FROM_NAME_LENGTH = 64
MAX_DAILY_BUDGET_USD = Decimal("1000")
SETTING_TRUE = "1"
SETTING_FALSE = "0"

MAX_PROFILE_ENTRIES = 50
"""画像每个字段（身份、角色、兴趣……）最多的条数。"""
MAX_PROFILE_ENTRY_LENGTH = 100
"""画像单项的最大长度。"""

SECRET_BOX_SALT = b"note-cue/app_setting/v1"
SECRET_BOX_INFO = b"note-cue settings encryption"
USER_SECRET_BOX_INFO_PREFIX = b"note-cue user settings encryption/"
"""按用户派生密钥时 HKDF 的 info 前缀，后接十进制用户 id。"""
FERNET_KEY_BYTES = 32
