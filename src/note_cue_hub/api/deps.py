"""Web 层公共依赖：应用容器。"""

from fastapi import Request

from note_cue_hub.app_context import HubContext


def get_context(request: Request) -> HubContext:
    """取出挂在 app.state 上的应用容器。"""
    return request.app.state.context
