"""LLBot Auth Token：按账号保存一份（加密），下发到名下的每个槽位。

目前只有接口：``push_to_slot`` 与 ``retry_pending`` 什么都不做，其余方法尚未实现。页面仍经 ``QqLoginService`` 直接
提交给槽位。各方法的约定见 ``CONTRACT-P2-multi-qq.md``「Auth Token」。
"""

from note_cue.consts.setting_consts import SecretSource
from note_cue.dao.database import SessionFactory
from note_cue.manager.secret_box import SecretBox
from note_cue.service.slot_gateways import LlbotGatewayPool


class QqTokenService:
    """Auth Token 的保存与下发（单例）。"""

    def __init__(self, session_factory: SessionFactory, box: SecretBox, gateways: LlbotGatewayPool) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            box: 全局 ``SecretBox``，按用户派生后加密 ``UserSettingKey.LLBOT_AUTH_TOKEN``。
            gateways: 槽位网关池，下发时取客户端与槽位锁。
        """
        self._session_factory = session_factory
        self._box = box
        self._gateways = gateways

    async def source(self, user_id: int) -> SecretSource:
        """该账号保存的 Token 的来源状态；不返回明文。"""
        raise NotImplementedError

    async def save(self, user_id: int, token: str) -> tuple[int, ...]:
        """保存或更换，再逐个下发到该账号的全部槽位（自己取槽位锁，不同时操作几个槽位）。

        Args:
            user_id: 账号。
            token: 已由 Web 层校验格式的 Token。

        Returns:
            没有下发成功、已标为待下发的槽位位置；全部成功时为空。
        """
        raise NotImplementedError

    async def clear(self, user_id: int) -> None:
        """只删 note-cue 里的副本；已登录的槽位里仍有文件。"""
        raise NotImplementedError

    async def push_to_slot(self, slot_id: int) -> bool:
        """把占用者保存的 Token 下发到一个槽位，失败时标为待下发、不抛异常；没有保存过时不做事。

        供 ``SlotService`` 在分配流程里、槽位通过「全新状态」校验之后调用：调用方已持有该槽位的锁，这里不取锁。

        Returns:
            是否下发成功。
        """
        return False

    async def retry_pending(self) -> int:
        """重试待下发的槽位，返回这次成功的个数；供 ``SlotService.reconcile`` 调用。

        逐个槽位自己取锁（不可重入），调用方不得持有任何一把。
        """
        return 0
