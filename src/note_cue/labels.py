"""枚举值的中文显示名，看板与邮件正文共用。"""

from note_cue.consts.group_consts import GroupTier
from note_cue.consts.item_consts import FeedbackVerdict, ItemCategory, ItemStatus, Urgency
from note_cue.consts.notify_consts import NotifyKind, NotifyResult, SmtpSecurity
from note_cue.consts.setting_consts import SecretSource
from note_cue.consts.web_consts import ItemSortField

LABELS: dict[str, str] = {
    ItemStatus.PENDING: "待确认",
    ItemStatus.CONFIRMED: "已确认",
    ItemStatus.IGNORED: "已忽略",
    ItemStatus.EXPIRED: "已过期",
    Urgency.IMMEDIATE: "即时",
    Urgency.DIGEST: "摘要",
    Urgency.BOARD_ONLY: "仅看板",
    ItemCategory.MEETING: "会议",
    ItemCategory.DEADLINE: "截止",
    ItemCategory.EXAM: "考试",
    ItemCategory.ACTIVITY: "活动",
    ItemCategory.SCHEDULE_CHANGE: "变更",
    ItemCategory.NOTICE: "通知",
    ItemCategory.OTHER: "其他",
    GroupTier.FULL: "全量分析",
    GroupTier.NOTICE_ONLY: "只看通知",
    GroupTier.IGNORE: "忽略",
    FeedbackVerdict.RELEVANT: "相关",
    FeedbackVerdict.IRRELEVANT: "无关",
    FeedbackVerdict.CORRECTED: "已纠正",
    NotifyResult.SENT: "成功",
    NotifyResult.FAILED: "失败",
    SecretSource.DASHBOARD: "已在看板设置",
    SecretSource.ENV: "来自 .env",
    SecretSource.UNSET: "未设置",
    SecretSource.UNREADABLE: "无法解密，请重填",
    SmtpSecurity.SSL: "SSL（通常 465 端口）",
    SmtpSecurity.STARTTLS: "STARTTLS（通常 587 端口）",
    SmtpSecurity.PLAIN: "不加密（仅本机调试）",
}
KIND_LABELS: dict[str, str] = {
    NotifyKind.IMMEDIATE: "即时推送",
    NotifyKind.RESCHEDULED: "改期通知",
    NotifyKind.REMINDER: "开始前提醒",
    NotifyKind.DIGEST: "每日摘要",
    NotifyKind.TEST: "测试邮件",
}
"""推送类型单独成表：它的取值（immediate、digest）与紧急度重名，放进同一张表会互相覆盖。"""
SORT_LABELS: dict[str, str] = {
    ItemSortField.CREATED: "最新",
    ItemSortField.START: "开始时间",
    ItemSortField.DEADLINE: "截止时间",
}
"""排序字段同理：deadline 与事务类别重名。"""


def label(value: str | None) -> str:
    """枚举值的中文名；未知值原样返回。"""
    if value is None:
        return ""
    return LABELS.get(value, value)


def kind_label(value: str | None) -> str:
    """推送类型的中文名；未知值原样返回。"""
    if value is None:
        return ""
    return KIND_LABELS.get(value, value)


def sort_label(value: str | None) -> str:
    """排序字段的中文名；未知值原样返回。"""
    if value is None:
        return ""
    return SORT_LABELS.get(value, value)
