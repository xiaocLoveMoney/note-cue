"""HTML 邮件：默认模板、看板上自定义的模板（沙箱渲染）以及渲染所需的数据视图。

自定义模板由看板用户编辑，按不可信输入处理：用 Jinja 沙箱环境渲染并开启自动转义，
模板只能拿到这里构造的纯字典 / 字符串，访问不到任何应用对象。
"""

import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from importlib import resources
from typing import Any
from zoneinfo import ZoneInfo

from jinja2 import TemplateError
from jinja2.sandbox import ImmutableSandboxedEnvironment

from note_cue.clock import now_millis, to_local
from note_cue.consts.notify_consts import NotifyKind
from note_cue.consts.web_consts import DATETIME_DISPLAY_FORMAT
from note_cue.labels import label
from note_cue.model.orm import NoticeItem, RawMessage
from note_cue.service.aggregate_service import speaker_labels
from note_cue.service.sanitizer import mask_id, mask_text

logger = logging.getLogger(__name__)

DEFAULT_TEMPLATE_PACKAGE = "note_cue.service.mail_templates"
DEFAULT_TEMPLATE_NAME = "notice.html"
EMPTY_VALUE = "—"
GROUP_FALLBACK_PREFIX = "群 "
KIND_COLORS = {
    NotifyKind.IMMEDIATE: "#3370ff",
    NotifyKind.RESCHEDULED: "#f77234",
    NotifyKind.REMINDER: "#d83931",
    NotifyKind.DIGEST: "#4e5969",
    NotifyKind.TEST: "#4e5969",
}
SAMPLE_START_OFFSET_MILLIS = 2 * 24 * 3600 * 1000
SAMPLE_GROUP = "软件工程 3 班"

_environment = ImmutableSandboxedEnvironment(autoescape=True)


class MailTemplateError(Exception):
    """自定义模板无法编译或渲染。"""


def default_template() -> str:
    """内置的默认 HTML 模板源码。"""
    return resources.files(DEFAULT_TEMPLATE_PACKAGE).joinpath(DEFAULT_TEMPLATE_NAME).read_text(encoding="utf-8")


def render_template(source: str, context: Mapping[str, Any]) -> str:
    """在沙箱中渲染模板。

    Raises:
        MailTemplateError: 语法错误、访问了不允许的属性或渲染时出错。
    """
    try:
        return _environment.from_string(source).render(**context)
    except TemplateError as exc:
        line = getattr(exc, "lineno", None)
        where = f"第 {line} 行：" if line else ""
        raise MailTemplateError(f"{where}{exc.message or type(exc).__name__}") from exc


def source_speakers(ordered: Sequence[RawMessage]) -> dict[int, str]:
    """来源消息 id 到发言人显示名：每个群里最早发言的是发起人；有昵称用昵称，没有则用代称。"""
    by_group: dict[int, list[RawMessage]] = {}
    for message in ordered:
        by_group.setdefault(message.group_id, []).append(message)
    speakers: dict[int, str] = {}
    for messages in by_group.values():
        labels = speaker_labels(messages, messages[0].sender_id)
        speakers.update({message.id: labels[message.sender_id] for message in messages})
    return speakers


def _time(millis: int | None, tz: ZoneInfo) -> str:
    return to_local(millis, tz).strftime(DATETIME_DISPLAY_FORMAT) if millis is not None else EMPTY_VALUE


def item_view(
    item: NoticeItem,
    kind: NotifyKind,
    kind_label: str,
    sources: Sequence[RawMessage],
    group_names: Mapping[int, str],
    tz: ZoneInfo,
) -> dict[str, Any]:
    """把事务整理成模板可用的纯数据。来源原文已脱敏，不含 QQ 号与群号。"""
    ordered = sorted(sources, key=lambda message: (message.sent_at, message.id))
    speakers = source_speakers(ordered)
    first_sender_by_group: dict[int, int] = {}
    for message in ordered:
        first_sender_by_group.setdefault(message.group_id, message.sender_id)
    fields = [("开始", _time(item.start_at, tz)), ("截止", _time(item.deadline_at, tz))]
    fields += [("地点", item.location or EMPTY_VALUE), ("需要做", item.action_required or EMPTY_VALUE)]
    return {
        "id": item.id,
        "kind": kind_label,
        "kind_color": KIND_COLORS[kind],
        "title": item.title,
        "category": label(item.category),
        "summary": item.summary or "",
        "fields": fields,
        "start": fields[0][1],
        "deadline": fields[1][1],
        "location": fields[2][1],
        "action": fields[3][1],
        "urgency": label(item.urgency),
        "status": label(item.status),
        "confidence": f"{item.confidence:.2f}",
        "reschedule_count": item.reschedule_count,
        "sources": [
            {
                "time": _time(message.sent_at, tz),
                "group": group_names.get(message.group_id) or GROUP_FALLBACK_PREFIX + mask_id(message.group_id),
                "speaker": speakers[message.id],
                "text": mask_text(message.plain_text),
                "is_announcement": message.is_announcement,
                "is_initiator": message.sender_id == first_sender_by_group[message.group_id],
            }
            for message in ordered
        ],
    }


def sample_context(tz: ZoneInfo) -> dict[str, Any]:
    """没有真实事务时用于预览的示例数据。"""
    now = now_millis()
    start = _time(now + SAMPLE_START_OFFSET_MILLIS, tz)
    sent = _time(now, tz)
    source = {"time": sent, "group": SAMPLE_GROUP, "is_announcement": False}
    item = {
        "id": 0,
        "kind": "新通知",
        "kind_color": KIND_COLORS[NotifyKind.IMMEDIATE],
        "title": "商校访谈分组",
        "category": "活动",
        "summary": "后天中午去商校做访谈，共 8 人，讨论后改为两人一组。",
        "fields": [("开始", start), ("截止", EMPTY_VALUE), ("地点", "商校"), ("需要做", "按分组参加访谈")],
        "start": start,
        "deadline": EMPTY_VALUE,
        "location": "商校",
        "action": "按分组参加访谈",
        "urgency": "即时",
        "status": "待确认",
        "confidence": "0.80",
        "reschedule_count": 0,
        "sources": [
            {
                **source,
                "speaker": "小王（发起人）",
                "text": "后天中午记得搞访谈\n总共8个人去\n4个人一组",
                "is_initiator": True,
            },
            {**source, "speaker": "小李", "text": "要不两两分吧", "is_initiator": False},
            {**source, "speaker": "小王（发起人）", "text": "好", "is_initiator": True},
        ],
    }
    return {"heading": "新通知", "items": [item]}


TemplateProvider = Callable[[], Awaitable[str]]


class MailTemplateService:
    """渲染 HTML 邮件：优先用看板上保存的模板，出错时退回默认模板，保证邮件总能发出。"""

    def __init__(self, custom_template: TemplateProvider | None = None) -> None:
        """
        Args:
            custom_template: 返回看板上保存的模板源码，空串表示使用默认模板；None 表示总用默认模板。
        """
        self._custom_template = custom_template

    async def render(self, context: Mapping[str, Any]) -> str:
        """渲染邮件 HTML。"""
        source = await self._custom_template() if self._custom_template else ""
        if source.strip():
            try:
                return render_template(source, context)
            except MailTemplateError as exc:
                logger.warning("custom mail template failed, fallback to default: %s", exc)
        return render_template(default_template(), context)
