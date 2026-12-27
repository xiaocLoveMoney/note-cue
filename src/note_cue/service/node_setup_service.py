"""节点模式下首次建管理员：用安装时显示的开通码给 owner 占位账号写入用户名、邮箱与口令。

迁移插入的 owner 占位行没有口令；节点的 ``.env`` 不配 ``OWNER_*`` 与 ``DASHBOARD_PASSWORD``，启动初始化会原样留着它。
没有开通码的话，谁先打开网址谁就成了管理员。
"""

import hmac
import logging
from dataclasses import dataclass, field
from enum import StrEnum

from sqlalchemy.exc import IntegrityError
from starlette.requests import Request

from note_cue.clock import now_millis
from note_cue.config import Settings
from note_cue.consts.auth_consts import USERNAME_PATTERN, AuditAction
from note_cue.dao import user_dao
from note_cue.dao.database import SessionFactory
from note_cue.dao.errors import DAOError
from note_cue.manager.password_hasher import PasswordHasher, token_digest
from note_cue.model.account_orm import AppUser
from note_cue.service.audit_service import AuditService
from note_cue.service.auth_service import email_problem, new_plain_problem

logger = logging.getLogger(__name__)


class SetupResult(StrEnum):
    """创建管理员的结果。"""

    CREATED = "created"
    CLOSED = "closed"
    """owner 已经有口令（别人先完成了）。"""
    IDENTITY_TAKEN = "identity_taken"
    """用户名或邮箱已被别的账号占用。"""


@dataclass(frozen=True, slots=True)
class OwnerInput:
    """创建管理员的表单，用户名与邮箱已去空白、转小写。"""

    username: str
    email: str
    plain: str = field(repr=False)
    """口令明文。"""


@dataclass(frozen=True, slots=True)
class SetupOutcome:
    """创建管理员的结果；``owner`` 只在成功时非空。"""

    result: SetupResult
    owner: AppUser | None = None


def validate_owner_input(form: OwnerInput, confirm: str) -> str | None:
    """表单的格式校验；合格返回 None，否则返回给用户看的提示。"""
    if not USERNAME_PATTERN.fullmatch(form.username):
        return "用户名只能用 3–32 位小写字母、数字或下划线"
    return email_problem(form.email) or new_plain_problem(form.plain, confirm)


class NodeSetupService:
    """首次建管理员（单例）。"""

    def __init__(
        self, session_factory: SessionFactory, settings: Settings, hasher: PasswordHasher, audit: AuditService
    ) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            settings: 配置，取 ``node_mode`` 与 ``setup_code_hash``。
            hasher: 口令哈希器。
            audit: 审计服务。
        """
        self._session_factory = session_factory
        self._code_hash = settings.setup_code_hash.get_secret_value() if settings.node_mode else ""
        self._hasher = hasher
        self._audit = audit

    async def is_available(self) -> bool:
        """现在能不能用：节点模式、配了开通码摘要，且 owner 还没有口令。

        Raises:
            DAOError: 读库失败。
        """
        if not self._code_hash:
            return False
        async with self._session_factory() as session:
            owner = await user_dao.get_owner(session)
        return owner is not None and not owner.password_hash

    def is_code_valid(self, code: str) -> bool:
        """开通码对不对：比较 SHA-256 摘要，耗时与内容无关。没有启用时一律不对。"""
        return bool(self._code_hash) and hmac.compare_digest(token_digest(code), self._code_hash)

    async def create_owner(self, form: OwnerInput, request: Request | None = None) -> SetupOutcome:
        """写入 owner 的用户名、邮箱与口令。调用方已核对开通码、校验过格式。

        用带条件的 UPDATE，并发提交只有一个成功；审计在同一事务里。

        Raises:
            DAOError: 读写库失败。
        """
        if not self._code_hash:
            return SetupOutcome(SetupResult.CLOSED)
        hashed = await self._hasher.hash_async(form.plain)
        async with self._session_factory() as session:
            try:
                is_claimed = await user_dao.initialize_owner(
                    session, username=form.username, email=form.email, password_hash=hashed, now=now_millis()
                )
            except DAOError as e:
                await session.rollback()
                if isinstance(e.__cause__, IntegrityError):
                    return SetupOutcome(SetupResult.IDENTITY_TAKEN)
                raise
            owner = await user_dao.get_owner(session) if is_claimed else None
            if owner is None:
                await session.rollback()
                return SetupOutcome(SetupResult.CLOSED)
            await self._audit.record_in(session, AuditAction.OWNER_SETUP, actor=owner, request=request)
            await session.commit()
        logger.info("node owner created through setup page, user_id=%s", owner.id)
        return SetupOutcome(SetupResult.CREATED, owner)
