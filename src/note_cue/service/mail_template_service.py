"""HTML 邮件：默认模板、看板上自定义的模板（沙箱渲染）以及渲染所需的数据视图。

自定义模板由看板用户编辑，按不可信输入处理：用 Jinja 沙箱环境渲染并开启自动转义，
模板只能拿到这里构造的纯字典 / 字符串，访问不到任何应用对象。
"""

import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from functools import lru_cache
from importlib import resources
from typing import Any, NamedTuple
from zoneinfo import ZoneInfo

from jinja2 import Template, TemplateError
from jinja2.sandbox import ImmutableSandboxedEnvironment

from note_cue.clock import now_millis, to_local
from note_cue.consts.item_consts import ItemCategory, ItemStatus, Urgency
from note_cue.consts.message_consts import SPEAKER_INITIATOR
from note_cue.consts.notify_consts import MAIL_EMPTY_VALUE, MAIL_KIND_LABEL, NotifyKind
from note_cue.consts.web_consts import DATETIME_DISPLAY_FORMAT
from note_cue.labels import label
from note_cue.model.orm import NoticeItem, RawMessage
from note_cue.service.aggregate_service import speaker_labels
from note_cue.service.sanitizer import mask_id, mask_text

logger = logging.getLogger(__name__)

DEFAULT_TEMPLATE_PACKAGE = "note_cue.service.mail_templates"
DEFAULT_TEMPLATE_NAME = "notice.html"
FIELD_LABELS = ("开始", "截止", "地点", "需要做")
COMPILED_TEMPLATE_CACHE_SIZE = 4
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


@lru_cache(maxsize=1)
def default_template() -> str:
    """内置的默认 HTML 模板源码。"""
    return resources.files(DEFAULT_TEMPLATE_PACKAGE).joinpath(DEFAULT_TEMPLATE_NAME).read_text(encoding="utf-8")


@lru_cache(maxsize=COMPILED_TEMPLATE_CACHE_SIZE)
def _compile(source: str) -> Template:
    return _environment.from_string(source)


def render_template(source: str, context: Mapping[str, Any]) -> str:
    """在沙箱中渲染模板。

    Raises:
        MailTemplateError: 语法错误、访问了不允许的属性或渲染时出错。
    """
    try:
        return _compile(source).render(**context)
    except TemplateError as exc:
        line = getattr(exc, "lineno", None)
        where = f"第 {line} 行：" if line else ""
        raise MailTemplateError(f"{where}{exc.message or type(exc).__name__}") from exc
    except Exception as exc:
        # 用户写的模板在渲染时可以抛出任意异常（除零、类型错误、递归过深……），
        # 统一转成模板错误，调用方才能退回默认模板而不是把整次推送弄丢
        raise MailTemplateError(f"{type(exc).__name__}: {exc}") from exc


def normalize_template(source: str, tz: ZoneInfo) -> str:
    """校验待保存的模板并归一化：用示例数据试渲染；与默认模板相同时返回空串（表示使用默认）。

    Raises:
        MailTemplateError: 模板无法渲染。
    """
    render_template(source, sample_context(tz))
    return "" if source.strip() == default_template().strip() else source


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

    Args:
        sources: 来源消息，须已按 ``sort_sources`` 排序。
    """
    speakers = source_speakers(sources)
    return {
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


def sample_context(tz: ZoneInfo) -> dict[str, Any]:
    """没有真实事务时用于预览的示例数据。"""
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
    return {"heading": heading, "items": [item]}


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
