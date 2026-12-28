"""学习平台的推送内容：作业汇总、平台账号提醒，以及每日摘要里的「近期作业」一段。

全部是纯函数：数据由 ``NotifyService`` 查好传进来，这里只负责写成手机推送、纯文本邮件与 HTML 邮件三种样子。
账号、密码、会话都不会传到这里，正文里只有平台名、作业与下一步该做什么。
"""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any
from zoneinfo import ZoneInfo

from note_cue import PRODUCT_NAME
from note_cue.clock import format_local
from note_cue.consts.app_consts import APP_ENV_LABEL, AppEnv
from note_cue.consts.compose_consts import ITEM_SOURCE_FIELD
from note_cue.consts.notify_consts import DIGEST_MAX_ITEMS, MAIL_KIND_LABEL, NotifyKind
from note_cue.consts.study_consts import DIGEST_STUDY_DAYS, StudyAccountState, StudyPlatform, StudyTaskState
from note_cue.consts.web_consts import DATETIME_DISPLAY_FORMAT
from note_cue.labels import STUDY_PLATFORM_LABELS
from note_cue.model.orm import StudyTask
from note_cue.service.mail_template_service import (
    KIND_COLORS,
    MAIL_ENV_FIELD,
    mail_field,
    masked_field,
    notice_view,
)

PUSH_TITLE_FORMAT = "【{kind}】{title}"
SUMMARY_TITLE = "{platform}有 {count} 份作业没交"
SUMMARY_TRUNCATED_SUFFIX = "（列出最先截止的 {shown} 份）"
"""作业超过 ``DIGEST_MAX_ITEMS`` 份时接在标题后面，标题里的份数仍是真实总数。"""
ACCOUNT_TITLE = "{platform}{problem}，作业已停止同步"
ACCOUNT_SUMMARY = "处理好之前不会再读取作业，已有的作业和提醒可能不是最新的。"
ACCOUNT_ACTION = f"打开 {PRODUCT_NAME}，在侧边栏的「{{platform}}」页面重新登录"
ACCOUNT_CAPTCHA_ACTION = "先在平台的 App 或网站上完成验证，再" + ACCOUNT_ACTION
ACCOUNT_PROBLEMS: dict[StudyAccountState, tuple[str, str]] = {
    StudyAccountState.CREDENTIAL_REJECTED: ("账号或密码错误", ACCOUNT_ACTION),
    StudyAccountState.CAPTCHA_REQUIRED: ("要求人工验证", ACCOUNT_CAPTCHA_ACTION),
    StudyAccountState.SESSION_EXPIRED: ("登录已失效", ACCOUNT_ACTION),
}
"""账号状态 → （出了什么问题, 该怎么做）；键与 ``BLOCKED_ACCOUNT_STATES`` 一致。"""
RECENT_KIND = "近期作业"
RECENT_TITLE = f"{DIGEST_STUDY_DAYS} 天内截止、还没交的作业"
RECENT_COUNT_TITLE = f"{RECENT_KIND} {{count}} 份"
"""接在每日摘要标题里的份数。"""
MAIL_TASKS_HEADING = "--- {title} ---"
MAIL_ACTION_FIELD = "需要做"
TASK_LINE_FORMAT = "[{deadline}] {name}"
RECENT_LINE_FORMAT = "[{deadline}] {platform} · {name}"
TASK_NAME_FORMAT = "{course} · {title}"
TASK_CELL_FORMAT = "{name}（{deadline}）"
DEADLINE_CELL_FORMAT = "{deadline} 截止"
UNTIMED_TEXT = "未设截止时间"
RETURNED_MARK = "（退回重做）"
PROGRESS_FORMAT = "（必修 {done}/{total}）"
PUSH_BULLET = "· "


@dataclass(frozen=True, slots=True)
class StudyNotice:
    """一条平台推送的三种样子；邮件的环境标记由 ``NotifyService`` 加。"""

    title: str
    """手机推送的标题。"""
    body: str
    mail_title: str
    """邮件主题里接在类型后面的部分。"""
    mail_body: str
    mail_view: dict[str, Any]
    """HTML 模板里的一项。"""


def _deadline_text(task: StudyTask, tz: ZoneInfo) -> str:
    if task.deadline_at is None:
        return UNTIMED_TEXT
    return format_local(task.deadline_at, tz, DATETIME_DISPLAY_FORMAT, UNTIMED_TEXT)


def _task_name(task: StudyTask) -> str:
    """作业的显示名「课程 · 作业」，压成单行并脱敏：名字是平台来的，老师可能把手机号写在里面。"""
    raw = TASK_NAME_FORMAT.format(course=task.course_name, title=task.title) if task.course_name else task.title
    name = masked_field(raw)
    if task.state == StudyTaskState.RETURNED:
        return name + RETURNED_MARK
    if task.total_count:
        return name + PROGRESS_FORMAT.format(done=task.done_count or 0, total=task.total_count)
    return name


def _task_lines(tasks: Sequence[StudyTask], tz: ZoneInfo, line_format: str) -> list[str]:
    """每份作业一行，固定以 ``[截止时间]`` 开头，作业名伪造不出「标签: 值」字段行或分隔符。"""
    return [
        line_format.format(
            deadline=_deadline_text(task, tz),
            platform=STUDY_PLATFORM_LABELS[task.platform],
            name=_task_name(task),
        )
        for task in tasks
    ]


def _task_cells(tasks: Sequence[StudyTask], tz: ZoneInfo) -> list[tuple[str, str]]:
    """HTML 模板里的（平台, 作业与截止时间）。"""
    return [
        (
            STUDY_PLATFORM_LABELS[task.platform],
            TASK_CELL_FORMAT.format(
                name=_task_name(task),
                deadline=UNTIMED_TEXT
                if task.deadline_at is None
                else DEADLINE_CELL_FORMAT.format(deadline=_deadline_text(task, tz)),
            ),
        )
        for task in tasks
    ]


def _truncated(tasks: Sequence[StudyTask]) -> tuple[Sequence[StudyTask], str]:
    shown = tasks[:DIGEST_MAX_ITEMS]
    suffix = SUMMARY_TRUNCATED_SUFFIX.format(shown=len(shown)) if len(tasks) > len(shown) else ""
    return shown, suffix


def _mail_fields(kind: NotifyKind, platform: StudyPlatform, title: str, env: AppEnv) -> list[str]:
    return [
        mail_field(MAIL_ENV_FIELD, APP_ENV_LABEL[env]),
        mail_field("类型", MAIL_KIND_LABEL[kind]),
        mail_field("标题", title),
        mail_field(ITEM_SOURCE_FIELD, STUDY_PLATFORM_LABELS[platform]),
    ]


def summary_notice(platform: StudyPlatform, tasks: Sequence[StudyTask], tz: ZoneInfo, env: AppEnv) -> StudyNotice:
    """作业汇总：这个平台还没交的作业。

    Args:
        tasks: 全部要列的作业，按截止时间先后、没有截止时间的在最后；超过上限时只列前面的。
        tz: 本地时区。
        env: 运行环境，写进邮件的「环境」字段。
    """
    kind = NotifyKind.STUDY_SUMMARY
    shown, suffix = _truncated(tasks)
    title = SUMMARY_TITLE.format(platform=STUDY_PLATFORM_LABELS[platform], count=len(tasks)) + suffix
    lines = _task_lines(shown, tz, TASK_LINE_FORMAT)
    return StudyNotice(
        title=PUSH_TITLE_FORMAT.format(kind=MAIL_KIND_LABEL[kind], title=title),
        body="\n".join(PUSH_BULLET + line for line in lines),
        mail_title=title,
        mail_body="\n".join(
            (*_mail_fields(kind, platform, title, env), "", MAIL_TASKS_HEADING.format(title="还没交的作业"), *lines)
        ),
        mail_view=notice_view(MAIL_KIND_LABEL[kind], KIND_COLORS[kind], title, fields=_task_cells(shown, tz)),
    )


def account_notice(platform: StudyPlatform, state: StudyAccountState, env: AppEnv) -> StudyNotice:
    """平台账号提醒：出了什么问题、去哪个页面处理。

    Args:
        state: 账号现在的状态，须在 ``BLOCKED_ACCOUNT_STATES`` 里。
        env: 运行环境，写进邮件的「环境」字段。
    """
    kind = NotifyKind.STUDY_ACCOUNT
    platform_text = STUDY_PLATFORM_LABELS[platform]
    problem, action_format = ACCOUNT_PROBLEMS[state]
    title = ACCOUNT_TITLE.format(platform=platform_text, problem=problem)
    action = action_format.format(platform=platform_text)
    return StudyNotice(
        title=PUSH_TITLE_FORMAT.format(kind=MAIL_KIND_LABEL[kind], title=title),
        body=f"需要：{action}\n{ACCOUNT_SUMMARY}",
        mail_title=title,
        mail_body="\n".join(
            (
                *_mail_fields(kind, platform, title, env),
                mail_field(MAIL_ACTION_FIELD, action),
                mail_field("摘要", ACCOUNT_SUMMARY),
            )
        ),
        mail_view=notice_view(
            MAIL_KIND_LABEL[kind],
            KIND_COLORS[kind],
            title,
            summary=ACCOUNT_SUMMARY,
            fields=[(MAIL_ACTION_FIELD, action), (ITEM_SOURCE_FIELD, platform_text)],
        ),
    )


def recent_notice(tasks: Sequence[StudyTask], tz: ZoneInfo) -> StudyNotice:
    """每日摘要里的「近期作业」一段；``title`` 与 ``mail_title`` 是接在摘要标题里的「近期作业 N 份」。

    Args:
        tasks: ``DIGEST_STUDY_DAYS`` 天内截止、还没交的作业，按截止时间先后；超过上限时只列前面的。
        tz: 本地时区。
    """
    shown, suffix = _truncated(tasks)
    count_title = RECENT_COUNT_TITLE.format(count=len(tasks)) + suffix
    lines = _task_lines(shown, tz, RECENT_LINE_FORMAT)
    return StudyNotice(
        title=count_title,
        body="\n".join((RECENT_TITLE, *(PUSH_BULLET + line for line in lines))),
        mail_title=count_title,
        mail_body="\n".join((MAIL_TASKS_HEADING.format(title=RECENT_TITLE), *lines)),
        mail_view=notice_view(
            RECENT_KIND, KIND_COLORS[NotifyKind.DIGEST], RECENT_TITLE + suffix, fields=_task_cells(shown, tz)
        ),
    )
