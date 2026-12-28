"""事务前台的 FastAPI 应用：启动校验、公共装配（``web_app``）与路由注册。"""

from fastapi import FastAPI

from note_cue.api import (
    account_routes,
    admin_routes,
    auth_routes,
    calendar_page_routes,
    calendar_routes,
    compose_routes,
    group_routes,
    health_routes,
    item_routes,
    node_setup_routes,
    node_update_routes,
    panel_routes,
    qq_device_routes,
    qq_routes,
    quota_routes,
    settings_routes,
    study_routes,
)
from note_cue.api.deps import STATIC_DIR, build_templates
from note_cue.api.node_common import NodePageNotFoundError, on_node_page_not_found
from note_cue.api.render import render_page
from note_cue.api.web_app import (
    CachedStaticFiles,
    configure_web_app,
    validate_core_secrets,
    validate_optional_secret,
)
from note_cue.app_context import AppContext
from note_cue.consts.web_consts import SESSION_COOKIE_NAME

APP_TITLE = "note-cue"


def validate_web_secrets(context: AppContext) -> None:
    """会话密钥必须配置且足够长；看板口令与日历 token 可以为空，非空时同样要足够长。

    多用户后 ``DASHBOARD_PASSWORD`` 只用来在首次启动时生成 owner 的口令哈希，``CALENDAR_TOKEN`` 只用来
    保留 owner 现有的订阅地址；一旦配置就必须足够长，否则能被在线猜出来。

    Raises:
        MissingConfigError: 未配置或过短。
    """
    validate_core_secrets(context.settings)
    validate_optional_secret("CALENDAR_TOKEN", context.settings.calendar_token.get_secret_value())


def create_app(context: AppContext) -> FastAPI:
    """创建看板应用。

    Raises:
        MissingConfigError: 看板密钥未配置。
    """
    validate_web_secrets(context)
    app = FastAPI(title=APP_TITLE, docs_url=None, redoc_url=None, openapi_url=None)
    configure_web_app(
        app,
        context,
        cookie_name=SESSION_COOKIE_NAME,
        session_secret=context.settings.session_secret.get_secret_value(),
        renderer=render_page,
        templates=build_templates(context),
    )
    app.mount("/static", CachedStaticFiles(directory=str(STATIC_DIR)), name="static")
    app.include_router(health_routes.router)
    app.include_router(calendar_routes.router)
    app.include_router(auth_routes.router)
    app.include_router(account_routes.router)
    app.include_router(admin_routes.router)
    app.include_router(quota_routes.router)
    app.include_router(group_routes.router)
    app.include_router(settings_routes.router)
    app.include_router(qq_routes.router)
    app.include_router(qq_device_routes.router)
    # 要排在 item_routes 前面：那边的 /items/{item_id} 也匹配 /items/new
    app.include_router(compose_routes.router)
    app.include_router(item_routes.router)
    app.include_router(panel_routes.router)
    app.include_router(calendar_page_routes.router)
    app.include_router(study_routes.router)
    if context.settings.node_mode:
        # 其他部署没有这两个页面，不挂载就是 404
        app.add_exception_handler(NodePageNotFoundError, on_node_page_not_found)
        app.include_router(node_setup_routes.router)
        app.include_router(node_update_routes.router)
    return app
