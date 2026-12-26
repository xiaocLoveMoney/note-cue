"""管理后台的 FastAPI 应用：公共装配（``note_cue.api.web_app``）与路由注册。"""

import hashlib
import hmac
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from note_cue.api import account_routes, auth_routes
from note_cue.api.web_app import configure_web_app, validate_core_secrets
from note_cue_hub.api import (
    admin_audit_routes,
    admin_invite_routes,
    admin_node_routes,
    admin_overview_routes,
    admin_release_routes,
    admin_system_routes,
    admin_user_routes,
    node_api_routes,
    node_routes,
)
from note_cue_hub.api.render import HubStaticFiles, build_templates, render_page
from note_cue_hub.app_context import HubContext
from note_cue_hub.consts.web_consts import HUB_SESSION_COOKIE_NAME, HUB_SESSION_SECRET_INFO

APP_TITLE = "note-cue hub"


def hub_session_secret(master: str) -> str:
    """会话 Cookie 的签名密钥，由 ``SESSION_SECRET`` 派生。

    部署者把两个应用配成同一个 ``SESSION_SECRET`` 时，前台签出的 Cookie 在这里也通不过验签。

    Args:
        master: ``SESSION_SECRET`` 的值。
    """
    return hmac.new(master.encode("utf-8"), HUB_SESSION_SECRET_INFO, hashlib.sha256).hexdigest()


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
        app,
        context,
        cookie_name=HUB_SESSION_COOKIE_NAME,
        session_secret=hub_session_secret(context.settings.session_secret.get_secret_value()),
        renderer=render_page,
        templates=build_templates(context),
    )
    app.mount("/static", HubStaticFiles(), name="static")
    app.add_api_route("/healthz", healthz, methods=["GET"])
    app.include_router(auth_routes.router)
    app.include_router(account_routes.router)
    app.include_router(node_routes.router)
    app.state.node_api_limiters = node_api_routes.NodeApiLimiters()
    app.include_router(node_api_routes.router)
    app.include_router(admin_overview_routes.router)
    app.include_router(admin_user_routes.router)
    app.include_router(admin_invite_routes.router)
    app.include_router(admin_node_routes.router)
    app.include_router(admin_release_routes.router)
    app.include_router(admin_audit_routes.router)
    app.include_router(admin_system_routes.router)
    return app
