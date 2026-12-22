"""启动初始化：迁移之后由 ``main.py`` 调用，幂等。

迁移不读环境变量、不读配置文件、不做哈希，这些都放在这里：
- 第一次启动时把当前 owner 记为「初始 owner」（``app_setting.initial_owner_id``），之后不再改。部署者本人的东西
  （画像与群配置文件、``CALENDAR_TOKEN``、环境变量里的个人项、第一期的 QQ 接入）都只归这个账号，转让 owner 不会
  带走它们；该账号被删除后这些默认值不再给任何人，QQ 采集进入未绑定状态；
- owner 的用户名、邮箱仍是占位值时，用 ``OWNER_USERNAME`` / ``OWNER_EMAIL`` 覆盖；
- owner 没有口令哈希时，用 ``DASHBOARD_PASSWORD`` 生成，``must_change_password`` 保持为真；
- 初始 owner 没有画像且 ``config/profile.yaml`` 存在时导入；``config/groups.yaml`` 的群导入初始 owner（已有的不覆盖）；
- 单用户版在看板上生成过日历 token（``app_setting.calendar_token``）时，解密后把摘要转给初始 owner；在看板上关闭过
  订阅的保持关闭。没有这一行、初始 owner 也没有日历 token、且配置了 ``CALENDAR_TOKEN`` 时存它的摘要，现有订阅
  地址继续可用；
- 迁移搬过来的个人密钥（迁移时归初始 owner）仍是全局密钥加密的，这里改用 ``SecretBox.for_user`` 重新加密。
"""

import logging

from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.clock import now_millis
from note_cue.config import Settings
from note_cue.config_loader import load_groups, load_profile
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
from note_cue.consts.setting_consts import USER_SECRET_SETTING_KEYS, SystemSettingKey
from note_cue.dao import app_setting_dao, group_dao, profile_dao, user_dao, user_setting_dao
from note_cue.dao.database import SessionFactory
from note_cue.manager.password_hasher import PasswordHasher, token_digest
from note_cue.manager.secret_box import SecretBox, SecretDecryptError
from note_cue.model.orm import AppUser

logger = logging.getLogger(__name__)

UNNAMED_GROUP = ""
"""从配置文件导入的群还不知道群名，等接入时由同步流程补上。"""


class BootstrapService:
    """启动初始化服务。"""

    def __init__(self, session_factory: SessionFactory, env: Settings, box: SecretBox, hasher: PasswordHasher) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            env: 环境变量配置。
            box: 全局 ``SecretBox``。
            hasher: 口令哈希器。
        """
        self._session_factory = session_factory
        self._env = env
        self._box = box
        self._hasher = hasher

    async def run(self) -> int | None:
        """执行全部初始化步骤（幂等）。

        Returns:
            初始 owner（部署者本人）的用户 id；该账号已被删除时返回 None。

        Raises:
            ConfigFileError: ``profile.yaml`` / ``groups.yaml`` 存在但格式错误。
        """
        now = now_millis()
        async with self._session_factory() as session:
            owner = await user_dao.get_owner(session) or await self._insert_owner(session, now)
            await self._apply_identity(session, owner, now)
            await self._apply_password(session, owner, now)
            operator = await self._initial_owner(session, owner.id, now)
            if operator is not None:
                await self._import_profile(session, operator.id, now)
                await self._import_groups(session, operator.id, now)
                await self._apply_calendar_token(session, operator, now)
                await self._reencrypt_owner_secrets(session, operator.id, now)
            await session.commit()
            return None if operator is None else operator.id

    @staticmethod
    async def _initial_owner(session: AsyncSession, owner_id: int, now: int) -> AppUser | None:
        """初始 owner 的账号行：第一次启动时记下当前 owner，之后按记下的 id 取；账号已删除返回 None。"""
        await app_setting_dao.insert_if_absent(session, SystemSettingKey.INITIAL_OWNER_ID, str(owner_id), now)
        initial_id = await app_setting_dao.get_initial_owner_id(session)
        operator = None if initial_id is None else await user_dao.get_user(session, initial_id)
        if operator is None:
            logger.warning("initial owner account no longer exists; env defaults and QQ ingest stay unbound")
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
                "owner has no password and DASHBOARD_PASSWORD is empty; set it in .env and restart to log in"
            )
            return
        digest = await self._hasher.hash_async(plain)
        await user_dao.update_password_hash(session, owner.id, digest, must_change_password=True, now=now)
        logger.info("owner password hash initialized from DASHBOARD_PASSWORD, user_id=%s", owner.id)

    async def _import_profile(self, session: AsyncSession, owner_id: int, now: int) -> None:
        path = self._env.profile_path
        if not path.exists() or await profile_dao.get_profile(session, owner_id) is not None:
            return
        if await profile_dao.insert_if_absent(session, owner_id, load_profile(path), now):
            logger.info("owner profile imported from %s", path)

    async def _import_groups(self, session: AsyncSession, owner_id: int, now: int) -> None:
        path = self._env.groups_path
        if not path.exists():
            return
        imported = 0
        for rule in load_groups(path).groups:
            is_new = await group_dao.insert_if_absent(
                session, owner_id, rule.group_id, name=UNNAMED_GROUP, note=rule.note, tier=rule.tier.value, now=now
            )
            imported += int(is_new)
        if imported:
            logger.info("imported %s groups for owner from %s", imported, path)

    async def _apply_calendar_token(self, session: AsyncSession, owner: AppUser, now: int) -> None:
        stored = await app_setting_dao.get_value(session, SystemSettingKey.LEGACY_CALENDAR_TOKEN)
        if stored is not None:
            await self._transfer_calendar_token(session, owner, stored, now)
            return
        plain = self._env.calendar_token.get_secret_value()
        if owner.calendar_token_hash or not plain:
            return
        await user_dao.set_calendar_token_hash(session, owner.id, token_digest(plain), now)
        logger.info("owner calendar token digest initialized from CALENDAR_TOKEN")

    async def _transfer_calendar_token(self, session: AsyncSession, owner: AppUser, stored: str, now: int) -> None:
        """把单用户版入库的日历 token（密文）转成初始 owner 的摘要；``stored`` 为空串表示已转过或关闭了订阅。"""
        if not stored:
            return
        if not owner.calendar_token_hash:
            try:
                plain = self._box.decrypt(stored)
            except SecretDecryptError:
                # 密文留在库里：SESSION_SECRET 配错时改回来重启即可恢复
                logger.warning(
                    "stored calendar token unreadable with current SESSION_SECRET; reset it on the settings page"
                )
                return
            if plain:
                await user_dao.set_calendar_token_hash(session, owner.id, token_digest(plain), now)
        await app_setting_dao.upsert_value(session, SystemSettingKey.LEGACY_CALENDAR_TOKEN, "", now)
        logger.info("calendar token digest transferred from single-user settings, user_id=%s", owner.id)

    async def _reencrypt_owner_secrets(self, session: AsyncSession, owner_id: int, now: int) -> None:
        """迁移前的密文是全局密钥加密的：按用户密钥解不开、全局密钥解得开的，改用按用户密钥重新加密。"""
        user_box = self._box.for_user(owner_id)
        stored = await user_setting_dao.list_values(session, owner_id, USER_SECRET_SETTING_KEYS)
        for key, token in stored.items():
            if not token or _can_decrypt(user_box, token):
                continue
            try:
                plain = self._box.decrypt(token)
            except SecretDecryptError:
                logger.warning("owner secret unreadable with both keys, key=%s; re-enter it on the settings page", key)
                continue
            await user_setting_dao.upsert_value(session, owner_id, key, user_box.encrypt(plain), now)
            logger.info("owner secret re-encrypted with per-user key, key=%s", key)


def _can_decrypt(box: SecretBox, token: str) -> bool:
    try:
        box.decrypt(token)
    except SecretDecryptError:
        return False
    return True
