"""枚举值的中文显示名，看板与邮件正文共用。"""

from note_cue import PRODUCT_NAME
from note_cue.consts.calendar_consts import CalendarSyncState
from note_cue.consts.group_consts import GroupTier
from note_cue.consts.item_consts import FeedbackVerdict, ItemCategory, ItemOrigin, ItemStatus, Urgency
from note_cue.consts.llbot_consts import AuthTokenValidation, WebuiPasswordSource
from note_cue.consts.notify_consts import NotifyKind, NotifyResult, SmtpSecurity
from note_cue.consts.setting_consts import SecretSource
from note_cue.consts.snooze_consts import SnoozePreset
from note_cue.consts.study_consts import StudyAccountState, StudyPlatform, StudyTaskFilter, StudyTaskState, StudyView
from note_cue.consts.web_consts import (
    AgendaBucket,
    HomePage,
    InboxSortField,
    ItemSortField,
    ListScope,
    ReadingPane,
    ReturnTo,
)

LABELS: dict[str, str] = {
    ItemStatus.PENDING: "待确认",
    ItemStatus.CONFIRMED: "已确认",
    ItemStatus.IGNORED: "已忽略",
    ItemStatus.EXPIRED: "已过期",
    ItemStatus.DONE: "已完成",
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
    NotifyResult.PENDING: "待发送",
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
WEBUI_PASSWORD_SOURCE_LABELS: dict[str, str] = {
    WebuiPasswordSource.DASHBOARD: "看板填写",
    WebuiPasswordSource.FILE: "自动读取文件",
    WebuiPasswordSource.GENERATED: f"{PRODUCT_NAME} 生成",
    WebuiPasswordSource.UNSET: "未配置",
}
"""LLBot 管理口令当前使用的来源。"""
TOKEN_VALIDATION_LABELS: dict[str, str] = {
    AuthTokenValidation.IDLE: "未校验",
    AuthTokenValidation.VALIDATING: "校验中",
    AuthTokenValidation.VALID: "有效",
    AuthTokenValidation.INVALID: "无效",
    AuthTokenValidation.ERROR: "校验失败，LLBot 会自动重试",
}
"""Auth Token 校验状态单独成表：invalid、valid 等取值与其他枚举可能重名。"""
KIND_LABELS: dict[str, str] = {
    NotifyKind.IMMEDIATE: "即时推送",
    NotifyKind.RESCHEDULED: "改期通知",
    NotifyKind.REMINDER: "开始前提醒",
    NotifyKind.DIGEST: "每日摘要",
    NotifyKind.TEST: "测试邮件",
    NotifyKind.RETURNED: "作业退回",
    NotifyKind.STUDY_SUMMARY: "作业汇总",
    NotifyKind.STUDY_ACCOUNT: "平台账号提醒",
}
"""推送类型单独成表：它的取值（immediate、digest）与紧急度重名，放进同一张表会互相覆盖。"""
SOURCE_LABELS: dict[str, str] = {
    ItemOrigin.GROUP: "QQ 群",
    ItemOrigin.MANUAL: "手动新建",
    ItemOrigin.CHAOXING: "学习通",
    ItemOrigin.UNIPUS: "U校园",
}
"""事务来源（``NoticeItem.origin``）的中文名，也是推送与邮件里「来源」字段的值。"""
STUDY_PLATFORM_LABELS: dict[str, str] = {
    StudyPlatform.CHAOXING: "学习通",
    StudyPlatform.UNIPUS: "U校园",
}
STUDY_ACCOUNT_LABELS: dict[str, str] = {
    StudyAccountState.UNBOUND: "未绑定",
    StudyAccountState.SYNCING: "首次同步中",
    StudyAccountState.OK: "正常",
    StudyAccountState.CREDENTIAL_REJECTED: "密码错误",
    StudyAccountState.CAPTCHA_REQUIRED: "需要验证",
    StudyAccountState.SESSION_EXPIRED: "登录失效",
    StudyAccountState.UNREACHABLE: "暂时连不上",
    StudyAccountState.PAGE_CHANGED: "暂时读不了",
}
STUDY_TASK_LABELS: dict[str, str] = {
    StudyTaskState.TODO: "待交",
    StudyTaskState.RETURNED: "退回重做",
    StudyTaskState.SUBMITTED: "已交",
    StudyTaskState.UNKNOWN: "状态未知",
}
STUDY_FILTER_LABELS: dict[str, str] = {
    StudyTaskFilter.OPEN: "待交",
    StudyTaskFilter.SUBMITTED: "已交",
    StudyTaskFilter.ALL: "全部",
}
STUDY_VIEW_LABELS: dict[str, str] = {
    StudyView.LIST: "时间列表",
    StudyView.COURSES: "课程卡片",
    StudyView.UNITS: "单元进度",
}
"""学习平台相关的枚举各自成表：取值（ok、unknown、list）太通用，容易和别的枚举重名。"""
SORT_LABELS: dict[str, str] = {
    ItemSortField.CREATED: "最新",
    ItemSortField.START: "开始时间",
    ItemSortField.DEADLINE: "截止时间",
}
"""排序字段同理：deadline 与事务类别重名。"""
INBOX_SORT_LABELS: dict[str, str] = {
    InboxSortField.URGENCY: "时间紧迫度",
    InboxSortField.DEADLINE: "截止时间",
    InboxSortField.CREATED: "创建时间",
}
"""收件箱的排序方式单独成表：created 在全部事务里叫「最新」，这里叫「创建时间」。"""
ORIGIN_LABELS: dict[str, str] = {
    ReturnTo.TODAY: "今天",
    ReturnTo.INBOX: "收件箱",
    ReturnTo.STARRED: "已加星标",
    ReturnTo.SNOOZED: "已延后",
    ReturnTo.ITEMS: "全部事务",
    ReturnTo.ARCHIVE: "已归档",
    ReturnTo.CALENDAR: "日历",
    ReturnTo.SEARCH: "搜索",
}
"""详情页返回链接的文字，按来源页（``ReturnTo``）取。"""
SYNC_LABELS: dict[str, str] = {
    CalendarSyncState.SYNCED: "已同步到 ICS 订阅",
    CalendarSyncState.NO_FEED: "未配置日历订阅",
    CalendarSyncState.NO_TIME: "没有明确时间",
    CalendarSyncState.DONE: "已完成",
    CalendarSyncState.IGNORED: "已忽略",
    CalendarSyncState.EXPIRED: "已过期",
    CalendarSyncState.UNCONFIRMED: "置信度未达同步门槛，确认后会同步",
}
"""详情页「日历」卡片的文字；取值与事务状态重名，单独成表。"""
BUCKET_LABELS: dict[str, str] = {
    AgendaBucket.RESURFACED: "延后到点",
    AgendaBucket.OVERDUE: "已逾期",
    AgendaBucket.TODAY: "今天",
    AgendaBucket.TOMORROW: "明天",
    AgendaBucket.THIS_WEEK: "本周",
    AgendaBucket.LATER: "之后",
    AgendaBucket.UNDATED: "无日期",
}
SCOPE_LABELS: dict[str, str] = {
    ListScope.TODAY: "今天",
    ListScope.INBOX: "收件箱",
    ListScope.STARRED: "已加星标",
    ListScope.SNOOZED: "已延后",
    ListScope.ITEMS: "全部事务",
    ListScope.ARCHIVE: "已归档",
}
READING_PANE_LABELS: dict[str, str] = {
    ReadingPane.NONE: "不分屏",
    ReadingPane.RIGHT: "右侧分屏",
}
SNOOZE_LABELS: dict[str, str] = {
    SnoozePreset.LATER_TODAY: "今天晚些",
    SnoozePreset.TOMORROW: "明天",
    SnoozePreset.NEXT_WEEK: "下周一",
    SnoozePreset.CUSTOM: "选择日期和时间",
    SnoozePreset.NONE: "取消延后",
    SnoozePreset.DISMISS: "移出「延后到点」",
}
HOME_LABELS: dict[str, str] = {
    HomePage.TODAY: "今天",
    HomePage.INBOX: "收件箱",
    HomePage.CALENDAR: "日历",
}
"""分组、列表页、阅读窗格、延后预设、首页各自成表：它们的取值（today、inbox）互相重名。"""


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


def inbox_sort_label(value: str | None) -> str:
    """收件箱排序方式的中文名；未知值原样返回。"""
    if value is None:
        return ""
    return INBOX_SORT_LABELS.get(value, value)


def sync_label(value: str | None) -> str:
    """ICS 同步情况的中文说明；未知值原样返回。"""
    if value is None:
        return ""
    return SYNC_LABELS.get(value, value)


def bucket_label(value: str | None) -> str:
    """时间分组的中文名；未知值原样返回。"""
    if value is None:
        return ""
    return BUCKET_LABELS.get(value, value)


def scope_label(value: str | None) -> str:
    """列表页的中文名；未知值原样返回。"""
    if value is None:
        return ""
    return SCOPE_LABELS.get(value, value)


def reading_pane_label(value: str | None) -> str:
    """阅读窗格选项的中文名；未知值原样返回。"""
    if value is None:
        return ""
    return READING_PANE_LABELS.get(value, value)


def home_label(value: str | None) -> str:
    """首页选项的中文名；未知值原样返回。"""
    if value is None:
        return ""
    return HOME_LABELS.get(value, value)
