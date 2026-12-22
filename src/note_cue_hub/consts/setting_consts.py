"""管理后台自己的系统设置键（``app_setting`` 表）。SMTP 与注册开关沿用 ``SystemSettingKey``。"""

from enum import StrEnum


class HubSettingKey(StrEnum):
    """管理后台的系统设置项，修改需要 ``release.manage``。"""

    IS_ROLLOUT_ENABLED = "is_rollout_enabled"
    """新版本自动开始灰度；关闭时由 owner 逐个版本放行。"""
    CANARY_HOURS = "canary_hours"
    """灰度观察的小时数。"""


DEFAULT_ROLLOUT_ENABLED = False
DEFAULT_CANARY_HOURS = 24
MIN_CANARY_HOURS = 1
MAX_CANARY_HOURS = 336
