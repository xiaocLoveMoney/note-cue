"""管理后台的 FastAPI 应用：公共装配（``note_cue.api.web_app``）与路由注册。"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from note_cue.api import account_routes, auth_routes
from note_cue.api.web_app import configure_web_app, validate_core_secrets
from note_cue_hub.api import (
    admin_audit_routes,
    admin_invite_routes,
    admin_node_routes,
    admin_system_routes,
    admin_user_routes,
    node_routes,
)
from note_cue_hub.api.render import HubStaticFiles, build_templates, render_page
from note_cue_hub.app_context import HubContext
from note_cue_hub.consts.web_consts import HUB_SESSION_COOKIE_NAME

APP_TITLE = "note-cue hub"


async def healthz() -> dict[str, str]:
    """健康检查：只说明进程活着，不输出别的信息。"""
    return {"status": "ok"}


def create_app(context: HubContext) -> FastAPI:
    """创建管理后台应用；应用退出时关闭 ``context``。

    Raises:
        MissingConfigError: 会话密钥未配置或过短。
    """
    validate_core_secrets(context.settings)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            await context.close()

    app = FastAPI(title=APP_TITLE, docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    configure_web_app(
        app, context, cookie_name=HUB_SESSION_COOKIE_NAME, renderer=render_page, templates=build_templates(context)
    )
    app.mount("/static", HubStaticFiles(), name="static")
    app.add_api_route("/healthz", healthz, methods=["GET"])
    app.include_router(auth_routes.router)
    app.include_router(account_routes.router)
    app.include_router(node_routes.router)
    app.include_router(admin_user_routes.router)
    app.include_router(admin_invite_routes.router)
    app.include_router(admin_node_routes.router)
    app.include_router(admin_audit_routes.router)
    app.include_router(admin_system_routes.router)
    return app
