"""Web 层公共依赖：应用容器、模板、时间格式化。"""

from pathlib import Path

from fastapi import Request
from fastapi.templating import Jinja2Templates

from note_cue.api.labels import label
from note_cue.app_context import AppContext
from note_cue.clock import to_local
from note_cue.consts.web_consts import DATETIME_DISPLAY_FORMAT, DATETIME_INPUT_FORMAT

TEMPLATE_DIR = Path(__file__).parent / "templates"
STATIC_DIR = Path(__file__).parent / "static"
ID_VISIBLE_DIGITS = 4
EMPTY_DISPLAY = "—"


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
    return templates
