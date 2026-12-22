"""账号与系统设置的 ORM 模型（DO 层），事务前台与管理后台共用。

``orm.py`` 从这里导入并在同一个 ``Base`` 上补业务表；管理后台只加载本模块，它的 metadata 里因此没有业务表。
时间字段统一为毫秒时间戳整数；约束与索引显式命名，SQLite 与 PostgreSQL 共用同一套定义。

改这里的表结构要同时写两条迁移：前台的 ``migrations/`` 与管理后台的 ``hub_migrations/``。
"""

import secrets
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    ForeignKey,
    Index,
    Integer,
    String,
    Table,
    Text,
    UniqueConstraint,
    false,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from note_cue.consts.auth_consts import (
    ACCOUNT_KEY_BYTES,
    ACCOUNT_KEY_LENGTH,
    INITIAL_USER_SESSION_VERSION,
    MAX_CLIENT_IP_LENGTH,
    MAX_EMAIL_LENGTH,
    MAX_INVITE_NOTE_LENGTH,
    MAX_NICKNAME_LENGTH,
    MAX_USERNAME_LENGTH,
    PASSWORD_HASH_LENGTH,
    ROLE_LENGTH,
    STATUS_LENGTH,
    TOKEN_HASH_LENGTH,
)
from note_cue.consts.setting_consts import SETTING_KEY_LENGTH

SHORT_STRING_LENGTH = 32
USER_TABLE = "app_user"
USER_ID_REFERENCE = "app_user.id"
CASCADE = "CASCADE"
SET_NULL = "SET NULL"

Flag = Mapped[bool]
"""布尔列的类型别名（与 ``Mapped[bool]`` 相同）。"""
OptStr = Mapped[str | None]
"""可空字符串列的类型别名（与 ``Mapped[str | None]`` 相同）。"""


def new_account_key() -> str:
    """新账号的账号标识（随机、与 id 无关）。"""
    return secrets.token_urlsafe(ACCOUNT_KEY_BYTES)


def owner_column(table: str, *, primary_key: bool = False) -> Mapped[int]:
    """租户表的 ``user_id`` 列：NOT NULL，FK ``app_user.id`` ON DELETE CASCADE，外键显式命名。"""
    return mapped_column(
        Integer,
        ForeignKey(USER_ID_REFERENCE, ondelete=CASCADE, name=f"fk_{table}_user_id"),
        primary_key=primary_key,
        autoincrement=False,
    )


class Base(DeclarativeBase):
    """所有 ORM 模型的基类。"""


class AppUser(Base):
    """账号。``password_hash`` 为空串表示不能用口令登录；``totp_secret`` 是密文，空表示没开 TOTP。"""

    __tablename__ = USER_TABLE
    __table_args__ = (
        UniqueConstraint("username", name="uq_app_user_username"),
        UniqueConstraint("email", name="uq_app_user_email"),
        UniqueConstraint("calendar_token_hash", name="uq_app_user_calendar_token_hash"),
        UniqueConstraint("account_key", name="uq_app_user_account_key"),
        {"sqlite_autoincrement": True},
    )
    """SQLite 下用 AUTOINCREMENT：删号后 id 不会被新账号复用。"""

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(MAX_USERNAME_LENGTH))
    """小写存。"""
    email: Mapped[str] = mapped_column(String(MAX_EMAIL_LENGTH))
    """小写存。"""
    nickname: Mapped[str] = mapped_column(String(MAX_NICKNAME_LENGTH), default="")
    password_hash: Mapped[str] = mapped_column(String(PASSWORD_HASH_LENGTH), default="")
    role: Mapped[str] = mapped_column(String(ROLE_LENGTH))
    status: Mapped[str] = mapped_column(String(STATUS_LENGTH))
    is_email_verified: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    must_change_password: Flag = mapped_column(Boolean, default=False, server_default=false())
    """为真时登录后只能进改口令页。"""
    session_version: Mapped[int] = mapped_column(
        Integer, default=INITIAL_USER_SESSION_VERSION, server_default=str(INITIAL_USER_SESSION_VERSION)
    )
    """加一即吊销该用户的全部会话。"""
    account_key: Mapped[str] = mapped_column(String(ACCOUNT_KEY_LENGTH), default=new_account_key)
    """建号时随机生成、之后不变；会话里一并保存，加载当前用户时校验，与 id 无关。"""
    totp_secret: OptStr = mapped_column(Text, nullable=True)
    """TOTP 密钥的密文（``SecretBox.for_user``）；空表示没开。"""
    totp_last_step: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    """最近一次验证通过的 TOTP 时间步；不大于它的验证码一律拒绝，同一验证码不能重复使用。"""
    recovery_code_hashes: Mapped[list[str]] = mapped_column(JSON, default=list)
    """一次性恢复码的 SHA-256 摘要列表；用掉一个就从列表里删掉。"""
    calendar_token_hash: Mapped[str | None] = mapped_column(String(TOKEN_HASH_LENGTH), nullable=True)
    invite_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("invite_code.id", ondelete=SET_NULL, name="fk_app_user_invite_id", use_alter=True),
        nullable=True,
    )
    invited_by: Mapped[int | None] = mapped_column(
        Integer, ForeignKey(USER_ID_REFERENCE, ondelete=SET_NULL, name="fk_app_user_invited_by"), nullable=True
    )
    approved_by: Mapped[int | None] = mapped_column(
        Integer, ForeignKey(USER_ID_REFERENCE, ondelete=SET_NULL, name="fk_app_user_approved_by"), nullable=True
    )
    approved_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    last_login_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    gmt_create: Mapped[int] = mapped_column(BigInteger)
    gmt_modified: Mapped[int] = mapped_column(BigInteger)


class InviteCode(Base):
    """邀请码，只存明文的 SHA-256 摘要。消耗用带条件的 UPDATE，并发下不会超发。"""

    __tablename__ = "invite_code"
    __table_args__ = (UniqueConstraint("code_hash", name="uq_invite_code_code_hash"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code_hash: Mapped[str] = mapped_column(String(TOKEN_HASH_LENGTH))
    note: Mapped[str] = mapped_column(String(MAX_INVITE_NOTE_LENGTH), default="")
    max_uses: Mapped[int] = mapped_column(Integer)
    used_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    expires_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    is_revoked: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    created_by: Mapped[int | None] = mapped_column(
        Integer, ForeignKey(USER_ID_REFERENCE, ondelete=SET_NULL, name="fk_invite_code_created_by"), nullable=True
    )
    gmt_create: Mapped[int] = mapped_column(BigInteger)
    gmt_modified: Mapped[int] = mapped_column(BigInteger)


class AuthToken(Base):
    """邮箱验证 / 找回口令 / 管理员重置令牌，只存摘要；用掉是条件 UPDATE，一个令牌只能用一次。"""

    __tablename__ = "auth_token"
    __table_args__ = (
        UniqueConstraint("token_hash", name="uq_auth_token_token_hash"),
        Index("idx_auth_token_user_purpose", "user_id", "purpose"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = owner_column("auth_token")
    purpose: Mapped[str] = mapped_column(String(SHORT_STRING_LENGTH))
    token_hash: Mapped[str] = mapped_column(String(TOKEN_HASH_LENGTH))
    expires_at: Mapped[int] = mapped_column(BigInteger)
    used_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    gmt_create: Mapped[int] = mapped_column(BigInteger)


class AuditLog(Base):
    """审计日志：只增不改不删；用户被删后记录保留（靠名字快照）。"""

    __tablename__ = "audit_log"
    __table_args__ = (
        Index("idx_audit_log_create", "gmt_create"),
        Index("idx_audit_log_action_create", "action", "gmt_create"),
        Index("idx_audit_log_target_create", "target_user_id", "gmt_create"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    actor_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey(USER_ID_REFERENCE, ondelete=SET_NULL, name="fk_audit_log_actor_id"), nullable=True
    )
    actor_name: Mapped[str] = mapped_column(String(MAX_USERNAME_LENGTH), default="")
    action: Mapped[str] = mapped_column(String(SHORT_STRING_LENGTH))
    target_user_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey(USER_ID_REFERENCE, ondelete=SET_NULL, name="fk_audit_log_target_user_id"), nullable=True
    )
    target_name: Mapped[str] = mapped_column(String(MAX_USERNAME_LENGTH), default="")
    detail: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    client_ip: Mapped[str] = mapped_column(String(MAX_CLIENT_IP_LENGTH), default="")
    gmt_create: Mapped[int] = mapped_column(BigInteger)


class AppSetting(Base):
    """系统设置（键值对），只放 ``SystemSettingKey`` 的键；个人设置在 ``user_setting``。"""

    __tablename__ = "app_setting"

    key: Mapped[str] = mapped_column(String(SETTING_KEY_LENGTH), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")
    gmt_create: Mapped[int] = mapped_column(BigInteger)
    gmt_modified: Mapped[int] = mapped_column(BigInteger)


ACCOUNT_TABLES: tuple[Table, ...] = tuple(
    Base.metadata.tables[model.__tablename__] for model in (AppUser, InviteCode, AuthToken, AuditLog, AppSetting)
)
"""前台与管理后台都有的表。同一进程里加载过 ``orm.py`` 时 ``Base.metadata`` 还含业务表，只要账号表时用它。"""
