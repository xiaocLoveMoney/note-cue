"""Web 应用的公共装配：会话、请求体上限、压缩、安全响应头、异常处理与静态文件缓存。事务前台与管理后台都用它。"""

import logging
import traceback

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.body_limit import RequestBodyLimitMiddleware
from starlette.middleware.gzip import GZipMiddleware
from starlette.middleware.sessions import SessionMiddleware
from starlette.types import Scope

from note_cue.api.security import (
    CsrfError,
    GateRedirectError,
    LoginRequiredError,
    PermissionDeniedError,
    csrf_token,
)
from note_cue.api.web_common import HTTP_FORBIDDEN, HTTP_INTERNAL_SERVER_ERROR, HTTP_SEE_OTHER, PageRenderer
from note_cue.api.web_context import WebContext
from note_cue.config_base import MissingConfigError, WebSettings
from note_cue.consts.web_consts import (
    CACHE_CONTROL_HEADER,
    CSP_HEADER,
    GZIP_MINIMUM_BYTES,
    HSTS_HEADER,
    HSTS_VALUE,
    HTML_CACHE_CONTROL,
    HTML_MEDIA_TYPE,
    LOGIN_PATH,
    MAX_REQUEST_BODY_BYTES,
    MIN_SECRET_LENGTH,
    PERMISSIONS_POLICY,
    PERMISSIONS_POLICY_HEADER,
    SECURITY_HEADERS,
    SESSION_MAX_AGE_SECONDS,
    STATIC_CACHE_CONTROL,
)

logger = logging.getLogger(__name__)

CONTENT_TYPE_HEADER = "content-type"
UNMATCHED_ROUTE = "<unmatched>"
INTERNAL_ERROR_MESSAGE = "服务器出了点问题，请稍后再试"
FORBIDDEN_MESSAGE = "没有权限访问这个页面"


class CachedStaticFiles(StaticFiles):
    """静态资源：加一个保守的 ``Cache-Control``，过期后照常用 ETag / Last-Modified 条件请求重验证。"""

    def file_response(self, *args, **kwargs) -> Response:
        """在 Starlette 的文件响应（含 304）上加缓存头。"""
        response = super().file_response(*args, **kwargs)
        response.headers[CACHE_CONTROL_HEADER] = STATIC_CACHE_CONTROL
        return response


def apply_security_headers(response: Response, *, is_https_only: bool) -> None:
    """给响应加上安全头。路由自己指定的 CSP 保留（邮件预览页用更严的一份），其余一律覆盖。

    HTML 响应不允许缓存；开启 ``WEB_HTTPS_ONLY`` 时下发 HSTS。

    Args:
        response: 待发送的响应。
        is_https_only: 是否只走 HTTPS。
    """
    route_csp = response.headers.get(CSP_HEADER)
    response.headers.update(SECURITY_HEADERS)
    response.headers[PERMISSIONS_POLICY_HEADER] = PERMISSIONS_POLICY
    if route_csp is not None:
        response.headers[CSP_HEADER] = route_csp
    if response.headers.get(CONTENT_TYPE_HEADER, "").startswith(HTML_MEDIA_TYPE):
        response.headers[CACHE_CONTROL_HEADER] = HTML_CACHE_CONTROL
    if is_https_only:
        response.headers[HSTS_HEADER] = HSTS_VALUE


def _route_template(scope: Scope) -> str:
    """日志里用路由模板而不是实际路径：``/calendar/{token}.ics`` 的实际路径里有订阅 token。"""
    route = scope.get("route")
    return getattr(route, "path", UNMATCHED_ROUTE)


def validate_core_secrets(settings: WebSettings) -> None:
    """会话密钥必须配置且足够长；``DASHBOARD_PASSWORD`` 可以为空，非空时同样要足够长（否则能被在线猜出来）。

    Raises:
        MissingConfigError: 未配置或过短。
    """
    if len(settings.session_secret.get_secret_value()) < MIN_SECRET_LENGTH:
        raise MissingConfigError(f"SESSION_SECRET must be at least {MIN_SECRET_LENGTH} characters")
    validate_optional_secret("DASHBOARD_PASSWORD", settings.dashboard_password.get_secret_value())


def validate_optional_secret(name: str, value: str) -> None:
    """可以留空的密钥：配置了就必须足够长。

    Raises:
        MissingConfigError: 非空但过短。
    """
    if value and len(value) < MIN_SECRET_LENGTH:
        raise MissingConfigError(f"{name} must be empty or at least {MIN_SECRET_LENGTH} characters")


def configure_web_app(
    app: FastAPI,
    context: WebContext,
    *,
    cookie_name: str,
    session_secret: str,
    renderer: PageRenderer,
    templates: Jinja2Templates,
) -> None:
    """给应用装上公共部分：容器与模板挂到 ``app.state``，会话、请求体上限、安全头、压缩与异常处理。

    路由与静态文件由各应用自己挂。

    Args:
        app: 刚创建的应用。
        context: 应用容器。
        cookie_name: 会话 Cookie 名。Cookie 不区分端口，同一主机上的两个应用必须用不同的名字。
        session_secret: 会话 Cookie 的签名密钥。两个应用必须不同，即使部署者误配了同一个 ``SESSION_SECRET``。
        renderer: 应用自己的页面渲染函数，``web_common.render_page`` 会调用它。
        templates: 模板引擎；必须有 ``error.html``（变量 ``message``）。
    """
    is_https_only = context.settings.web_https_only
    app.state.context = context
    app.state.page_renderer = renderer
    templates.env.globals["csrf_token"] = csrf_token
    app.state.templates = templates

    app.add_middleware(
        SessionMiddleware,
        secret_key=session_secret,
        session_cookie=cookie_name,
        max_age=SESSION_MAX_AGE_SECONDS,
        same_site="lax",
        https_only=context.settings.web_https_only,
    )

    # 请求体上限用 Starlette 自带的中间件：按 Content-Length 和实际读到的字节数双重限制，超出返回 413。
    # 放在安全头中间件里层，413 响应也带安全头（FastAPI 的 max_body_size 参数挂在最外层，413 不带安全头）
    app.add_middleware(RequestBodyLimitMiddleware, max_body_size=MAX_REQUEST_BODY_BYTES)

    @app.middleware("http")
    async def security_headers(request: Request, call_next) -> Response:
        """给每个响应加安全头，见 ``apply_security_headers``。"""
        response = await call_next(request)
        apply_security_headers(response, is_https_only=is_https_only)
        return response

    # 压缩放在安全头外层：先定好响应头再压缩正文；HTML、ICS、CSS / JS 都受益
    app.add_middleware(GZipMiddleware, minimum_size=GZIP_MINIMUM_BYTES)

    @app.exception_handler(LoginRequiredError)
    async def on_login_required(_request: Request, _exc: LoginRequiredError) -> RedirectResponse:
        """未登录或会话失效：跳到登录页。"""
        return RedirectResponse(LOGIN_PATH, status_code=HTTP_SEE_OTHER)

    @app.exception_handler(GateRedirectError)
    async def on_gate_redirect(_request: Request, exc: GateRedirectError) -> RedirectResponse:
        """登录后的强制步骤未完成（改口令、开 TOTP）：跳到对应页面。目标是代码里写定的路径。"""
        return RedirectResponse(exc.location, status_code=HTTP_SEE_OTHER)

    @app.exception_handler(PermissionDeniedError)
    async def on_permission_denied(request: Request, _exc: PermissionDeniedError) -> HTMLResponse:
        """已登录但没有权限：403 友好错误页。"""
        return templates.TemplateResponse(
            request, "error.html", {"message": FORBIDDEN_MESSAGE}, status_code=HTTP_FORBIDDEN
        )

    @app.exception_handler(CsrfError)
    async def on_csrf_error(request: Request, _exc: CsrfError) -> HTMLResponse:
        """CSRF 校验失败：403 友好错误页。"""
        logger.warning("csrf check failed, path=%s", request.url.path)
        return templates.TemplateResponse(
            request, "error.html", {"message": "页面已过期，请刷新后重试"}, status_code=HTTP_FORBIDDEN
        )

    @app.exception_handler(Exception)
    async def on_unhandled_error(request: Request, exc: Exception) -> HTMLResponse:
        """未处理异常：500 友好错误页。

        这个处理器在所有中间件外层执行，安全头要自己加。日志只记异常类型、路由模板和调用栈，
        不记异常消息和实际路径——消息里可能带 SQL 参数，路径里可能带日历 token。
        """
        stack = "".join(traceback.format_tb(exc.__traceback__))
        logger.error(
            "unhandled %s on %s %s\n%s", type(exc).__name__, request.method, _route_template(request.scope), stack
        )
        response = templates.TemplateResponse(
            request, "error.html", {"message": INTERNAL_ERROR_MESSAGE}, status_code=HTTP_INTERNAL_SERVER_ERROR
        )
        apply_security_headers(response, is_https_only=is_https_only)
        return response
