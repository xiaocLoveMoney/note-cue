"""HTML 邮件：默认模板、看板上自定义的模板（沙箱渲染）以及渲染所需的数据视图。

自定义模板由看板用户编辑，按不可信输入处理：用 Jinja 沙箱环境渲染并开启自动转义，
模板只能拿到这里构造的纯字典 / 字符串，访问不到任何应用对象。
渲染还有资源上限：输出长度、单次运算能产生的字符串长度、渲染时长；在专用线程池里执行，不阻塞事件循环。
"""

import asyncio
import functools
import logging
import re
import time
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from functools import lru_cache
from importlib import resources
from typing import Any, NamedTuple
from zoneinfo import ZoneInfo

from jinja2 import Template, TemplateError
from jinja2.runtime import Context
from jinja2.sandbox import ImmutableSandboxedEnvironment, safe_range
from markupsafe import Markup, escape

from note_cue.clock import now_millis, to_local
from note_cue.consts.app_consts import APP_ENV_LABEL, APP_ENV_NAME, DEFAULT_APP_ENV, ENV_BANNER_COLORS, AppEnv
from note_cue.consts.compose_consts import MANUAL_SOURCE_FIELD, MANUAL_SOURCE_LABEL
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
CRLF = "\r\n"
"""浏览器提交多行文本框时的换行；与默认模板比较前统一成 ``LF``。"""
LF = "\n"

MAX_RENDERED_LENGTH = 2_000_000
"""渲染结果的字符数上限。默认模板下几十条事务的汇总邮件也只有几百 KB。"""
MAX_TEMPLATE_NUMBER = MAX_RENDERED_LENGTH
"""模板里作为重复次数、宽度传入的整数上限，超过就不可能产出合法长度的结果。"""
RENDER_TIMEOUT_SECONDS = 2.0
"""单次渲染的时长上限。"""
RENDER_TIMEOUT_GRACE_SECONDS = 1.0
"""线程内的超时检查是协作式的，等待线程结果时多给这么久再放弃。"""
RENDER_WORKERS = 2
REPEAT_OPERATORS = frozenset({"*", "**", "%"})
FORBIDDEN_STRING_METHODS = frozenset({"format", "format_map"})
"""``str.format`` 的格式说明里能写任意宽度，模板里格式化请用 ``|format``。"""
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
PRINTF_WIDTH_PATTERN = re.compile(r"%[-#0 +]*(\d{1,32})(?:\.(\d{1,32}))?")
"""printf 风格格式串里的宽度与精度。字符类有界，不会回溯爆炸。"""

_deadline: ContextVar[float | None] = ContextVar("mail_template_deadline", default=None)
_render_executor = ThreadPoolExecutor(max_workers=RENDER_WORKERS, thread_name_prefix="mail-template")


class MailTemplateError(Exception):
    """自定义模板无法编译或渲染。"""


class TemplateBudgetError(MailTemplateError):
    """模板渲染超出输出长度或时长上限。"""


def _check_deadline() -> None:
    deadline = _deadline.get()
    if deadline is not None and time.monotonic() > deadline:
        raise TemplateBudgetError("渲染超时")


def _check_number(value: object) -> None:
    if isinstance(value, int) and not isinstance(value, bool) and abs(value) > MAX_TEMPLATE_NUMBER:
        raise TemplateBudgetError("数值过大")


def _check_printf(value: object) -> None:
    if not isinstance(value, str):
        return
    for match in PRINTF_WIDTH_PATTERN.finditer(value):
        for group in match.groups():
            if group is not None:
                _check_number(int(group))


def _bounded_range(*args: int) -> Iterator[int]:
    """沙箱的 ``range``（元素个数有上限）再加上逐个检查渲染时长，嵌套循环也停得下来。"""
    for value in safe_range(*args):
        _check_deadline()
        yield value


def _bounded_filter(function: Callable[..., Any]) -> Callable[..., Any]:
    """包装过滤器：整数参数（宽度、次数）有上限，格式串里的宽度也有上限。"""

    @functools.wraps(function)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        _check_deadline()
        for value in (*args, *kwargs.values()):
            _check_number(value)
            _check_printf(value)
        return function(*args, **kwargs)

    return wrapper


class BoundedSandboxedEnvironment(ImmutableSandboxedEnvironment):
    """在不可变沙箱之上限制资源：重复运算、方法调用的整数参数、``str.format``。"""

    intercepted_binops = REPEAT_OPERATORS

    def call_binop(self, context: Context, operator: str, left: Any, right: Any) -> Any:
        """``*`` ``**`` ``%`` 先检查操作数，避免一个表达式就分配几百 MB。

        Raises:
            TemplateBudgetError: 操作数过大。
        """
        _check_deadline()
        _check_number(left)
        _check_number(right)
        if operator == "*" and isinstance(left, int | float) and isinstance(right, int | float):
            return super().call_binop(context, operator, left, right)
        if operator == "*":
            size = len(left) * right if isinstance(right, int) else len(right) * left
            if size > MAX_RENDERED_LENGTH:
                raise TemplateBudgetError("重复后的内容过长")
        if operator == "%":
            _check_printf(left)
        return super().call_binop(context, operator, left, right)

    def is_safe_attribute(self, obj: Any, attr: str, value: Any) -> bool:
        """在沙箱规则之外禁止 ``str.format`` / ``str.format_map``。"""
        if isinstance(obj, str) and attr in FORBIDDEN_STRING_METHODS:
            return False
        return super().is_safe_attribute(obj, attr, value)

    def call(self, __context: Context, __obj: Any, *args: Any, **kwargs: Any) -> Any:
        """方法调用（如 ``ljust`` ``center`` ``zfill``）的整数参数有上限。

        Raises:
            TemplateBudgetError: 参数过大或渲染超时。
        """
        _check_deadline()
        for value in (*args, *kwargs.values()):
            _check_number(value)
        return super().call(__context, __obj, *args, **kwargs)


_environment = BoundedSandboxedEnvironment(autoescape=True)
_environment.globals["range"] = _bounded_range
_environment.filters = {name: _bounded_filter(function) for name, function in _environment.filters.items()}


@lru_cache(maxsize=1)
def default_template() -> str:
    """内置的默认 HTML 模板源码。"""
    return resources.files(DEFAULT_TEMPLATE_PACKAGE).joinpath(DEFAULT_TEMPLATE_NAME).read_text(encoding="utf-8")


@lru_cache(maxsize=COMPILED_TEMPLATE_CACHE_SIZE)
def _compile(source: str) -> Template:
    return _environment.from_string(source)


def _render_bounded(source: str, context: Mapping[str, Any]) -> str:
    parts: list[str] = []
    length = 0
    for chunk in _compile(source).generate(**context):
        length += len(chunk)
        if length > MAX_RENDERED_LENGTH:
            raise TemplateBudgetError("渲染结果过长")
        _check_deadline()
        parts.append(chunk)
    return "".join(parts)


def render_template(source: str, context: Mapping[str, Any]) -> str:
    """在沙箱中同步渲染模板，输出长度与时长有上限。在事件循环里请用 ``render_template_async``。

    Raises:
        MailTemplateError: 语法错误、访问了不允许的属性、渲染时出错、超出长度或时长上限。
    """
    token = _deadline.set(time.monotonic() + RENDER_TIMEOUT_SECONDS)
    try:
        return _render_bounded(source, context)
    except MailTemplateError:
        raise
    except TemplateError as exc:
        line = getattr(exc, "lineno", None)
        where = f"第 {line} 行：" if line else ""
        raise MailTemplateError(f"{where}{exc.message or type(exc).__name__}") from exc
    except Exception as exc:
        # 用户写的模板在渲染时可以抛出任意异常（除零、类型错误、递归过深……），
        # 统一转成模板错误，调用方才能退回默认模板而不是把整次推送弄丢
        raise MailTemplateError(f"{type(exc).__name__}: {exc}") from exc
    finally:
        _deadline.reset(token)


async def render_template_async(source: str, context: Mapping[str, Any]) -> str:
    """在专用线程池里渲染模板，不阻塞事件循环；超时按模板出错处理。

    Raises:
        MailTemplateError: 同 ``render_template``，另含等待超时。
    """
    loop = asyncio.get_running_loop()
    future = loop.run_in_executor(_render_executor, render_template, source, context)
    try:
        return await asyncio.wait_for(future, RENDER_TIMEOUT_SECONDS + RENDER_TIMEOUT_GRACE_SECONDS)
    except TimeoutError as exc:
        raise TemplateBudgetError("渲染超时") from exc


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


async def render_mail_async(source: str, context: Mapping[str, Any]) -> str:
    """渲染邮件 HTML，并保证带有环境色条（见 ``insert_env_banner``）。发送与设置页预览都走这里。

    Raises:
        MailTemplateError: 同 ``render_template_async``。
    """
    return insert_env_banner(source, await render_template_async(source, context), context)


async def normalize_template_async(source: str, tz: ZoneInfo) -> str:
    """``normalize_template`` 的异步版本：试渲染放到线程池里执行。

    Raises:
        MailTemplateError: 模板无法渲染。
    """
    await render_template_async(source, sample_context(tz))
    return "" if is_default_template(source) else source


def normalize_template(source: str, tz: ZoneInfo) -> str:
    """校验待保存的模板并归一化：用示例数据试渲染；与默认模板相同时返回空串（表示使用默认）。

    Raises:
        MailTemplateError: 模板无法渲染。
    """
    render_template(source, sample_context(tz))
    return "" if is_default_template(source) else source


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

    手动新建的事务没有来源消息，``fields`` 末尾多一项「来源：手动新建」。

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
    if item.group_id is None:
        view["fields"].append((MANUAL_SOURCE_FIELD, MANUAL_SOURCE_LABEL))
    return view


def mail_context(heading: str, items: Sequence[Mapping[str, Any]], env: AppEnv) -> dict[str, Any]:
    """HTML 邮件模板的顶层上下文。

    Args:
        heading: 邮件标题。
        items: ``item_view`` 产出的事务视图。
        env: 运行环境，渲染为 ``env_label``（DEV / PROD）与 ``env_banner``（顶部色条 HTML）。
    """
    return {
        "heading": heading,
        "env_label": APP_ENV_LABEL[env],
        ENV_BANNER_VARIABLE: env_banner_html(env),
        "items": list(items),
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
    """渲染 HTML 邮件：优先用该用户在看板上保存的模板，出错时退回默认模板，保证邮件总能发出。"""

    def __init__(self, custom_template: TemplateProvider | None = None) -> None:
        """
        Args:
            custom_template: ``user_id -> 模板源码``，空串表示使用默认模板；None 表示总用默认模板。
        """
        self._custom_template = custom_template

    async def render(self, user_id: int, context: Mapping[str, Any]) -> str:
        """用该用户的模板渲染邮件 HTML；自定义模板出错、超长或超时都退回默认模板。没有引用色条的模板会自动补上环境色条。

        Raises:
            MailTemplateError: 默认模板也渲染失败（不应发生）。
        """
        source = await self._custom_template(user_id) if self._custom_template else ""
        if source.strip():
            try:
                return await render_mail_async(source, context)
            except MailTemplateError as exc:
                logger.warning("custom mail template failed, user_id=%s, fallback to default: %s", user_id, exc)
        return await render_mail_async(default_template(), context)
