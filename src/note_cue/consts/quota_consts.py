"""配额相关常量：每人关注的群数上限、原始消息保留天数、可占的槽位数。

前两项配额用 0 表示「不限制」；升级后默认就是 0，管理员在「系统设置」里填了数才生效，不会一升级就删旧消息。
槽位数不允许 0，默认值随部署模式变，不在 ``DEFAULT_QUOTAS`` 里：没设过时由 ``QuotaService`` 按部署模式给出。
"""

from enum import StrEnum

from note_cue.consts.slot_consts import MAX_ACCOUNT_SLOTS


class QuotaKey(StrEnum):
    """配额的存储键：默认值存 ``app_setting``，按用户覆盖存该用户的 ``user_setting``，两处用同一个键名。

    有意不放进 ``UserSettingKey``：那里是用户自己能改的设置项，``UserSettingsService`` 只读写那些键；
    本枚举的键只由 ``QuotaAdminService`` 写。
    """

    GROUP_LIMIT = "quota_group_limit"
    RETENTION_DAYS = "quota_message_retention_days"
    SLOT_LIMIT = "quota_slot_limit"


QUOTA_UNLIMITED = 0
"""配额填 0 表示不限制。"""
QUOTA_NOT_SET = ""
"""``app_setting`` 里表示「没设过」的值：系统设置清空时存空串，不删行。"""
DEFAULT_QUOTAS: dict[QuotaKey, int] = {
    QuotaKey.GROUP_LIMIT: QUOTA_UNLIMITED,
    QuotaKey.RETENTION_DAYS: QUOTA_UNLIMITED,
}
"""管理员没保存过默认值时的取值；不含 ``SLOT_LIMIT``。"""
HOSTED_DEFAULT_SLOT_LIMIT = 1
"""托管模式下每个账号默认能占的槽位数。"""
NODE_DEFAULT_SLOT_LIMIT = MAX_ACCOUNT_SLOTS
"""节点模式下每个账号默认能占的槽位数。"""

MIN_GROUP_LIMIT = 1
MAX_GROUP_LIMIT = 1000
MIN_RETENTION_DAYS = 7
"""群分级页展示近 7 天消息量，保留天数不能比它短。"""
MAX_RETENTION_DAYS = 3650
MIN_SLOT_LIMIT = 1
QUOTA_RANGES: dict[QuotaKey, tuple[int, int]] = {
    QuotaKey.GROUP_LIMIT: (MIN_GROUP_LIMIT, MAX_GROUP_LIMIT),
    QuotaKey.RETENTION_DAYS: (MIN_RETENTION_DAYS, MAX_RETENTION_DAYS),
    QuotaKey.SLOT_LIMIT: (MIN_SLOT_LIMIT, MAX_ACCOUNT_SLOTS),
}
"""不为 0 时允许的取值范围（含两端）。"""
QUOTAS_WITHOUT_UNLIMITED = frozenset({QuotaKey.SLOT_LIMIT})
"""不允许填 0 的配额。"""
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
