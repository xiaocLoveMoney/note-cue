"""配额相关常量：每人关注的群数上限、原始消息保留天数。

两项配额都用 0 表示「不限制」；升级后默认就是 0，管理员在「系统设置」里填了数才生效，不会一升级就删旧消息。
"""

from enum import StrEnum


class QuotaKey(StrEnum):
    """配额的存储键：默认值存 ``app_setting``，按用户覆盖存该用户的 ``user_setting``，两处用同一个键名。

    有意不放进 ``UserSettingKey``：那里是用户自己能改的设置项，``UserSettingsService`` 只读写那些键；
    本枚举的键只由 ``QuotaAdminService`` 写。
    """

    GROUP_LIMIT = "quota_group_limit"
    RETENTION_DAYS = "quota_message_retention_days"


QUOTA_UNLIMITED = 0
"""配额填 0 表示不限制。"""
DEFAULT_QUOTAS: dict[QuotaKey, int] = {
    QuotaKey.GROUP_LIMIT: QUOTA_UNLIMITED,
    QuotaKey.RETENTION_DAYS: QUOTA_UNLIMITED,
}
"""管理员没保存过默认值时的取值。"""

MIN_GROUP_LIMIT = 1
MAX_GROUP_LIMIT = 1000
MIN_RETENTION_DAYS = 7
"""群分级页展示近 7 天消息量，保留天数不能比它短。"""
MAX_RETENTION_DAYS = 3650
QUOTA_RANGES: dict[QuotaKey, tuple[int, int]] = {
    QuotaKey.GROUP_LIMIT: (MIN_GROUP_LIMIT, MAX_GROUP_LIMIT),
    QuotaKey.RETENTION_DAYS: (MIN_RETENTION_DAYS, MAX_RETENTION_DAYS),
}
"""不为 0 时允许的取值范围（含两端）。"""
QUOTA_FIELD_LENGTH = 8
"""配额表单字段的长度上限。"""

UNKNOWN_SENT_AT = 0
"""群公告没带发布时间时 ``sent_at`` 记为 0：判断不了多旧，既不清理也不拦截。"""
RETENTION_CLEANUP_MINUTES = 60
"""清理过期原始消息的间隔。"""
RETENTION_BATCH_SIZE = 500
"""每批（一个事务）最多删除的条数，避免长时间占住 SQLite 的写锁。"""
RETENTION_MAX_BATCHES = 20
"""每个用户单次最多删除的批数；没删完的留给下一次。"""
RETENTION_BATCH_PAUSE_SECONDS = 0.05
"""两批之间让出的时间，给实时消息落库留出写锁。"""
