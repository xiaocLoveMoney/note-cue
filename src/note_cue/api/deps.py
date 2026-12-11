"""Web 层公共依赖：应用容器、模板、时间格式化。"""

from pathlib import Path

from fastapi import Request
from fastapi.templating import Jinja2Templates

from note_cue.app_context import AppContext
from note_cue.clock import to_local
from note_cue.consts.item_consts import ItemStatus, Urgency
from note_cue.consts.notify_consts import NotifyResult
from note_cue.consts.setting_consts import SecretSource
from note_cue.consts.web_consts import DATETIME_DISPLAY_FORMAT, DATETIME_INPUT_FORMAT
from note_cue.labels import kind_label, label, sort_label

TEMPLATE_DIR = Path(__file__).parent / "templates"
STATIC_DIR = Path(__file__).parent / "static"
ID_VISIBLE_DIGITS = 4
EMPTY_DISPLAY = "—"
EMAIL_SEPARATOR = "@"
EMAIL_MASK = "***"
DEFAULT_BADGE_VARIANT = "outline"
BADGE_VARIANTS: dict[str, str] = {
    Urgency.IMMEDIATE: "destructive",
    Urgency.DIGEST: "warning",
    ItemStatus.PENDING: "secondary",
    ItemStatus.CONFIRMED: "success",
    NotifyResult.SENT: "success",
    NotifyResult.FAILED: "destructive",
    SecretSource.DASHBOARD: "success",
    SecretSource.ENV: "secondary",
    SecretSource.UNSET: "warning",
    SecretSource.UNREADABLE: "destructive",
}
"""枚举值对应的 ProtoKit 徽章样式；未列出的用描边样式。"""


def mask_email(value: str) -> str:
    """邮箱脱敏：只保留首字符与域名，如 ``a***@example.com``。"""
    name, separator, domain = value.partition(EMAIL_SEPARATOR)
    if not separator or not name:
        return EMAIL_MASK
    return f"{name[0]}{EMAIL_MASK}{EMAIL_SEPARATOR}{domain}"


def badge_variant(value: str | None) -> str:
    """枚举值对应的徽章样式名。"""
    return BADGE_VARIANTS.get(value or "", DEFAULT_BADGE_VARIANT)


def get_context(request: Request) -> AppContext:
    """取出挂在 app.state 上的应用容器。"""
    return request.app.state.context


def build_templates(context: AppContext) -> Jinja2Templates:
    """创建模板引擎（Jinja2 默认对 .html 自动转义）并注册过滤器。"""
    templates = Jinja2Templates(directory=str(TEMPLATE_DIR))
    tz = context.settings.tz

    def display_time(millis: int | None) -> str:
        return to_local(millis, tz).strftime(DATETIME_DISPLAY_FORMAT) if millis is not None else EMPTY_DISPLAY

    def input_time(millis: int | None) -> str:
        return to_local(millis, tz).strftime(DATETIME_INPUT_FORMAT) if millis is not None else ""

    def mask_id(value: int | str) -> str:
        return f"*{str(value)[-ID_VISIBLE_DIGITS:]}"

    templates.env.filters["display_time"] = display_time
    templates.env.filters["input_time"] = input_time
    templates.env.filters["mask_id"] = mask_id
    templates.env.filters["label"] = label
    templates.env.filters["kind_label"] = kind_label
    templates.env.filters["sort_label"] = sort_label
    templates.env.filters["mask_email"] = mask_email
    templates.env.filters["badge_variant"] = badge_variant
    return templates
