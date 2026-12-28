"""注销、删除、禁用账号时要通知的各项服务：QQ 槽位，以及学习平台在内存里的登录与同步。"""

from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.service.account_ports import AccountLifecycleHooks, AccountReleaseReason
from note_cue.service.study_account_service import StudyAccountService


class AccountReleaseHooks:
    """实现 ``AccountLifecycleHooks``：删除或禁用用户时先停学习平台的任务，其余原样交给槽位服务。"""

    def __init__(self, slots: AccountLifecycleHooks, study: StudyAccountService) -> None:
        """
        Args:
            slots: 槽位服务。
            study: 学习平台账号服务。
        """
        self._slots = slots
        self._study = study

    async def release_for_user(self, user_id: int, *, reason: AccountReleaseReason) -> None:
        """见 ``AccountLifecycleHooks.release_for_user``。"""
        await self._study.release_user(user_id)
        await self._slots.release_for_user(user_id, reason=reason)

    async def on_user_disabling(self, session: AsyncSession, user_id: int) -> None:
        """见 ``AccountLifecycleHooks.on_user_disabling``。"""
        await self._slots.on_user_disabling(session, user_id)

    async def on_user_disabled(self, user_id: int) -> None:
        """见 ``AccountLifecycleHooks.on_user_disabled``。"""
        await self._study.release_user(user_id)
        await self._slots.on_user_disabled(user_id)

    async def on_owner_transferred(self, from_user_id: int, to_user_id: int) -> None:
        """见 ``AccountLifecycleHooks.on_owner_transferred``。"""
        await self._slots.on_owner_transferred(from_user_id, to_user_id)
