"""组装管理后台：按配置创建数据库与各层服务。"""

from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncEngine

from note_cue.api.security import client_ip
from note_cue.dao.database import SessionFactory, create_engine, create_session_factory
from note_cue.manager.password_hasher import PasswordHasher
from note_cue.manager.secret_box import SecretBox
from note_cue.service.audit_service import AuditService
from note_cue.service.auth_service import AuthService
from note_cue.service.core_system_settings import CoreSystemSettingsService
from note_cue.service.invite_service import InviteService
from note_cue.service.totp_service import TotpService
from note_cue.service.user_admin_service import UserAdminService
from note_cue_hub.config import HubSettings
from note_cue_hub.consts.web_consts import HUB_TOTP_ISSUER
from note_cue_hub.service.account_hooks import HubAccountHooks
from note_cue_hub.service.hub_account_data_service import HubAccountDataService


@dataclass(slots=True)
class HubContext:
    """管理后台全部服务的容器；满足共用路由要求的 ``AccountContext`` 协议。"""

    settings: HubSettings
    engine: AsyncEngine
    session_factory: SessionFactory
    secret_box: SecretBox
    password_hasher: PasswordHasher
    system_settings: CoreSystemSettingsService
    audit: AuditService
    auth: AuthService
    totp: TotpService
    account_data: HubAccountDataService
    user_admin: UserAdminService
    invites: InviteService

    async def close(self) -> None:
        """释放数据库连接。"""
        await self.engine.dispose()


def build_context(settings: HubSettings) -> HubContext:
    """组装管理后台；不访问数据库。

    Args:
        settings: 配置。
    """
    engine = create_engine(settings.database_url)
    session_factory = create_session_factory(engine)
    box = SecretBox(settings.session_secret.get_secret_value())
    hasher = PasswordHasher()
    system_settings = CoreSystemSettingsService(session_factory, settings, box)
    audit = AuditService(session_factory, client_ip)
    totp = TotpService(session_factory, box, audit, issuer=HUB_TOTP_ISSUER)
    auth = AuthService(session_factory, hasher, audit, system_settings, totp, public_base_url=settings.public_base_url)
    user_admin = UserAdminService(
        session_factory, hasher, audit, totp, system_settings, reset_mailer=auth, account_hooks=HubAccountHooks()
    )
    return HubContext(
        settings=settings,
        engine=engine,
        session_factory=session_factory,
        secret_box=box,
        password_hasher=hasher,
        system_settings=system_settings,
        audit=audit,
        auth=auth,
        totp=totp,
        account_data=HubAccountDataService(session_factory, hasher, audit, totp),
        user_admin=user_admin,
        invites=InviteService(session_factory, audit),
    )
