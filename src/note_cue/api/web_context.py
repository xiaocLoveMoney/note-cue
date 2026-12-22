"""路由从 ``app.state.context`` 取应用容器时依赖的协议。共用的路由与安全代码只认这里的字段，不认识具体应用。"""

from typing import Protocol

from fastapi import Request

from note_cue.config_base import WebSettings
from note_cue.dao.database import SessionFactory
from note_cue.service.account_ports import AccountDataPort
from note_cue.service.audit_service import AuditService
from note_cue.service.auth_service import AuthService
from note_cue.service.core_system_settings import CoreSystemSettingsService
from note_cue.service.totp_service import TotpService


class WebContext(Protocol):
    """任何 Web 应用的容器都有的部分：登录态、来源地址判断只用到它。"""

    @property
    def settings(self) -> WebSettings:
        """公共配置。"""
        ...

    @property
    def session_factory(self) -> SessionFactory:
        """数据库会话工厂。"""
        ...


class AccountContext(WebContext, Protocol):
    """登录、注册与账号页（``auth_routes``、``account_routes``）用到的服务。"""

    @property
    def auth(self) -> AuthService:
        """认证服务。"""
        ...

    @property
    def totp(self) -> TotpService:
        """二步验证服务。"""
        ...

    @property
    def account_data(self) -> AccountDataPort:
        """数据导出与注销。"""
        ...

    @property
    def system_settings(self) -> CoreSystemSettingsService:
        """系统设置（SMTP、注册开关）。"""
        ...

    @property
    def audit(self) -> AuditService:
        """审计服务。"""
        ...


def get_web_context(request: Request) -> WebContext:
    """取出挂在 app.state 上的应用容器，只当作 ``WebContext`` 用。"""
    return request.app.state.context


def get_account_context(request: Request) -> AccountContext:
    """取出挂在 app.state 上的应用容器，当作 ``AccountContext`` 用。"""
    return request.app.state.context
