"""槽位的 LLBot 管理口令：密文与被拒指纹存在 ``qq_slot`` 行里，每个槽位一份。

密文用系统级 ``SecretBox``。明文、密文、指纹都不进日志。
"""

import hashlib
import hmac
import logging
from collections.abc import Mapping

from note_cue.clock import now_millis
from note_cue.consts.llbot_consts import WEBUI_PASSWORD_FINGERPRINT_CONTEXT, WebuiPasswordSlot, WebuiPasswordSource
from note_cue.dao import qq_slot_dao
from note_cue.dao.database import SessionFactory
from note_cue.manager.llbot_client import StoredWebuiPassword
from note_cue.manager.secret_box import SecretBox, SecretDecryptError
from note_cue.service.errors import ServiceError

logger = logging.getLogger(__name__)


class SlotNotFoundError(ServiceError):
    """库里没有这个槽位。"""

    def __init__(self, slot_id: int) -> None:
        super().__init__(f"slot not found, slot_id={slot_id}")
        self.slot_id = slot_id


class SlotPasswordStore:
    """一个槽位的管理口令仓库，实现 ``LlbotGateway`` 需要的 ``WebuiPasswordStore`` 协议。"""

    def __init__(self, session_factory: SessionFactory, box: SecretBox, slot_id: int, fingerprint_secret: str) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            box: 系统级 ``SecretBox``。
            slot_id: 槽位编号。
            fingerprint_secret: 计算被拒指纹的密钥，即 ``SESSION_SECRET``。
        """
        self._session_factory = session_factory
        self._box = box
        self._slot_id = slot_id
        self._fingerprint_key = fingerprint_secret.encode("utf-8")

    async def load_llbot_password(self) -> StoredWebuiPassword:
        """库里的管理口令、来历与被拒指纹。

        密文解不开（``SESSION_SECRET`` 换过）时 ``is_unreadable`` 为真、``value`` 为空串；密文原样保留，
        只有重新填写才会覆盖。早期版本没有记录来历的口令按 note-cue 生成处理。
        """
        async with self._session_factory() as session:
            cipher, origin, stored_print, file_print = await qq_slot_dao.get_webui_password(session, self._slot_id)
        prints = {WebuiPasswordSlot.STORED: stored_print, WebuiPasswordSlot.FILE: file_print}
        rejected = {slot: value for slot, value in prints.items() if value}
        if not cipher:
            return StoredWebuiPassword(rejected=rejected)
        try:
            plain = self._box.decrypt(cipher)
        except SecretDecryptError:
            logger.warning("stored llbot webui password cannot be decrypted, slot_id=%d", self._slot_id)
            return StoredWebuiPassword(is_unreadable=True, rejected=rejected)
        is_dashboard = origin == WebuiPasswordSource.DASHBOARD
        source = WebuiPasswordSource.DASHBOARD if is_dashboard else WebuiPasswordSource.GENERATED
        return StoredWebuiPassword(value=plain, source=source, rejected=rejected)

    def fingerprint_llbot_password(self, plain: str) -> str:
        """被拒口令的指纹：以会话密钥为键的 HMAC-SHA256。

        不能直接存 SHA-256(口令)——那正是发给 LLBot 的认证凭据；HMAC 没有会话密钥就既不能认证也不能离线比对。
        """
        message = WEBUI_PASSWORD_FINGERPRINT_CONTEXT + plain.encode("utf-8")
        return hmac.new(self._fingerprint_key, message, hashlib.sha256).hexdigest()

    async def save_generated_llbot_password(self, plain: str) -> bool:
        """保存 note-cue 生成的口令；库里已有密文（包括解不开的）或没有这个槽位时不写，返回 False。"""
        async with self._session_factory() as session:
            is_saved = await qq_slot_dao.save_generated_webui_password(
                session, self._slot_id, self._box.encrypt(plain), now_millis()
            )
            await session.commit()
        if not is_saved:
            logger.warning("generated llbot webui password not stored, slot_id=%d", self._slot_id)
        return is_saved

    async def save_llbot_rejections(self, rejected: Mapping[WebuiPasswordSlot, str]) -> None:
        """覆盖保存各来源位置的被拒口令指纹；位置不在映射里表示清除。"""
        async with self._session_factory() as session:
            await qq_slot_dao.save_rejections(
                session,
                self._slot_id,
                rejected.get(WebuiPasswordSlot.STORED, ""),
                rejected.get(WebuiPasswordSlot.FILE, ""),
                now_millis(),
            )
            await session.commit()

    async def update_password(self, plain: str) -> None:
        """改用看板上填写的口令（覆盖库里原有的，包括解不开的密文），并清除库里口令的被拒记录。

        Raises:
            SlotNotFoundError: 库里没有这个槽位。
        """
        async with self._session_factory() as session:
            is_saved = await qq_slot_dao.set_webui_password(
                session, self._slot_id, self._box.encrypt(plain), WebuiPasswordSource.DASHBOARD, now_millis()
            )
            await session.commit()
        if not is_saved:
            raise SlotNotFoundError(self._slot_id)
        logger.info("llbot webui password updated, slot_id=%d", self._slot_id)

    async def clear_password(self) -> None:
        """清除库里的口令（包括解不开的密文），改用自动读取的口令文件。"""
        async with self._session_factory() as session:
            await qq_slot_dao.clear_webui_password(session, self._slot_id, now_millis())
            await session.commit()
        logger.info("llbot webui password cleared, slot_id=%d", self._slot_id)
