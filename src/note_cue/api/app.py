"""FastAPI 应用：会话、CSRF、安全响应头、异常处理与路由注册。"""

import logging

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from note_cue.api import calendar_routes, dashboard_routes, health_routes
from note_cue.api.deps import STATIC_DIR, build_templates
from note_cue.api.security import CsrfError, LoginRequiredError, csrf_token
from note_cue.app_context import AppContext, MissingConfigError
from note_cue.consts.web_consts import (
    CSP_HEADER,
    MIN_SECRET_LENGTH,
    SECURITY_HEADERS,
    SESSION_COOKIE_NAME,
    SESSION_MAX_AGE_SECONDS,
)

logger = logging.getLogger(__name__)

HTTP_SEE_OTHER = 303
HTTP_FORBIDDEN = 403
APP_TITLE = "note-cue"


def validate_web_secrets(context: AppContext) -> None:
    """看板口令与会话密钥必须配置且足够长。

    Raises:
        MissingConfigError: 未配置或过短。
    """
    settings = context.settings
    for name, secret in (
        ("DASHBOARD_PASSWORD", settings.dashboard_password),
        ("SESSION_SECRET", settings.session_secret),
    ):
        if len(secret.get_secret_value()) < MIN_SECRET_LENGTH:
            raise MissingConfigError(f"{name} must be at least {MIN_SECRET_LENGTH} characters")


def create_app(context: AppContext) -> FastAPI:
    """创建看板应用。

    Raises:
        MissingConfigError: 看板密钥未配置。
    """
    validate_web_secrets(context)
    app = FastAPI(title=APP_TITLE, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.context = context
    templates = build_templates(context)
    templates.env.globals["csrf_token"] = csrf_token
    app.state.templates = templates

    app.add_middleware(
        SessionMiddleware,
        secret_key=context.settings.session_secret.get_secret_value(),
        session_cookie=SESSION_COOKIE_NAME,
        max_age=SESSION_MAX_AGE_SECONDS,
        same_site="lax",
        https_only=context.settings.web_https_only,
    )

    @app.middleware("http")
    async def security_headers(request: Request, call_next) -> Response:
        response = await call_next(request)
        # 只有 CSP 允许路由自己指定（邮件预览页用更严的一份），其余安全头一律覆盖
        route_csp = response.headers.get(CSP_HEADER)
        response.headers.update(SECURITY_HEADERS)
        if route_csp is not None:
            response.headers[CSP_HEADER] = route_csp
        return response

    @app.exception_handler(LoginRequiredError)
    async def on_login_required(_request: Request, _exc: LoginRequiredError) -> RedirectResponse:
        return RedirectResponse("/login", status_code=HTTP_SEE_OTHER)

    @app.exception_handler(CsrfError)
    async def on_csrf_error(request: Request, _exc: CsrfError) -> HTMLResponse:
        logger.warning("csrf check failed, path=%s", request.url.path)
        return templates.TemplateResponse(
            request, "error.html", {"message": "页面已过期，请刷新后重试"}, status_code=HTTP_FORBIDDEN
        )

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    app.include_router(health_routes.router)
    app.include_router(calendar_routes.router)
    app.include_router(dashboard_routes.router)
    return app
