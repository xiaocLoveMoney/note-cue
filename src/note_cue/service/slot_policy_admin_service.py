"""事务前台的用户管理服务：在共享的 ``UserAdminService`` 之上加 QQ 槽位不活跃策略的读取与保存。"""

from starlette.requests import Request

from note_cue.consts.auth_consts import AuditAction, Permission
from note_cue.dao.database import SessionFactory
from note_cue.manager.password_hasher import PasswordHasher
from note_cue.service.account_ports import AccountLifecycleHooks
from note_cue.service.audit_service import AuditService
from note_cue.service.system_settings_service import SlotPolicy, SystemSettingsService
from note_cue.service.totp_service import TotpService
from note_cue.service.user_admin_service import AdminActor, ResetLinkMailer, UserAdminService, load_actor


class SlotPolicyAdminService(UserAdminService):
    """事务前台的用户管理服务（单例）：共享部分加槽位策略。"""

    def __init__(
        self,
        session_factory: SessionFactory,
        hasher: PasswordHasher,
        audit: AuditService,
        totp: TotpService,
        system_settings: SystemSettingsService,
        *,
        reset_mailer: ResetLinkMailer | None = None,
        account_hooks: AccountLifecycleHooks | None = None,
    ) -> None:
        """参数含义同 ``UserAdminService``；``system_settings`` 必须是带槽位策略的前台实现。"""
        super().__init__(
            session_factory,
            hasher,
            audit,
            totp,
            system_settings,
            reset_mailer=reset_mailer,
            account_hooks=account_hooks,
        )
        self._slot_settings = system_settings

    async def get_slot_policy(self, actor: AdminActor) -> SlotPolicy:
        """QQ 槽位的不活跃策略（系统设置页展示）。

        Raises:
            AdminForbiddenError: 没有 ``system.settings``。
        """
        await load_actor(self._session_factory, actor.id, Permission.SYSTEM_SETTINGS)
        return await self._slot_settings.get_slot_policy()

    async def update_slot_policy(
        self, actor: AdminActor, idle_days: int, reclaim_days: int, request: Request | None = None
    ) -> None:
        """保存不活跃策略并写审计；与现在生效的相同时什么都不做。

        Args:
            actor: 操作者。
            idle_days: 多少天不活跃就暂停；0（关闭）或 ``MIN_SLOT_IDLE_DAYS``–``MAX_SLOT_DAYS``。
            reclaim_days: 暂停多少天后回收；0（关闭）–``MAX_SLOT_DAYS``。
            request: 用来取来源 IP 写审计。

        Raises:
            AdminForbiddenError: 没有 ``system.settings``。
            InvalidInputError: 天数越界。
        """
        actor_row = await load_actor(self._session_factory, actor.id, Permission.SYSTEM_SETTINGS)
        if await self._slot_settings.get_slot_policy() == SlotPolicy(idle_days, reclaim_days):
            return
        await self._slot_settings.set_slot_policy(idle_days, reclaim_days)
        detail = {"section": "slot_policy", "idle_days": idle_days, "reclaim_days": reclaim_days}
        await self._audit.record(AuditAction.SYSTEM_SETTINGS_UPDATE, actor=actor_row, detail=detail, request=request)
