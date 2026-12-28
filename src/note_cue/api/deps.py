"""Web 层公共依赖：应用容器、模板、时间格式化。"""

from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from fastapi import Request
from fastapi.templating import Jinja2Templates

from note_cue.api.web_common import ACCOUNT_FORM_LIMITS
from note_cue.api.web_common import page_url as page_url
from note_cue.app_context import AppContext
from note_cue.clock import format_local, is_displayable, now_millis
from note_cue.consts.auth_consts import MAX_ANNOUNCEMENT_LENGTH
from note_cue.consts.item_consts import MAX_ACTION_LENGTH, MAX_LOCATION_LENGTH, MAX_TITLE_LENGTH, ItemStatus, Urgency
from note_cue.consts.llm_consts import MICRO_USD_PER_USD
from note_cue.consts.notify_consts import NotifyResult
from note_cue.consts.setting_consts import MAX_PROXY_URL_LENGTH, SecretSource
from note_cue.consts.web_consts import (
    DATETIME_DISPLAY_FORMAT,
    DATETIME_INPUT_FORMAT,
    MAX_SEARCH_LENGTH,
)
from note_cue.labels import (
    STUDY_ACCOUNT_LABELS,
    STUDY_FILTER_LABELS,
    STUDY_PLATFORM_LABELS,
    STUDY_TASK_LABELS,
    STUDY_VIEW_LABELS,
    bucket_label,
    home_label,
    inbox_sort_label,
    kind_label,
    label,
    reading_pane_label,
    scope_label,
    sort_label,
    sync_label,
)
from note_cue.service.agenda import format_moment
from note_cue.service.item_state_service import ItemStateService
from note_cue.service.sanitizer import mask_id
from note_cue.service.study_page_service import ago_text

TEMPLATE_DIR = Path(__file__).parent / "templates"
STATIC_DIR = Path(__file__).parent / "static"
EMPTY_DISPLAY = "—"
DEFAULT_BADGE_VARIANT = "outline"
CLOCK_FORMAT = "%H:%M"
SHORT_TIME_FORMAT = "%m-%d %H:%M"
"""来源消息等次要信息用的短时间，不带年份。"""
USD_DECIMAL_PLACES = 4
"""美元金额显示的小数位数。模型调用单次费用常在千分之一美元以下，两位小数会全显示成 0。"""
USD_QUANTUM = Decimal(1).scaleb(-USD_DECIMAL_PLACES)
USD_PREFIX = "$"
BADGE_VARIANTS: dict[str, str] = {
    Urgency.IMMEDIATE: "destructive",
    Urgency.DIGEST: "warning",
    ItemStatus.PENDING: "secondary",
    ItemStatus.CONFIRMED: "success",
    ItemStatus.DONE: "success",
    NotifyResult.PENDING: "warning",
    NotifyResult.SENT: "success",
    NotifyResult.FAILED: "destructive",
    SecretSource.DASHBOARD: "success",
    SecretSource.ENV: "secondary",
    SecretSource.UNSET: "warning",
    SecretSource.UNREADABLE: "destructive",
}
"""枚举值对应的徽章样式；未列出的用描边样式。"""
FORM_LIMITS: dict[str, int] = {
    **ACCOUNT_FORM_LIMITS,
    "announcement": MAX_ANNOUNCEMENT_LENGTH,
    "proxy_url": MAX_PROXY_URL_LENGTH,
    "search": MAX_SEARCH_LENGTH,
    "title": MAX_TITLE_LENGTH,
    "location": MAX_LOCATION_LENGTH,
    "action": MAX_ACTION_LENGTH,
}
"""模板里输入框的 ``maxlength``，与服务端校验用同一组常量（模板全局变量 ``form_limits``）。"""


def usd(micro_usd: int | None) -> str:
    """微美元整数换成美元金额文案，保留 4 位小数（四舍五入），如 ``12300`` → ``$0.0123``。

    Args:
        micro_usd: 金额，单位微美元；None 显示为占位符。
    """
    if micro_usd is None:
        return EMPTY_DISPLAY
    amount = (Decimal(micro_usd) / MICRO_USD_PER_USD).quantize(USD_QUANTUM, rounding=ROUND_HALF_UP)
    return f"{USD_PREFIX}{amount}"


def badge_variant(value: str | None) -> str:
    """枚举值对应的徽章样式名。"""
    return BADGE_VARIANTS.get(value or "", DEFAULT_BADGE_VARIANT)


def get_context(request: Request) -> AppContext:
    """取出挂在 app.state 上的应用容器。"""
    return request.app.state.context


def get_item_state(request: Request) -> ItemStateService:
    """已读、星标、延后的服务。它没有自己的状态，按请求创建，不进应用容器。"""
    return ItemStateService(get_context(request).session_factory)


def build_templates(context: AppContext) -> Jinja2Templates:
    """创建模板引擎（Jinja2 默认对 .html 自动转义）并注册过滤器。"""
    templates = Jinja2Templates(directory=str(TEMPLATE_DIR))
    tz = context.settings.tz

    # 下面的过滤器遇到超出可显示范围的时间（库里早年的异常数据）一律显示占位符，不让页面报错
    def display_time(millis: int | None) -> str:
        """完整本地时间，如 ``2026-12-18 14:00``；None 或时间异常显示占位符。"""
        return format_local(millis, tz, DATETIME_DISPLAY_FORMAT, EMPTY_DISPLAY)

    def input_time(millis: int | None) -> str:
        """``datetime-local`` 输入框的值；None 或时间异常为空串。"""
        return format_local(millis, tz, DATETIME_INPUT_FORMAT, "")

    def moment(millis: int | None) -> str:
        """相对今天的时间文案，如 ``今天 14:00``；None 或时间异常显示占位符。"""
        if millis is None or not is_displayable(millis):
            return EMPTY_DISPLAY
        return format_moment(millis, now_millis(), tz)

    def clock(millis: int | None) -> str:
        """只显示时分，如 ``14:00``；None 或时间异常显示占位符。"""
        return format_local(millis, tz, CLOCK_FORMAT, EMPTY_DISPLAY)

    def short_time(millis: int | None) -> str:
        """不带年份的短时间，如 ``12-18 14:00``；None 或时间异常显示占位符。"""
        return format_local(millis, tz, SHORT_TIME_FORMAT, EMPTY_DISPLAY)

    def ago(millis: int) -> str:
        """多久以前，如 ``3 分钟前``。"""
        return ago_text(millis, now_millis(), tz)

    templates.env.globals["page_url"] = page_url
    templates.env.globals["form_limits"] = FORM_LIMITS
    templates.env.globals["MICRO_USD_PER_USD"] = MICRO_USD_PER_USD
    templates.env.filters["display_time"] = display_time
    templates.env.filters["moment"] = moment
    templates.env.filters["clock"] = clock
    templates.env.filters["short_time"] = short_time
    templates.env.filters["ago"] = ago
    # 取值太通用（ok、list…），各用各的表，不并进 label
    templates.env.filters["study_platform_label"] = STUDY_PLATFORM_LABELS.__getitem__
    templates.env.filters["study_account_label"] = STUDY_ACCOUNT_LABELS.__getitem__
    templates.env.filters["study_task_label"] = STUDY_TASK_LABELS.__getitem__
    templates.env.filters["study_filter_label"] = STUDY_FILTER_LABELS.__getitem__
    templates.env.filters["study_view_label"] = STUDY_VIEW_LABELS.__getitem__
    templates.env.filters["bucket_label"] = bucket_label
    templates.env.filters["scope_label"] = scope_label
    templates.env.filters["reading_pane_label"] = reading_pane_label
    templates.env.filters["home_label"] = home_label
    templates.env.filters["input_time"] = input_time
    templates.env.filters["mask_id"] = mask_id
    templates.env.filters["label"] = label
    templates.env.filters["kind_label"] = kind_label
    templates.env.filters["sort_label"] = sort_label
    templates.env.filters["inbox_sort_label"] = inbox_sort_label
    templates.env.filters["sync_label"] = sync_label
    templates.env.filters["badge_variant"] = badge_variant
    templates.env.filters["usd"] = usd
    return templates
