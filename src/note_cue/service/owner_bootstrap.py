"""owner 账号的启动初始化（幂等），事务前台与管理后台共用：

- owner 的用户名、邮箱仍是占位值时，用 ``OWNER_USERNAME`` / ``OWNER_EMAIL`` 覆盖；
- owner 没有口令哈希时，用 ``DASHBOARD_PASSWORD`` 生成，``must_change_password`` 保持为真；它也为空时口令留空，
  谁也登录不了：普通部署要补上它，节点改由 ``/setup`` 用开通码写入（``service/node_setup_service.py``）；
- 第一次启动时把当前 owner 记为「初始 owner」（``app_setting.initial_owner_id``），之后不再改。
"""

import logging

from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.config_base import WebSettings
from note_cue.consts.auth_consts import (
    EMAIL_PATTERN,
    INITIAL_USER_SESSION_VERSION,
    MAX_EMAIL_LENGTH,
    OWNER_PLACEHOLDER_EMAIL,
    OWNER_PLACEHOLDER_USERNAME,
    USERNAME_PATTERN,
    Role,
    UserStatus,
)
from note_cue.consts.setting_consts import SystemSettingKey
from note_cue.dao import app_setting_dao, user_dao
from note_cue.manager.password_hasher import PasswordHasher
from note_cue.model.account_orm import AppUser

logger = logging.getLogger(__name__)


class OwnerBootstrap:
    """owner 账号初始化。写库都在调用方的事务里，由调用方提交。"""

    def __init__(self, env: WebSettings, hasher: PasswordHasher) -> None:
        """
        Args:
            env: 配置，取 ``owner_username`` ``owner_email`` ``dashboard_password``。
            hasher: 口令哈希器。
        """
        self._env = env
        self._hasher = hasher

    async def run(self, session: AsyncSession, now: int) -> AppUser | None:
        """依次执行：缺 owner 时补占位行、覆盖占位的用户名与邮箱、生成初始口令、记下初始 owner。

        Args:
            session: 调用方的会话。
            now: 当前毫秒时间戳。

        Returns:
            初始 owner（部署者本人）的账号行；该账号已被删除时返回 None。

        Raises:
            DAOError: 读写库失败。
        """
        owner = await user_dao.get_owner(session) or await self._insert_owner(session, now)
        await self._apply_identity(session, owner, now)
        await self._apply_password(session, owner, now)
        return await self._initial_owner(session, owner.id, now)

    @staticmethod
    async def _initial_owner(session: AsyncSession, owner_id: int, now: int) -> AppUser | None:
        """初始 owner 的账号行：第一次启动时记下当前 owner，之后按记下的 id 取；账号已删除返回 None。"""
        await app_setting_dao.insert_if_absent(session, SystemSettingKey.INITIAL_OWNER_ID, str(owner_id), now)
        initial_id = await app_setting_dao.get_initial_owner_id(session)
        operator = None if initial_id is None else await user_dao.get_user(session, initial_id)
        if operator is None:
            logger.warning("initial owner account no longer exists; defaults tied to it stay unbound")
        return operator

    @staticmethod
    async def _insert_owner(session: AsyncSession, now: int) -> AppUser:
        """库里没有 owner 时（例如直接 ``create_all`` 建的库）补一个与迁移相同的占位行。"""
        owner = AppUser(
            username=OWNER_PLACEHOLDER_USERNAME,
            email=OWNER_PLACEHOLDER_EMAIL,
            nickname="",
            password_hash="",
            role=Role.OWNER,
            status=UserStatus.ACTIVE,
            must_change_password=True,
            session_version=INITIAL_USER_SESSION_VERSION,
            recovery_code_hashes=[],
            gmt_create=now,
            gmt_modified=now,
        )
        logger.warning("no owner account found, inserted placeholder owner")
        return await user_dao.insert_user(session, owner)

    async def _apply_identity(self, session: AsyncSession, owner: AppUser, now: int) -> None:
        username = owner.username
        email = owner.email
        wanted_username = self._env.owner_username.strip().lower()
        wanted_email = self._env.owner_email.strip().lower()
        if username == OWNER_PLACEHOLDER_USERNAME and wanted_username:
            if USERNAME_PATTERN.fullmatch(wanted_username):
                username = wanted_username
            else:
                logger.warning("OWNER_USERNAME is invalid, keeping placeholder username")
        if email == OWNER_PLACEHOLDER_EMAIL and wanted_email:
            if len(wanted_email) <= MAX_EMAIL_LENGTH and EMAIL_PATTERN.fullmatch(wanted_email):
                email = wanted_email
            else:
                logger.warning("OWNER_EMAIL is invalid, keeping placeholder email")
        if (username, email) == (owner.username, owner.email):
            return
        await user_dao.update_identity(
            session, owner.id, username=username, email=email, nickname=owner.nickname, now=now
        )
        logger.info("owner identity initialized from environment, user_id=%s", owner.id)

    async def _apply_password(self, session: AsyncSession, owner: AppUser, now: int) -> None:
        plain = self._env.dashboard_password.get_secret_value()
        if owner.password_hash:
            return
        if not plain:
            # 没有口令的 owner 谁也登录不了，首次部署漏填时要在日志里说清楚怎么办
            logger.warning(
                "owner has no password and DASHBOARD_PASSWORD is empty; set it in .env and restart to log in, "
                "or on a self-hosted node open /setup with the setup code"
            )
            return
        digest = await self._hasher.hash_async(plain)
        await user_dao.update_password_hash(session, owner.id, digest, must_change_password=True, now=now)
        logger.info("owner password hash initialized from DASHBOARD_PASSWORD, user_id=%s", owner.id)
