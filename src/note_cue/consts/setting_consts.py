"""看板可修改的运行设置（存 app_setting 表）。"""

from decimal import Decimal
from enum import StrEnum


class SettingKey(StrEnum):
    """设置项的键。"""

    MAIL_TO = "mail_to"
    MAIL_ENABLED = "mail_enabled"
    LLM_API_KEY = "llm_api_key"
    LLM_BASE_URL = "llm_base_url"
    LLM_MODEL = "llm_model"
    LLM_DAILY_BUDGET_USD = "llm_daily_budget_usd"
    SMTP_HOST = "smtp_host"
    SMTP_PORT = "smtp_port"
    SMTP_SECURITY = "smtp_security"
    SMTP_USER = "smtp_user"
    SMTP_PASSWORD = "smtp_password"  # noqa: S105 -- 设置项的键名，不是口令
    BARK_KEY = "bark_key"
    BARK_SERVER = "bark_server"
    LLBOT_WEBUI_PASSWORD = "llbot_webui_password"  # noqa: S105 -- 设置项的键名，不是口令
    MAIL_HTML_TEMPLATE = "mail_html_template"


SECRET_SETTING_KEYS = frozenset(
    {SettingKey.LLM_API_KEY, SettingKey.SMTP_PASSWORD, SettingKey.BARK_KEY, SettingKey.LLBOT_WEBUI_PASSWORD}
)
"""这些设置项加密后入库，页面上从不回显。"""


class SecretSource(StrEnum):
    """密钥类设置当前生效值的来源。"""

    DASHBOARD = "dashboard"
    ENV = "env"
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
MAX_DAILY_BUDGET_USD = Decimal("1000")
SETTING_TRUE = "1"
SETTING_FALSE = "0"

SECRET_BOX_SALT = b"note-cue/app_setting/v1"
SECRET_BOX_INFO = b"note-cue settings encryption"
FERNET_KEY_BYTES = 32
