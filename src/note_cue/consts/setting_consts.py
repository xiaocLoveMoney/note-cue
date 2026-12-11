"""看板可修改的运行设置（存 app_setting 表）。"""

from enum import StrEnum


class SettingKey(StrEnum):
    """设置项的键。"""

    MAIL_TO = "mail_to"
    MAIL_ENABLED = "mail_enabled"


SETTING_KEY_LENGTH = 64
MAX_EMAIL_LENGTH = 254
"""RFC 5321 规定的邮箱地址长度上限。"""
SETTING_TRUE = "1"
SETTING_FALSE = "0"
