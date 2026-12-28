"""HTML 邮件：默认模板、看板上自定义的模板（沙箱渲染）以及渲染所需的数据视图。

自定义模板由看板用户编辑，按不可信输入处理：用 Jinja 沙箱环境渲染并开启自动转义，
模板只能拿到这里构造的纯字典 / 字符串，访问不到任何应用对象。
渲染还有资源上限（见 ``template_sandbox``），并且在可以强杀的子进程里进行（见 ``template_runner``）。
内置的默认模板是可信的，直接在主进程里渲染，不占子进程名额，别人的模板再慢也不影响它。
"""

import logging
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from functools import lru_cache
from importlib import resources
from typing import Any, NamedTuple
from zoneinfo import ZoneInfo

from markupsafe import Markup, escape

from note_cue.clock import now_millis, to_local
from note_cue.consts.app_consts import APP_ENV_LABEL, APP_ENV_NAME, DEFAULT_APP_ENV, ENV_BANNER_COLORS, AppEnv
from note_cue.consts.compose_consts import ITEM_SOURCE_FIELD
from note_cue.consts.item_consts import STUDY_ORIGINS, ItemCategory, ItemOrigin, ItemStatus, Urgency
from note_cue.consts.message_consts import SPEAKER_INITIATOR
from note_cue.consts.notify_consts import MAIL_EMPTY_VALUE, MAIL_KIND_LABEL, NotifyKind
from note_cue.consts.web_consts import DATETIME_DISPLAY_FORMAT
from note_cue.labels import SOURCE_LABELS, label
from note_cue.model.orm import NoticeItem, RawMessage
from note_cue.model.schemas import to_single_line
from note_cue.service.aggregate_service import speaker_labels
from note_cue.service.sanitizer import mask_id, mask_text
from note_cue.service.template_runner import TemplateRunner
from note_cue.service.template_sandbox import MailTemplateError, render_template

logger = logging.getLogger(__name__)

DEFAULT_TEMPLATE_PACKAGE = "note_cue.service.mail_templates"
DEFAULT_TEMPLATE_NAME = "notice.html"
FIELD_LABELS = ("开始", "截止", "地点", "需要做")
GROUP_FALLBACK_PREFIX = "群 "
KIND_COLORS = {
    NotifyKind.IMMEDIATE: "#3370ff",
    NotifyKind.RESCHEDULED: "#f77234",
    NotifyKind.REMINDER: "#d83931",
    NotifyKind.DIGEST: "#4e5969",
    NotifyKind.TEST: "#4e5969",
    NotifyKind.RETURNED: "#f77234",
    NotifyKind.STUDY_SUMMARY: "#3370ff",
    NotifyKind.STUDY_ACCOUNT: "#d83931",
}
NOTICE_CATEGORY = "作业"
"""不对应单条事务的一项（作业汇总、账号提醒、近期作业）显示的类别。"""
STUDY_FOOTER = "由 notice·cue 从学习平台读取，可能不是最新的，请以平台上显示的为准。"
"""整封邮件都来自学习平台时的页脚；其余邮件用模板自带的那一句。"""
MAIL_FIELD_FORMAT = "{name}: {value}"
MAIL_ENV_FIELD = "环境"
SAMPLE_START_OFFSET_MILLIS = 2 * 24 * 3600 * 1000
SAMPLE_GROUP = "软件工程 3 班"
CRLF = "\r\n"
"""浏览器提交多行文本框时的换行；与默认模板比较前统一成 ``LF``。"""
LF = "\n"

ENV_BANNER_VARIABLE = "env_banner"
"""模板上下文里环境色条（HTML）的变量名；模板源码没有引用它时，由渲染逻辑把色条插到输出最前面。"""
ENV_BANNER_TEXT_FORMAT = "{label} · {name}"
ENV_BANNER_HTML_FORMAT = (
    '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:{background};">'
    '<tr><td align="center" style="padding:14px 16px;font-family:-apple-system,BlinkMacSystemFont,\'PingFang SC\','
    "'Microsoft YaHei','Noto Sans SC',sans-serif;font-size:20px;line-height:1.4;font-weight:800;"
    'letter-spacing:1px;color:{color};">{text}</td></tr></table>'
)
BODY_OPEN_PATTERN = re.compile(r"<body\b", re.IGNORECASE)
"""只匹配固定前缀，标签结尾用 ``str.find`` 找，避免对用户模板输出做回溯匹配。"""
TAG_END = ">"


@lru_cache(maxsize=1)
def default_template() -> str:
    """内置的默认 HTML 模板源码。"""
    return resources.files(DEFAULT_TEMPLATE_PACKAGE).joinpath(DEFAULT_TEMPLATE_NAME).read_text(encoding="utf-8")


def env_banner_text(env: AppEnv) -> str:
    """环境标记的完整文字，如「DEV · 开发环境」。"""
    return ENV_BANNER_TEXT_FORMAT.format(label=APP_ENV_LABEL[env], name=APP_ENV_NAME[env])


def env_banner_html(env: AppEnv) -> Markup:
    """HTML 邮件顶部的通栏环境色条。内容全部由程序生成并转义，不经过用户模板。"""
    background, color = ENV_BANNER_COLORS[env]
    return Markup(ENV_BANNER_HTML_FORMAT).format(  # noqa: S704 常量格式串，参数经转义
        background=background, color=color, text=env_banner_text(env)
    )


def insert_env_banner(source: str, html: str, context: Mapping[str, Any]) -> str:
    """模板源码没有引用 ``env_banner`` 时（如旧的自定义模板），把色条插到 ``<body>`` 之后，没有 body 就放在最前面。

    Args:
        source: 模板源码。
        html: 模板渲染结果。
        context: 渲染上下文；不含色条时原样返回。
    """
    banner = context.get(ENV_BANNER_VARIABLE)
    if not banner or ENV_BANNER_VARIABLE in source:
        return html
    body = BODY_OPEN_PATTERN.search(html)
    tag_end = html.find(TAG_END, body.end()) if body else -1
    if tag_end < 0:
        return f"{escape(banner)}{html}"
    position = tag_end + len(TAG_END)
    return f"{html[:position]}{escape(banner)}{html[position:]}"


def is_default_template(source: str) -> bool:
    """模板内容是否与默认模板相同。

    浏览器提交文本框时把换行改成 ``CRLF``，首尾空白也可能不同，所以先统一换行、去掉首尾空白再比较；
    否则原样提交默认模板也会被存成「自定义」，以后默认模板更新时这个用户就跟不上了。
    """
    return _canonical(source) == _canonical(default_template())


def _canonical(source: str) -> str:
    return source.replace(CRLF, LF).strip()


class Speaker(NamedTuple):
    """来源消息的发言人。"""

    label: str
    """显示名（已脱敏）。"""
    is_initiator: bool


def source_speakers(ordered: Sequence[RawMessage]) -> dict[int, Speaker]:
    """来源消息 id 到发言人：每个群里最早发言的是发起人；有昵称用昵称，没有则用代称。"""
    by_group: dict[int, list[RawMessage]] = {}
    for message in ordered:
        by_group.setdefault(message.group_id, []).append(message)
    speakers: dict[int, Speaker] = {}
    for messages in by_group.values():
        initiator_id = messages[0].sender_id
        labels = speaker_labels(messages, initiator_id)
        for message in messages:
            # 昵称里可能带手机号 / QQ 号，和正文一样打码
            speakers[message.id] = Speaker(mask_text(labels[message.sender_id]), message.sender_id == initiator_id)
    return speakers


def sort_sources(sources: Sequence[RawMessage]) -> list[RawMessage]:
    """来源消息按发送时间排序。"""
    return sorted(sources, key=lambda message: (message.sent_at, message.id))


def display_time(millis: int | None, tz: ZoneInfo) -> str:
    """本地时间文本；None 显示为占位符。"""
    return to_local(millis, tz).strftime(DATETIME_DISPLAY_FORMAT) if millis is not None else MAIL_EMPTY_VALUE


def mail_field(name: str, value: str) -> str:
    """纯文本邮件里的一行字段。值里的换行压成空格：库里旧数据或看板手填的值也不能伪造出别的字段行。"""
    return MAIL_FIELD_FORMAT.format(name=name, value=to_single_line(value))


def masked_field(value: str | None) -> str:
    """外部来的文字（模型输出、人工修改、平台的作业名）作为字段值：压成单行并脱敏，空值显示占位。"""
    return mask_text(to_single_line(value)) if value else MAIL_EMPTY_VALUE


def item_source(item: NoticeItem) -> str:
    """推送与邮件里「来源」字段的值，如「手动新建」「学习通」；群消息来的没有这个字段，为空串。"""
    if not item.origin or item.origin == ItemOrigin.GROUP:
        return ""
    return SOURCE_LABELS[item.origin]


def _fields(start: str, deadline: str, location: str, action: str) -> dict[str, Any]:
    named = {"start": start, "deadline": deadline, "location": location, "action": action}
    return {**named, "fields": list(zip(FIELD_LABELS, named.values(), strict=True))}


def item_view(
    item: NoticeItem,
    kind: NotifyKind,
    kind_label: str,
    sources: Sequence[RawMessage],
    group_names: Mapping[int, str],
    tz: ZoneInfo,
) -> dict[str, Any]:
    """把事务整理成模板可用的纯数据。来源原文已脱敏，不含 QQ 号与群号。

    不是群消息来的事务没有来源消息，``fields`` 末尾多一项「来源」，见 ``item_source``。

    Args:
        sources: 来源消息，须已按 ``sort_sources`` 排序。
    """
    speakers = source_speakers(sources)
    view = {
        "id": item.id,
        "kind": kind_label,
        "kind_color": KIND_COLORS[kind],
        "title": item.title,
        "category": label(item.category),
        "summary": item.summary or "",
        **_fields(
            display_time(item.start_at, tz),
            display_time(item.deadline_at, tz),
            item.location or MAIL_EMPTY_VALUE,
            item.action_required or MAIL_EMPTY_VALUE,
        ),
        "urgency": label(item.urgency),
        "status": label(item.status),
        "confidence": f"{item.confidence:.2f}",
        "reschedule_count": item.reschedule_count,
        "sources": [
            {
                "time": display_time(message.sent_at, tz),
                "group": group_names.get(message.group_id) or GROUP_FALLBACK_PREFIX + mask_id(message.group_id),
                "speaker": speakers[message.id].label,
                "text": mask_text(message.plain_text),
                "is_announcement": message.is_announcement,
                "is_initiator": speakers[message.id].is_initiator,
            }
            for message in sources
        ],
    }
    source = item_source(item)
    if source:
        view["fields"].append((ITEM_SOURCE_FIELD, source))
    return view


def notice_view(
    kind_label: str, kind_color: str, title: str, *, summary: str = "", fields: Sequence[tuple[str, str]] = ()
) -> dict[str, Any]:
    """不对应单条事务的一项（作业汇总、账号提醒、近期作业），键与 ``item_view`` 相同，自定义模板不用改也能显示。

    Args:
        fields: （标签, 内容），模板逐行输出。
    """
    blanks = dict.fromkeys(
        ("id", "start", "deadline", "location", "action", "urgency", "status", "confidence"), MAIL_EMPTY_VALUE
    )
    return {
        **blanks,
        "kind": kind_label,
        "kind_color": kind_color,
        "title": title,
        "category": NOTICE_CATEGORY,
        "summary": summary,
        "fields": list(fields),
        "qq_sources": "",
        "reschedule_count": 0,
        "sources": [],
        "is_notice": True,
    }


def study_footer(items: Sequence[NoticeItem]) -> str:
    """邮件里的事务全部来自学习平台（或没有事务，只有平台的内容）时用的页脚；否则为空串，用模板自带的。"""
    return STUDY_FOOTER if all(item.origin in STUDY_ORIGINS for item in items) else ""


def mail_context(heading: str, items: Sequence[Mapping[str, Any]], env: AppEnv, footer: str = "") -> dict[str, Any]:
    """HTML 邮件模板的顶层上下文。

    Args:
        heading: 邮件标题。
        items: ``item_view`` / ``notice_view`` 产出的视图。
        env: 运行环境，渲染为 ``env_label``（DEV / PROD）与 ``env_banner``（顶部色条 HTML）。
        footer: 页脚；空串时默认模板用自带的那一句。
    """
    return {
        "heading": heading,
        "env_label": APP_ENV_LABEL[env],
        ENV_BANNER_VARIABLE: env_banner_html(env),
        "items": list(items),
        "footer": footer,
    }


def sample_context(tz: ZoneInfo, env: AppEnv = DEFAULT_APP_ENV) -> dict[str, Any]:
    """没有真实事务时用于预览的示例数据。

    Args:
        tz: 本地时区。
        env: 运行环境，决定 ``env_label``。
    """
    now = now_millis()
    source = {"time": display_time(now, tz), "group": SAMPLE_GROUP, "is_announcement": False}
    initiator = f"小王（{SPEAKER_INITIATOR}）"
    heading = MAIL_KIND_LABEL[NotifyKind.IMMEDIATE]
    item = {
        "id": 0,
        "kind": heading,
        "kind_color": KIND_COLORS[NotifyKind.IMMEDIATE],
        "title": "商校访谈分组",
        "category": label(ItemCategory.ACTIVITY),
        "summary": "后天中午去商校做访谈，共 8 人，讨论后改为两人一组。",
        **_fields(display_time(now + SAMPLE_START_OFFSET_MILLIS, tz), MAIL_EMPTY_VALUE, "商校", "按分组参加访谈"),
        "urgency": label(Urgency.IMMEDIATE),
        "status": label(ItemStatus.PENDING),
        "confidence": "0.80",
        "reschedule_count": 0,
        "sources": [
            {
                **source,
                "speaker": initiator,
                "text": "后天中午记得搞访谈\n总共8个人去\n4个人一组",
                "is_initiator": True,
            },
            {**source, "speaker": "小李", "text": "要不两两分吧", "is_initiator": False},
            {**source, "speaker": initiator, "text": "好", "is_initiator": True},
        ],
    }
    return mail_context(heading, [item], env)


TemplateProvider = Callable[[int], Awaitable[str]]
"""``user_id -> 该用户在看板上保存的模板源码``，通常是 ``UserSettingsService.get_mail_template``。"""


class MailTemplateService:
    """渲染 HTML 邮件：优先用该用户在看板上保存的模板，出错时退回默认模板，保证邮件总能发出。

    真实发信、设置页的预览与保存校验共用一个实例，因而共用同一份子进程名额。
    """

    def __init__(self, custom_template: TemplateProvider | None = None) -> None:
        """
        Args:
            custom_template: ``user_id -> 模板源码``，空串表示使用默认模板；None 表示总用默认模板。
        """
        self._custom_template = custom_template
        self._runner = TemplateRunner()

    async def render(self, user_id: int, context: Mapping[str, Any]) -> str:
        """用该用户的模板渲染邮件 HTML；自定义模板出错、超长或超时都退回默认模板。没有引用色条的模板会自动补上环境色条。

        Raises:
            MailTemplateError: 默认模板也渲染失败（不应发生）。
        """
        source = await self._custom_template(user_id) if self._custom_template else ""
        if source.strip():
            try:
                return await self.render_source(user_id, source, context)
            except MailTemplateError as exc:
                # 报错文字里可能带着事务内容，不写进日志；用户在设置页预览时能看到
                logger.warning(
                    "custom mail template failed, user_id=%s, error_type=%s, fallback to default",
                    user_id,
                    type(exc).__name__,
                )
        return _render_default(context)

    async def render_source(self, user_id: int, source: str, context: Mapping[str, Any]) -> str:
        """渲染给定的模板源码，并保证带有环境色条（见 ``insert_env_banner``）；空白或与默认模板相同时用默认模板。

        Args:
            user_id: 模板是谁的；同一个用户的渲染逐个进行。
            source: 模板源码，按不可信输入处理。
            context: ``mail_context`` 或 ``sample_context`` 的返回值。

        Raises:
            MailTemplateError: 模板无法渲染、超出资源上限，或等不到渲染名额。
        """
        if not source.strip() or is_default_template(source):
            return _render_default(context)
        return insert_env_banner(source, await self._runner.render(user_id, source, context), context)

    async def normalize(self, user_id: int, source: str, tz: ZoneInfo) -> str:
        """校验待保存的模板并归一化：用示例数据试渲染；与默认模板相同时返回空串（表示使用默认）。

        Raises:
            MailTemplateError: 同 ``render_source``。
        """
        if is_default_template(source):
            return ""
        await self.render_source(user_id, source, sample_context(tz))
        return source


def _render_default(context: Mapping[str, Any]) -> str:
    source = default_template()
    return insert_env_banner(source, render_template(source, context), context)
