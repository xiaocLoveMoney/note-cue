"""认证：注册、登录、邮箱验证、找回与重置口令、改口令、资料，以及账号类邮件。

账号邮件（验证、找回、审批结果）只用系统 SMTP（``CoreSystemSettingsService.get_smtp_config``），链接一律用配置的
``public_base_url`` 拼，不用请求的 Host 头；两者缺一时不发带链接的邮件（降级见各方法说明）。
审计与业务写操作在同一事务里提交（``AuditService.record_in``）；任何明文口令、令牌不进日志、不进审计。

防账号枚举：登录失败只返回 ``INVALID``；账号不存在时也跑一次口令哈希陪跑，耗时一致；只有口令正确之后才区分
待审核 / 已禁用 / 已拒绝。找回口令无论账号是否存在都返回同样的结果，发信交给调用方放到响应之后执行。
"""

import hmac
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from email.message import EmailMessage
from enum import StrEnum
from urllib.parse import urlencode

from sqlalchemy.exc import IntegrityError
from starlette.requests import Request

from note_cue import PRODUCT_NAME
from note_cue.clock import now_millis
from note_cue.consts.auth_consts import (
    AUTH_TOKEN_BYTES,
    AUTH_TOKEN_TTL_MILLIS,
    EMAIL_PATTERN,
    MAX_EMAIL_LENGTH,
    MAX_NICKNAME_LENGTH,
    MAX_PASSWORD_LENGTH,
    MILLIS_PER_HOUR,
    MIN_PASSWORD_LENGTH,
    USERNAME_PATTERN,
    AuditAction,
    AuthTokenPurpose,
    Role,
    UserStatus,
)
from note_cue.consts.notify_consts import MAIL_SUBJECT_TAG
from note_cue.consts.web_consts import LOGIN_ACCOUNT_KEY_UNKNOWN, LOGIN_ACCOUNT_KEY_USER
from note_cue.dao import auth_token_dao, invite_dao, user_dao
from note_cue.dao.database import SessionFactory
from note_cue.dao.errors import DAOError
from note_cue.manager import mailer
from note_cue.manager.mailer import MailError, SmtpConfig, build_plain_mail
from note_cue.manager.password_hasher import PasswordHasher, new_token, token_digest
from note_cue.model.account_orm import AppUser, AuthToken
from note_cue.service.audit_service import AuditActor, AuditService, mask_identifier
from note_cue.service.core_system_settings import CoreSystemSettingsService
from note_cue.service.totp_service import TotpService

logger = logging.getLogger(__name__)

MailSender = Callable[[SmtpConfig, EmailMessage], Awaitable[None]]
"""发信函数，缺省 ``manager.mailer.send_email``；测试注入假的发信函数。"""

VERIFY_EMAIL_PATH = "/verify-email"
RESET_PASSWORD_PATH = "/reset-password"  # noqa: S105 -- 路径，不是口令
LOGIN_LINK_PATH = "/login"
TOKEN_QUERY_KEY = "token"  # noqa: S105 -- 查询参数名，不是令牌
DETAIL_PURPOSE_KEY = "purpose"
DETAIL_IDENTIFIER_KEY = "identifier"
DETAIL_REASON_KEY = "reason"
RESET_PURPOSES: tuple[AuthTokenPurpose, ...] = (AuthTokenPurpose.PASSWORD_RESET, AuthTokenPurpose.ADMIN_RESET)
"""重置页接受的令牌：自助找回与管理员生成的重置链接。"""
RESETTABLE_STATUSES = frozenset({UserStatus.ACTIVE, UserStatus.PENDING})
"""可以自助找回口令的账号状态；已禁用、已拒绝的账号不发找回邮件。"""

MAIL_SUBJECT_PREFIX = f"{MAIL_SUBJECT_TAG} "
VERIFY_MAIL_SUBJECT = "验证你的邮箱"
VERIFY_MAIL_BODY = (
    "你好 {name}：\n\n请打开下面的链接验证邮箱（{hours} 小时内有效）：\n\n{link}\n\n"
    "如果这不是你本人的操作，忽略本邮件即可。\n"
)
RESET_MAIL_SUBJECT = "重置口令"
ADMIN_RESET_MAIL_BODY = (
    f"你好 {{name}}：\n\n站点管理员为你发起了 {PRODUCT_NAME} 登录口令重置。"
    "打开下面的链接设置新口令（{hours} 小时内有效，只能用一次）：\n\n{link}\n\n"
    "如果你没有请管理员重置口令，请联系站长。\n"
)
RESET_MAIL_BODY = (
    f"你好 {{name}}：\n\n有人（希望是你）申请重置 {PRODUCT_NAME} 的登录口令。"
    "打开下面的链接设置新口令（{hours} 小时内有效，只能用一次）：\n\n{link}\n\n"
    "如果不是你本人的操作，忽略本邮件即可，你的口令不会改变。\n"
)
APPROVED_MAIL_SUBJECT = "注册申请已通过"
APPROVED_MAIL_BODY = f"你好 {{name}}：\n\n你的 {PRODUCT_NAME} 注册申请已通过审核，现在可以登录了：\n\n{{link}}\n"
REJECTED_MAIL_SUBJECT = "注册申请未通过"
REJECTED_MAIL_BODY = (
    f"你好 {{name}}：\n\n很抱歉，你的 {PRODUCT_NAME} 注册申请没有通过审核。如有疑问请联系邀请你的人。\n"
)


class LoginResult(StrEnum):
    """口令登录的结果。"""

    SUCCESS = "success"
    TOTP_REQUIRED = "totp_required"
    """口令正确，还要验证码。"""
    INVALID = "invalid"
    """账号或口令错误（不区分是哪一个）。"""
    PENDING = "pending"
    DISABLED = "disabled"
    REJECTED = "rejected"


LOGIN_STATUS_RESULTS: dict[str, LoginResult] = {
    UserStatus.PENDING: LoginResult.PENDING,
    UserStatus.DISABLED: LoginResult.DISABLED,
    UserStatus.REJECTED: LoginResult.REJECTED,
}
"""口令正确但状态不允许登录时的结果。"""


class RegisterResult(StrEnum):
    """注册的结果。"""

    CREATED = "created"
    CLOSED = "closed"
    """系统设置里关闭了注册。"""
    INVITE_INVALID = "invite_invalid"
    """邀请码不存在、已吊销、已过期或已用完。"""
    IDENTITY_TAKEN = "identity_taken"
    """用户名或邮箱已被占用（不区分是哪一个）。"""


class ProfileResult(StrEnum):
    """修改资料的结果。"""

    SAVED = "saved"
    WRONG_CREDENTIAL = "wrong_credential"
    """改邮箱需要当前口令，口令不对。"""
    EMAIL_TAKEN = "email_taken"


class MailResult(StrEnum):
    """准备一封账号邮件的结果。"""

    SENT = "sent"
    UNAVAILABLE = "unavailable"
    """没配系统 SMTP 或 ``public_base_url``。"""
    ALREADY_VERIFIED = "already_verified"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class RegistrationInput:
    """注册表单（Web 层已做长度粗校验并把用户名、邮箱转小写，格式由 ``validate_registration`` 校验）。"""

    invite_code: str
    username: str
    email: str
    nickname: str
    plain: str
    """口令明文。"""


@dataclass(frozen=True, slots=True)
class AccountMail:
    """一封待发的账号邮件（系统 SMTP）。由调用方在响应之后交给 ``AuthService.deliver``。"""

    config: SmtpConfig
    message: EmailMessage


@dataclass(frozen=True, slots=True)
class LoginOutcome:
    """口令登录的结果；``user`` 只在口令正确时非空。"""

    result: LoginResult
    user: AppUser | None = None


@dataclass(frozen=True, slots=True)
class RegisterOutcome:
    """注册的结果；``mail`` 是要在响应之后发出的验证邮件（没有可发的为 None）。"""

    result: RegisterResult
    mail: AccountMail | None = None


def new_plain_problem(new_plain: str, confirm: str) -> str | None:
    """新口令的问题描述；合格返回 None。"""
    if len(new_plain) < MIN_PASSWORD_LENGTH:
        return f"口令至少 {MIN_PASSWORD_LENGTH} 位"
    if len(new_plain) > MAX_PASSWORD_LENGTH:
        return f"口令最长 {MAX_PASSWORD_LENGTH} 位"
    if new_plain != confirm:
        return "两次输入的口令不一致"
    return None


def email_problem(email: str) -> str | None:
    """邮箱（已转小写、去空白）的问题描述；合格返回 None。"""
    if len(email) > MAX_EMAIL_LENGTH or not EMAIL_PATTERN.fullmatch(email):
        return "邮箱格式不正确"
    return None


def validate_registration(form: RegistrationInput, confirm: str) -> str | None:
    """注册表单的格式校验；合格返回 None，否则返回给用户看的提示。"""
    if not form.invite_code.strip():
        return "请填写邀请码"
    if not USERNAME_PATTERN.fullmatch(form.username):
        return "用户名只能用 3–32 位小写字母、数字或下划线"
    problem = email_problem(form.email)
    if problem:
        return problem
    if len(form.nickname) > MAX_NICKNAME_LENGTH:
        return f"昵称最长 {MAX_NICKNAME_LENGTH} 个字符"
    return new_plain_problem(form.plain, confirm)


def _is_unique_violation(error: DAOError) -> bool:
    return isinstance(error.__cause__, IntegrityError)


def _display_name(user: AppUser) -> str:
    return user.nickname or user.username


def _ttl_hours(purpose: AuthTokenPurpose) -> int:
    return AUTH_TOKEN_TTL_MILLIS[purpose] // MILLIS_PER_HOUR


class AuthService:
    """认证服务（单例）。"""

    def __init__(
        self,
        session_factory: SessionFactory,
        hasher: PasswordHasher,
        audit: AuditService,
        system_settings: CoreSystemSettingsService,
        totp: TotpService,
        *,
        public_base_url: str = "",
        mail_sender: MailSender | None = None,
    ) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            hasher: 口令哈希器。
            audit: 审计服务。
            system_settings: 系统设置（系统 SMTP、注册开关）。
            totp: TOTP 服务。
            public_base_url: 看板对外根地址（``Settings.public_base_url``），拼邮件链接用；空串表示不发带链接的邮件。
            mail_sender: 发信函数，缺省 ``manager.mailer.send_email``。
        """
        self._session_factory = session_factory
        self._hasher = hasher
        self._audit = audit
        self._system_settings = system_settings
        self._totp = totp
        self._public_base_url = public_base_url.rstrip("/")
        self._send = mail_sender or mailer.send_email

    # ---------- 账号邮件 ----------

    def link(self, path: str, token: str | None = None) -> str:
        """站内路径对应的绝对地址（以 ``public_base_url`` 为前缀）；没配时返回相对路径。"""
        query = f"?{urlencode({TOKEN_QUERY_KEY: token})}" if token is not None else ""
        return f"{self._public_base_url}{path}{query}"

    async def _mail_config(self) -> SmtpConfig | None:
        if not self._public_base_url:
            return None
        return await self._system_settings.get_smtp_config()

    async def is_mail_available(self) -> bool:
        """账号邮件能不能发：配了系统 SMTP 且配了 ``public_base_url``。

        Raises:
            DAOError: 读系统设置失败。
        """
        return await self._mail_config() is not None

    async def deliver(self, mail: AccountMail) -> bool:
        """发出一封账号邮件；失败只记日志（不含收件人与口令），返回 False，不抛异常。"""
        try:
            await self._send(mail.config, mail.message)
        except MailError as e:
            logger.warning("account mail failed: %s", e)
            return False
        return True

    async def _compose(self, user: AppUser, subject: str, body: str) -> AccountMail | None:
        config = await self._mail_config()
        if config is None:
            return None
        try:
            message = build_plain_mail(config, user.email, MAIL_SUBJECT_PREFIX + subject, body)
        except MailError as e:
            logger.warning("account mail not built, user_id=%s: %s", user.id, e)
            return None
        return AccountMail(config, message)

    async def _issue_token(self, user_id: int, purpose: AuthTokenPurpose) -> str:
        """作废该用途的旧令牌并发一个新的，返回明文。"""
        plain = new_token(AUTH_TOKEN_BYTES)
        now = now_millis()
        async with self._session_factory() as session:
            await auth_token_dao.invalidate_for_user(session, user_id, purpose, now)
            token = AuthToken(
                user_id=user_id,
                purpose=purpose,
                token_hash=token_digest(plain),
                expires_at=now + AUTH_TOKEN_TTL_MILLIS[purpose],
                gmt_create=now,
            )
            await auth_token_dao.insert_token(session, token)
            await session.commit()
        return plain

    async def _verification_mail(self, user: AppUser) -> AccountMail | None:
        if not await self.is_mail_available():
            return None
        plain = await self._issue_token(user.id, AuthTokenPurpose.EMAIL_VERIFY)
        link = self.link(VERIFY_EMAIL_PATH, plain)
        body = VERIFY_MAIL_BODY.format(
            name=_display_name(user), hours=_ttl_hours(AuthTokenPurpose.EMAIL_VERIFY), link=link
        )
        return await self._compose(user, VERIFY_MAIL_SUBJECT, body)

    async def send_review_result_mail(self, user_id: int, *, is_approved: bool) -> bool:
        """审批结果通知（M 在审批或拒绝成功后调用）。只用系统 SMTP。

        Args:
            user_id: 被审批的账号。
            is_approved: 通过为 True，拒绝为 False。

        Returns:
            发出返回 True；没配系统 SMTP、没配 ``public_base_url``、账号不存在或发送失败返回 False，不抛异常。
        """
        try:
            user = await self.get_user(user_id)
            if user is None:
                return False
            name = _display_name(user)
            if is_approved:
                body = APPROVED_MAIL_BODY.format(name=name, link=self.link(LOGIN_LINK_PATH))
                mail = await self._compose(user, APPROVED_MAIL_SUBJECT, body)
            else:
                mail = await self._compose(user, REJECTED_MAIL_SUBJECT, REJECTED_MAIL_BODY.format(name=name))
        except DAOError:
            logger.exception("review result mail skipped, user_id=%s", user_id)
            return False
        return mail is not None and await self.deliver(mail)

    # ---------- 注册与邮箱验证 ----------

    async def is_registration_open(self) -> bool:
        """系统设置里是否开放注册（仍需邀请码 + 审批）。

        Raises:
            DAOError: 读系统设置失败。
        """
        return await self._system_settings.is_registration_open()

    async def register(self, form: RegistrationInput, request: Request | None = None) -> RegisterOutcome:
        """注册：消耗一次邀请码，建 ``pending`` 的普通用户，写审计，并准备验证邮件。

        邀请码的消耗与建账号在同一事务里：用户名或邮箱冲突时整体回滚，邀请码不被扣掉。
        调用方已用 ``validate_registration`` 校验过格式。

        Raises:
            DAOError: 读写库失败。
        """
        if not await self._system_settings.is_registration_open():
            return RegisterOutcome(RegisterResult.CLOSED)
        hashed = await self._hasher.hash_async(form.plain)
        now = now_millis()
        async with self._session_factory() as session:
            invite = await invite_dao.consume(session, token_digest(form.invite_code.strip()), now)
            if invite is None:
                await session.rollback()
                return RegisterOutcome(RegisterResult.INVITE_INVALID)
            is_taken = (
                await user_dao.get_by_username(session, form.username) is not None
                or await user_dao.get_by_email(session, form.email) is not None
            )
            if is_taken:
                await session.rollback()
                return RegisterOutcome(RegisterResult.IDENTITY_TAKEN)
            user = AppUser(
                username=form.username,
                email=form.email,
                nickname=form.nickname,
                role=Role.USER,
                status=UserStatus.PENDING,
                is_email_verified=False,
                must_change_password=False,
                recovery_code_hashes=[],
                invite_id=invite.id,
                invited_by=invite.created_by,
                gmt_create=now,
                gmt_modified=now,
            )
            user.password_hash = hashed
            try:
                await user_dao.insert_user(session, user)
            except DAOError as e:
                await session.rollback()
                if _is_unique_violation(e):
                    # 并发注册抢到了同一个用户名 / 邮箱：唯一约束兜底
                    return RegisterOutcome(RegisterResult.IDENTITY_TAKEN)
                raise
            await self._audit.record_in(session, AuditAction.REGISTER, target_user_id=user.id, request=request)
            await session.commit()
        return RegisterOutcome(RegisterResult.CREATED, await self._verification_mail(user))

    async def verify_email(self, token: str, request: Request | None = None) -> bool:
        """用掉邮箱验证令牌并标记邮箱已验证。

        Returns:
            成功返回 True；令牌不存在、已用、过期返回 False。

        Raises:
            DAOError: 读写库失败。
        """
        if not token:
            return False
        now = now_millis()
        async with self._session_factory() as session:
            user_id = await auth_token_dao.consume(session, token_digest(token), AuthTokenPurpose.EMAIL_VERIFY, now)
            if user_id is None:
                return False
            await user_dao.set_email_verified(session, user_id, is_verified=True, now=now)
            await self._audit.record_in(session, AuditAction.EMAIL_VERIFY, target_user_id=user_id, request=request)
            await session.commit()
        return True

    async def prepare_verification_resend(self, user_id: int) -> tuple[MailResult, AccountMail | None]:
        """重发验证邮件：作废旧令牌、发新令牌，返回待发的邮件（调用方在响应之后发出）。

        Returns:
            (结果, 邮件)；已验证或没法发信时邮件为 None。

        Raises:
            DAOError: 读写库失败。
        """
        user = await self.get_user(user_id)
        if user is None:
            return MailResult.FAILED, None
        if user.is_email_verified:
            return MailResult.ALREADY_VERIFIED, None
        mail = await self._verification_mail(user)
        if mail is None:
            return MailResult.UNAVAILABLE, None
        return MailResult.SENT, mail

    # ---------- 登录与登出 ----------

    async def login_lock_key(self, identifier: str) -> str:
        """登录失败计数用的账号键：查得到账号时用用户 id（用户名、邮箱两种写法共用一份计数），否则用登录标识。

        Raises:
            DAOError: 读库失败。
        """
        async with self._session_factory() as session:
            user = await user_dao.get_by_identifier(session, identifier)
        if user is None:
            return LOGIN_ACCOUNT_KEY_UNKNOWN.format(identifier=identifier.strip().lower())
        return LOGIN_ACCOUNT_KEY_USER.format(user_id=user.id)

    async def authenticate(self, identifier: str, plain: str, request: Request | None = None) -> LoginOutcome:
        """校验登录标识（用户名或邮箱）与口令。

        失败写审计 ``login.failure``（只记脱敏后的登录标识）。口令正确时：哈希参数过时则无感升级；状态不是
        ``active`` 时返回对应结果（只有这时才区分状态）；开了 TOTP 返回 ``TOTP_REQUIRED``（还没登录）；
        否则完成登录。

        Args:
            identifier: 用户名或邮箱。
            plain: 用户输入的口令。
            request: 用来取来源 IP 写审计。

        Raises:
            DAOError: 读写库失败。
        """
        async with self._session_factory() as session:
            user = await user_dao.get_by_identifier(session, identifier)
        if user is None:
            await self._hasher.burn_async(plain)
            await self._record_failure(identifier, None, None, request)
            return LoginOutcome(LoginResult.INVALID)
        if not await self._hasher.verify_async(user.password_hash, plain):
            await self._record_failure(identifier, user.id, None, request)
            return LoginOutcome(LoginResult.INVALID)
        await self._maybe_rehash(user, plain)
        blocked = LOGIN_STATUS_RESULTS.get(user.status)
        if blocked is not None:
            await self._record_failure(identifier, user.id, blocked, request)
            return LoginOutcome(blocked, user)
        if user.totp_secret is not None:
            return LoginOutcome(LoginResult.TOTP_REQUIRED, user)
        finished = await self.finish_login(user.id, request)
        if finished is None:
            return LoginOutcome(LoginResult.INVALID)
        return LoginOutcome(LoginResult.SUCCESS, finished)

    async def _record_failure(
        self, identifier: str, user_id: int | None, reason: LoginResult | None, request: Request | None
    ) -> None:
        detail: dict[str, str] = {DETAIL_IDENTIFIER_KEY: mask_identifier(identifier)}
        if reason is not None:
            detail[DETAIL_REASON_KEY] = reason.value
        await self._audit.record(AuditAction.LOGIN_FAILURE, target_user_id=user_id, detail=detail, request=request)

    async def _maybe_rehash(self, user: AppUser, plain: str) -> None:
        if not self._hasher.needs_rehash(user.password_hash):
            return
        upgraded = await self._hasher.hash_async(plain)
        async with self._session_factory() as session:
            await user_dao.rehash_password(session, user.id, user.password_hash, upgraded, now_millis())
            await session.commit()

    async def finish_login(self, user_id: int, request: Request | None = None) -> AppUser | None:
        """完成登录：确认账号仍是 ``active``，记最近登录时间与审计 ``login.success``，返回最新的账号行。

        Returns:
            账号行（给 ``start_session`` 用）；期间账号被禁用或删除时返回 None。

        Raises:
            DAOError: 读写库失败。
        """
        async with self._session_factory() as session:
            user = await user_dao.get_user(session, user_id)
            if user is None or user.status != UserStatus.ACTIVE:
                return None
            await user_dao.touch_last_login(session, user_id, now_millis())
            await self._audit.record_in(session, AuditAction.LOGIN_SUCCESS, actor=user, request=request)
            await session.commit()
            return user

    async def is_same_account(self, user_id: int, account_key: str) -> bool:
        """这个 id 的账号是不是 ``account_key`` 所指的那一个；验证码一步开始之前核对。

        Raises:
            DAOError: 读库失败。
        """
        async with self._session_factory() as session:
            user = await user_dao.get_user(session, user_id)
        return user is not None and hmac.compare_digest(user.account_key.encode(), account_key.encode())

    async def verify_login_totp(self, user_id: int, code: str, request: Request | None = None) -> AppUser | None:
        """登录第二步：校验验证码或恢复码，通过后完成登录。

        Returns:
            账号行；验证码不对（写审计 ``login.totp_failure``）或账号已不可登录时返回 None。

        Raises:
            DAOError: 读写库失败。
        """
        if not await self._totp.verify(user_id, code):
            await self._audit.record(AuditAction.LOGIN_TOTP_FAILURE, target_user_id=user_id, request=request)
            return None
        return await self.finish_login(user_id, request)

    async def logout(self, actor: AuditActor, request: Request | None = None) -> None:
        """退出登录：会话版本号加一（所有设备下线），写审计 ``logout``。

        Raises:
            DAOError: 写库失败。
        """
        async with self._session_factory() as session:
            await user_dao.bump_session_version(session, actor.id, now_millis())
            await self._audit.record_in(session, AuditAction.LOGOUT, actor=actor, request=request)
            await session.commit()

    # ---------- 口令 ----------

    async def check_password(self, user_id: int, plain: str) -> bool:
        """校验某账号的当前口令（改口令、关 TOTP、注销、改邮箱前调用）。

        Raises:
            DAOError: 读库失败。
        """
        user = await self.get_user(user_id)
        if user is None:
            await self._hasher.burn_async(plain)
            return False
        return await self._hasher.verify_async(user.password_hash, plain)

    async def change_password(
        self, actor: AuditActor, current: str, new_plain: str, request: Request | None = None
    ) -> AppUser | None:
        """改口令：校验当前口令后写入新哈希、清除 ``must_change_password``、会话版本号加一（其他设备下线）。

        Returns:
            最新的账号行（调用方用它为当前请求重新 ``start_session``）；当前口令不对返回 None。

        Raises:
            DAOError: 读写库失败。
        """
        if not await self.check_password(actor.id, current):
            return None
        hashed = await self._hasher.hash_async(new_plain)
        async with self._session_factory() as session:
            await user_dao.update_password_hash(session, actor.id, hashed, must_change_password=False, now=now_millis())
            await self._audit.record_in(
                session, AuditAction.PASSWORD_CHANGE, actor=actor, target_user_id=actor.id, request=request
            )
            await session.commit()
            return await user_dao.get_user(session, actor.id)

    async def request_password_reset(self, identifier: str, request: Request | None = None) -> AccountMail | None:
        """自助找回：账号存在且可找回时发令牌并准备邮件；否则什么都不做。调用方对两种情况显示同一句话。

        Returns:
            待发的邮件（调用方在响应之后发出，耗时不泄露账号是否存在）；没有可发的为 None。

        Raises:
            DAOError: 读写库失败。
        """
        async with self._session_factory() as session:
            user = await user_dao.get_by_identifier(session, identifier)
        if user is None or user.status not in RESETTABLE_STATUSES or not await self.is_mail_available():
            return None
        plain = await self._issue_token(user.id, AuthTokenPurpose.PASSWORD_RESET)
        await self._audit.record(AuditAction.PASSWORD_RESET_REQUEST, target_user_id=user.id, request=request)
        link = self.link(RESET_PASSWORD_PATH, plain)
        body = RESET_MAIL_BODY.format(
            name=_display_name(user), hours=_ttl_hours(AuthTokenPurpose.PASSWORD_RESET), link=link
        )
        return await self._compose(user, RESET_MAIL_SUBJECT, body)

    async def send_admin_reset_mail(self, user_id: int, plain: str) -> bool:
        """把管理员发起的重置链接只发到该账号的注册邮箱（操作者看不到链接）。

        Args:
            user_id: 目标账号。
            plain: ``ADMIN_RESET`` 令牌明文（只用于拼链接，不记日志）。

        Returns:
            发出返回 True；没配系统发信、账号不存在、邮件建不起来或发送失败返回 False，不抛异常。

        Raises:
            DAOError: 读库失败。
        """
        user = await self.get_user(user_id)
        if user is None:
            return False
        link = self.link(RESET_PASSWORD_PATH, plain)
        body = ADMIN_RESET_MAIL_BODY.format(
            name=_display_name(user), hours=_ttl_hours(AuthTokenPurpose.ADMIN_RESET), link=link
        )
        mail = await self._compose(user, RESET_MAIL_SUBJECT, body)
        return mail is not None and await self.deliver(mail)

    async def request_and_deliver_reset(self, identifier: str, request: Request | None = None) -> bool:
        """``request_password_reset`` 加 ``deliver``，给 Web 层放进响应之后的后台任务（耗时不泄露账号是否存在）。

        Returns:
            发出了邮件返回 True；账号不存在、不可找回、没配发信或发送失败返回 False。不抛异常（后台任务里没人接）。
        """
        try:
            mail = await self.request_password_reset(identifier, request)
        except DAOError:
            logger.exception("password reset request failed")
            return False
        return mail is not None and await self.deliver(mail)

    async def is_reset_token_valid(self, token: str) -> bool:
        """重置令牌（自助找回或管理员生成）当前是否可用；只读，用于先显示表单。

        Raises:
            DAOError: 读库失败。
        """
        if not token:
            return False
        digest = token_digest(token)
        now = now_millis()
        async with self._session_factory() as session:
            for purpose in RESET_PURPOSES:
                if await auth_token_dao.get_valid(session, digest, purpose, now) is not None:
                    return True
        return False

    async def reset_password(self, token: str, new_plain: str, request: Request | None = None) -> bool:
        """用重置令牌设置新口令。

        两种令牌（``PASSWORD_RESET`` / ``ADMIN_RESET``）用完后都：会话版本号加一、作废该用户其余未用的重置令牌、
        清除 ``must_change_password``、写审计 ``password.reset``（``detail.purpose`` 记用途）。

        Returns:
            成功返回 True；令牌不可用返回 False。

        Raises:
            DAOError: 读写库失败。
        """
        if not token:
            return False
        hashed = await self._hasher.hash_async(new_plain)
        digest = token_digest(token)
        now = now_millis()
        async with self._session_factory() as session:
            for purpose in RESET_PURPOSES:
                user_id = await auth_token_dao.consume(session, digest, purpose, now)
                if user_id is None:
                    continue
                await user_dao.update_password_hash(session, user_id, hashed, must_change_password=False, now=now)
                for other in RESET_PURPOSES:
                    await auth_token_dao.invalidate_for_user(session, user_id, other, now)
                detail = {DETAIL_PURPOSE_KEY: purpose.value}
                await self._audit.record_in(
                    session, AuditAction.PASSWORD_RESET, target_user_id=user_id, detail=detail, request=request
                )
                await session.commit()
                return True
        return False

    # ---------- 资料 ----------

    async def get_user(self, user_id: int) -> AppUser | None:
        """读账号行（账号页显示用）。

        Raises:
            DAOError: 读库失败。
        """
        async with self._session_factory() as session:
            return await user_dao.get_user(session, user_id)

    async def update_profile(
        self, actor: AuditActor, *, nickname: str, email: str, current: str, request: Request | None = None
    ) -> tuple[ProfileResult, AccountMail | None]:
        """改昵称与邮箱（用户名不可改）。改邮箱要当前口令，改后邮箱标为未验证并准备新的验证邮件。

        Args:
            actor: 当前用户。
            nickname: 新昵称（Web 层已限长）。
            email: 新邮箱（已转小写并校验格式）。
            current: 当前口令；只改昵称时可以为空。
            request: 预留给审计取来源 IP。

        Returns:
            (结果, 待发的验证邮件)。

        Raises:
            DAOError: 读写库失败。
        """
        user = await self.get_user(actor.id)
        if user is None:
            return ProfileResult.WRONG_CREDENTIAL, None
        is_email_changed = email != user.email
        if is_email_changed and not await self.check_password(actor.id, current):
            return ProfileResult.WRONG_CREDENTIAL, None
        now = now_millis()
        async with self._session_factory() as session:
            if is_email_changed and await user_dao.get_by_email(session, email) is not None:
                return ProfileResult.EMAIL_TAKEN, None
            try:
                await user_dao.update_identity(
                    session, actor.id, username=user.username, email=email, nickname=nickname, now=now
                )
            except DAOError as e:
                await session.rollback()
                if _is_unique_violation(e):
                    return ProfileResult.EMAIL_TAKEN, None
                raise
            if is_email_changed:
                await user_dao.set_email_verified(session, actor.id, is_verified=False, now=now)
                await auth_token_dao.invalidate_for_user(session, actor.id, AuthTokenPurpose.EMAIL_VERIFY, now)
            await session.commit()
            fresh = await user_dao.get_user(session, actor.id)
        if not is_email_changed or fresh is None:
            return ProfileResult.SAVED, None
        return ProfileResult.SAVED, await self._verification_mail(fresh)
