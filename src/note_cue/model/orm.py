"""SQLAlchemy ORM 模型（DO 层）。时间字段统一为毫秒时间戳整数，避免 SQLite 丢失时区。

多用户化：业务表都带 ``user_id``（FK ``app_user.id`` ON DELETE CASCADE），读写一律带 ``user_id`` 条件；
约束与索引显式命名，SQLite 与 PostgreSQL 共用同一套定义。
"""

import secrets
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Float,
    ForeignKey,
    Index,
    Integer,
    PrimaryKeyConstraint,
    String,
    Text,
    UniqueConstraint,
    false,
)
from sqlalchemy.engine.default import DefaultExecutionContext
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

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
from note_cue.consts.bulk_consts import FeedbackSource
from note_cue.consts.group_consts import DEFAULT_GROUP_TIER
from note_cue.consts.item_consts import FINGERPRINT_LENGTH, ItemStatus
from note_cue.consts.setting_consts import SETTING_KEY_LENGTH
from note_cue.consts.slot_consts import MAX_SLOT_PATH_LENGTH, MAX_SLOT_SERVICE_LENGTH, MAX_SLOT_URL_LENGTH

SHORT_STRING_LENGTH = 32
NAME_LENGTH = 128
MESSAGE_ID_LENGTH = 64
DEDUP_KEY_LENGTH = 160
FINGERPRINT_HEX_LENGTH = 64
"""HMAC-SHA256 十六进制长度。"""
USER_TABLE = "app_user"
USER_ID_REFERENCE = "app_user.id"
CASCADE = "CASCADE"
SET_NULL = "SET NULL"

Flag = Mapped[bool]
"""布尔列的类型别名（与 ``Mapped[bool]`` 相同）。"""
OptStr = Mapped[str | None]
"""可空字符串列的类型别名（与 ``Mapped[str | None]`` 相同）。"""


def _same_as_create(context: DefaultExecutionContext) -> int:
    """插入默认值：与同一行的 ``gmt_create`` 相同。"""
    return context.get_current_parameters()["gmt_create"]


def new_account_key() -> str:
    """新账号的账号标识（随机、与 id 无关）。"""
    return secrets.token_urlsafe(ACCOUNT_KEY_BYTES)


def _owner_column(table: str, *, primary_key: bool = False) -> Mapped[int]:
    """租户表的 ``user_id`` 列：NOT NULL，FK ``app_user.id`` ON DELETE CASCADE，外键显式命名。"""
    return mapped_column(
        Integer,
        ForeignKey(USER_ID_REFERENCE, ondelete=CASCADE, name=f"fk_{table}_user_id"),
        primary_key=primary_key,
        autoincrement=False,
    )


class Base(DeclarativeBase):
    """所有 ORM 模型的基类。"""


# ---------------------------------------------------------------- 账号与系统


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
    user_id: Mapped[int] = _owner_column("auth_token")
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


class UserSetting(Base):
    """个人设置（键值对）；密钥类的值是 ``SecretBox.for_user`` 的密文。"""

    __tablename__ = "user_setting"
    __table_args__ = (PrimaryKeyConstraint("user_id", "key", name="pk_user_setting"),)

    user_id: Mapped[int] = _owner_column("user_setting", primary_key=True)
    key: Mapped[str] = mapped_column(String(SETTING_KEY_LENGTH), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")
    gmt_create: Mapped[int] = mapped_column(BigInteger)
    gmt_modified: Mapped[int] = mapped_column(BigInteger)


class UserProfile(Base):
    """个人画像（取代 ``config/profile.yaml``）；没有行等同于空画像。各字段是字符串列表。"""

    __tablename__ = "user_profile"

    user_id: Mapped[int] = _owner_column("user_profile", primary_key=True)
    identity: Mapped[list[str]] = mapped_column(JSON, default=list)
    roles: Mapped[list[str]] = mapped_column(JSON, default=list)
    interests: Mapped[list[str]] = mapped_column(JSON, default=list)
    ignore_topics: Mapped[list[str]] = mapped_column(JSON, default=list)
    alert_keywords: Mapped[list[str]] = mapped_column(JSON, default=list)
    gmt_create: Mapped[int] = mapped_column(BigInteger)
    gmt_modified: Mapped[int] = mapped_column(BigInteger)


class Announcement(Base):
    """系统公告（纯文本）。"""

    __tablename__ = "announcement"
    __table_args__ = (Index("idx_announcement_active_create", "is_active", "gmt_create"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    body: Mapped[str] = mapped_column(Text)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_by: Mapped[int | None] = mapped_column(
        Integer, ForeignKey(USER_ID_REFERENCE, ondelete=SET_NULL, name="fk_announcement_created_by"), nullable=True
    )
    gmt_create: Mapped[int] = mapped_column(BigInteger)
    gmt_modified: Mapped[int] = mapped_column(BigInteger)


# ---------------------------------------------------------------- 业务表（按用户隔离）


class GroupInfo(Base):
    """群信息与分级。"""

    __tablename__ = "group_info"
    __table_args__ = (PrimaryKeyConstraint("user_id", "group_id", name="pk_group_info"),)

    user_id: Mapped[int] = _owner_column("group_info", primary_key=True)
    group_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    name: Mapped[str] = mapped_column(String(NAME_LENGTH), default="")
    note: Mapped[str] = mapped_column(String(NAME_LENGTH), default="")
    """自己写的群备注（如「班级群」），发给模型时代替真实群名。"""
    tier: Mapped[str] = mapped_column(String(SHORT_STRING_LENGTH), default=DEFAULT_GROUP_TIER)
    gmt_create: Mapped[int] = mapped_column(BigInteger)
    gmt_modified: Mapped[int] = mapped_column(BigInteger)


class RawMessage(Base):
    """原始群消息与群公告。"""

    __tablename__ = "raw_message"
    __table_args__ = (
        UniqueConstraint("user_id", "group_id", "message_id", name="uq_raw_message_user_group_message"),
        Index("idx_raw_message_pending", "user_id", "is_processed", "prefilter_result", "sent_at"),
        Index("idx_raw_message_group_sent", "user_id", "group_id", "sent_at"),
        Index("idx_raw_message_group_sender_sent", "user_id", "group_id", "sender_id", "sent_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = _owner_column("raw_message")
    group_id: Mapped[int] = mapped_column(BigInteger)
    message_id: Mapped[str] = mapped_column(String(MESSAGE_ID_LENGTH))
    message_seq: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    sender_id: Mapped[int] = mapped_column(BigInteger)
    sender_name: Mapped[str] = mapped_column(String(NAME_LENGTH), default="")
    """发送者群名片，没有则为 QQ 昵称；用于看板与邮件展示（昵称不视为敏感信息）。"""
    sent_at: Mapped[int] = mapped_column(BigInteger)
    segments: Mapped[list[dict[str, Any]]] = mapped_column(JSON)
    plain_text: Mapped[str] = mapped_column(Text, default="")
    reply_to_message_id: Mapped[str | None] = mapped_column(String(MESSAGE_ID_LENGTH), nullable=True)
    is_at_me: Mapped[bool] = mapped_column(Boolean, default=False)
    is_at_all: Mapped[bool] = mapped_column(Boolean, default=False)
    is_announcement: Mapped[bool] = mapped_column(Boolean, default=False)
    prefilter_result: Mapped[str] = mapped_column(String(SHORT_STRING_LENGTH))
    is_processed: Mapped[bool] = mapped_column(Boolean, default=False)
    llm_request_failures: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    """判断这条消息时模型请求失败的轮数；达到上限后降级处理。"""
    retry_after: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    """模型请求失败后，不早于这个时刻再判断；None 表示随时可以处理。"""
    gmt_create: Mapped[int] = mapped_column(BigInteger)
    gmt_modified: Mapped[int] = mapped_column(BigInteger)


class SyncCursor(Base):
    """每个群的同步进度：最大已见消息序号与最新公告时间，用于补漏。"""

    __tablename__ = "sync_cursor"
    __table_args__ = (PrimaryKeyConstraint("user_id", "group_id", name="pk_sync_cursor"),)

    user_id: Mapped[int] = _owner_column("sync_cursor", primary_key=True)
    group_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    last_message_seq: Mapped[int] = mapped_column(BigInteger, default=0)
    last_notice_at: Mapped[int] = mapped_column(BigInteger, default=0)
    gmt_modified: Mapped[int] = mapped_column(BigInteger)


class NoticeItem(Base):
    """整理出的事务。"""

    __tablename__ = "notice_item"
    __table_args__ = (
        Index("idx_notice_item_fingerprint", "user_id", "fingerprint"),
        Index("idx_notice_item_status_create", "user_id", "status", "gmt_create"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = _owner_column("notice_item")
    title: Mapped[str] = mapped_column(String(NAME_LENGTH))
    summary: Mapped[str] = mapped_column(Text, default="")
    category: Mapped[str] = mapped_column(String(SHORT_STRING_LENGTH))
    start_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    deadline_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    location: Mapped[str | None] = mapped_column(String(NAME_LENGTH), nullable=True)
    action_required: Mapped[str | None] = mapped_column(Text, nullable=True)
    reason: Mapped[str] = mapped_column(Text, default="")
    is_relevant: Mapped[bool] = mapped_column(Boolean, default=True)
    is_direct: Mapped[bool] = mapped_column(Boolean, default=False)
    confidence: Mapped[float] = mapped_column(Float, default=0.0)
    urgency: Mapped[str] = mapped_column(String(SHORT_STRING_LENGTH))
    status: Mapped[str] = mapped_column(String(SHORT_STRING_LENGTH), default=ItemStatus.PENDING)
    fingerprint: Mapped[str] = mapped_column(String(FINGERPRINT_LENGTH))
    source_text: Mapped[str] = mapped_column(Text, default="")
    """首个来源的脱敏文本，供看板展示与反馈 few-shot 使用。"""
    group_id: Mapped[int] = mapped_column(BigInteger)
    reschedule_count: Mapped[int] = mapped_column(Integer, default=0)
    previous_start_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    previous_deadline_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    """最近一次改期之前的开始 / 截止时间，看板与日历用来显示「原定时间」。没改过期则为空。"""
    gmt_create: Mapped[int] = mapped_column(BigInteger)
    gmt_modified: Mapped[int] = mapped_column(BigInteger)

    sources: Mapped[list["ItemSource"]] = relationship(back_populates="item", cascade="all, delete-orphan")


class ItemSource(Base):
    """事务与原始消息的多对多关系，用于溯源。不带 ``user_id``：读写时经 ``notice_item.user_id`` 校验归属。"""

    __tablename__ = "item_source"

    item_id: Mapped[int] = mapped_column(ForeignKey("notice_item.id", ondelete="CASCADE"), primary_key=True)
    raw_message_id: Mapped[int] = mapped_column(ForeignKey("raw_message.id", ondelete="CASCADE"), primary_key=True)
    gmt_create: Mapped[int] = mapped_column(BigInteger)

    item: Mapped[NoticeItem] = relationship(back_populates="sources")
    raw_message: Mapped[RawMessage] = relationship()


class Feedback(Base):
    """看板上的人工反馈，同时作为 few-shot 样例来源。"""

    __tablename__ = "feedback"
    __table_args__ = (Index("idx_feedback_user_create", "user_id", "gmt_create"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = _owner_column("feedback")
    item_id: Mapped[int] = mapped_column(ForeignKey("notice_item.id", ondelete="CASCADE"), index=True)
    verdict: Mapped[str] = mapped_column(String(SHORT_STRING_LENGTH))
    source_text: Mapped[str] = mapped_column(Text)
    expected: Mapped[dict[str, Any]] = mapped_column(JSON)
    source: Mapped[str] = mapped_column(
        String(SHORT_STRING_LENGTH), default=FeedbackSource.SINGLE, server_default=FeedbackSource.SINGLE.value
    )
    """反馈来源（``FeedbackSource``）；few-shot 只取单条人工反馈，批量操作产生的不进 prompt。"""
    gmt_create: Mapped[int] = mapped_column(BigInteger)


class BulkBatch(Base):
    """一次批量操作，用于在限时内撤销。"""

    __tablename__ = "bulk_batch"
    __table_args__ = (Index("idx_bulk_batch_create", "user_id", "gmt_create"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = _owner_column("bulk_batch")
    verdict: Mapped[str] = mapped_column(String(SHORT_STRING_LENGTH))
    changed_count: Mapped[int] = mapped_column(Integer, default=0)
    """实际改变了状态的事务数（已是目标状态的不算）。"""
    remaining_count: Mapped[int] = mapped_column(Integer, default=0)
    """「选择全部符合条件的」超过单次上限时，这一批之外还剩多少条没处理。"""
    undone_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    """撤销时刻；None 表示没有撤销过。"""
    restored_count: Mapped[int] = mapped_column(Integer, default=0)
    """撤销时实际恢复的事务数（之后又被改过的不恢复）。"""
    gmt_create: Mapped[int] = mapped_column(BigInteger)
    gmt_modified: Mapped[int] = mapped_column(BigInteger)


class BulkBatchItem(Base):
    """批量操作里的一条事务：操作前的状态、操作后的状态与修改时间，撤销时据此判断之后有没有再被改过。"""

    __tablename__ = "bulk_batch_item"

    batch_id: Mapped[int] = mapped_column(ForeignKey("bulk_batch.id", ondelete="CASCADE"), primary_key=True)
    item_id: Mapped[int] = mapped_column(ForeignKey("notice_item.id", ondelete="CASCADE"), primary_key=True)
    previous_status: Mapped[str] = mapped_column(String(SHORT_STRING_LENGTH))
    previous_is_relevant: Mapped[bool] = mapped_column(Boolean)
    applied_status: Mapped[str] = mapped_column(String(SHORT_STRING_LENGTH))
    applied_is_relevant: Mapped[bool] = mapped_column(Boolean)
    applied_modified: Mapped[int] = mapped_column(BigInteger)
    """操作写入的 ``gmt_modified``；撤销时事务的状态与修改时间都还是这一组值，才说明之后没人动过。"""
    feedback_id: Mapped[int | None] = mapped_column(ForeignKey("feedback.id", ondelete="SET NULL"), nullable=True)
    """这次操作记下的反馈；撤销时一并删掉，事务回到操作前的样子。"""


class LlmUsage(Base):
    """每次模型调用的用量与估算费用（微美元整数，避免浮点误差）。"""

    __tablename__ = "llm_usage"
    __table_args__ = (Index("idx_llm_usage_user_day", "user_id", "day"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = _owner_column("llm_usage")
    day: Mapped[str] = mapped_column(String(SHORT_STRING_LENGTH))
    model: Mapped[str] = mapped_column(String(NAME_LENGTH))
    cache_hit_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cache_miss_tokens: Mapped[int] = mapped_column(Integer, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cost_micro_usd: Mapped[int] = mapped_column(BigInteger, default=0)
    is_success: Mapped[bool] = mapped_column(Boolean, default=True)
    gmt_create: Mapped[int] = mapped_column(BigInteger)


class NotificationLog(Base):
    """推送记录；``(user_id, dedup_key)`` 唯一，保证同一提醒不会重复发送。

    发送前先插入（或改回）``pending`` 记录占住去重键，占到才发，发完改成 ``sent`` / ``failed``；
    同一个键只有一行，失败重试在原行上累加 ``attempts``。
    """

    __tablename__ = "notification_log"
    __table_args__ = (
        UniqueConstraint("user_id", "dedup_key", name="uq_notification_log_user_dedup_key"),
        Index("idx_notification_log_item", "item_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = _owner_column("notification_log")
    dedup_key: Mapped[str] = mapped_column(String(DEDUP_KEY_LENGTH))
    item_id: Mapped[int | None] = mapped_column(ForeignKey("notice_item.id", ondelete="SET NULL"), nullable=True)
    channel: Mapped[str] = mapped_column(String(SHORT_STRING_LENGTH))
    kind: Mapped[str] = mapped_column(String(SHORT_STRING_LENGTH))
    result: Mapped[str] = mapped_column(String(SHORT_STRING_LENGTH))
    error: Mapped[str] = mapped_column(Text, default="")
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="1")
    """已经尝试发送的次数；排队待发的记录为 0。"""
    claimed_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    """开始发送（占用）的时刻；排队待发、或已有结果时为 None。"""
    gmt_create: Mapped[int] = mapped_column(BigInteger)
    gmt_modified: Mapped[int] = mapped_column(BigInteger, default=_same_as_create)
    """最近一次状态变化的时刻；插入时不给就与 ``gmt_create`` 相同。"""


class AppSetting(Base):
    """系统设置（键值对），只放 ``SystemSettingKey`` 的键；个人设置在 ``user_setting``。"""

    __tablename__ = "app_setting"

    key: Mapped[str] = mapped_column(String(SETTING_KEY_LENGTH), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")
    gmt_create: Mapped[int] = mapped_column(BigInteger)
    gmt_modified: Mapped[int] = mapped_column(BigInteger)


class QqSlot(Base):
    """LLBot 槽位（系统表）：一行对应 compose 里预置的一组容器，``user_id`` 是当前占用者。

    ``fault`` 非空即「异常」：不参与分配，也不建运行时。密文列一律用系统级 ``SecretBox``。
    """

    __tablename__ = "qq_slot"
    __table_args__ = (
        UniqueConstraint("user_id", name="uq_qq_slot_user"),
        Index("idx_qq_slot_state", "state", "id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    """槽位编号；0 是 owner 原有的 llbot。"""
    service_name: Mapped[str] = mapped_column(String(MAX_SLOT_SERVICE_LENGTH))
    webui_url: Mapped[str] = mapped_column(String(MAX_SLOT_URL_LENGTH))
    onebot_ws_url: Mapped[str] = mapped_column(String(MAX_SLOT_URL_LENGTH))
    data_dir: Mapped[str] = mapped_column(String(MAX_SLOT_PATH_LENGTH))
    egress_dir: Mapped[str | None] = mapped_column(String(MAX_SLOT_PATH_LENGTH), nullable=True)
    """边车配置目录；空表示不带边车。"""
    has_egress: Mapped[bool] = mapped_column(Boolean, default=False)
    is_reclaimable: Mapped[bool] = mapped_column(Boolean, default=True)
    state: Mapped[str] = mapped_column(String(SHORT_STRING_LENGTH))
    fault: Mapped[str | None] = mapped_column(String(SHORT_STRING_LENGTH), nullable=True)
    fault_step: Mapped[str] = mapped_column(String(SHORT_STRING_LENGTH), default="")
    """出错的步骤（``SlotStep``），只放枚举值，不放异常文本。"""
    user_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey(USER_ID_REFERENCE, ondelete=SET_NULL, name="fk_qq_slot_user_id"), nullable=True
    )
    assigned_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    suspended_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    resumed_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    """最近一次从暂停恢复的时间；不活跃的天数从这里重新算起。"""
    reclaim_warned_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    qq_last_online_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    webui_password_cipher: OptStr = mapped_column(Text, nullable=True)
    webui_password_origin: Mapped[str] = mapped_column(String(SHORT_STRING_LENGTH), default="")
    """``WebuiPasswordSource`` 的「看板填写」或「note-cue 生成」；没有口令时为空串。"""
    rejected_stored_fingerprint: Mapped[str] = mapped_column(String(FINGERPRINT_HEX_LENGTH), default="")
    rejected_file_fingerprint: Mapped[str] = mapped_column(String(FINGERPRINT_HEX_LENGTH), default="")
    """被 LLBot 判错的口令指纹（以会话密钥为键的 HMAC），按来源位置分别记。"""
    onebot_token_cipher: OptStr = mapped_column(Text, nullable=True)
    """0 号槽位为空，用环境变量里的 OneBot token。"""
    is_proxy_sync_pending: Mapped[bool] = mapped_column(Boolean, default=False)
    gmt_create: Mapped[int] = mapped_column(BigInteger)
    gmt_modified: Mapped[int] = mapped_column(BigInteger)


class QqSlotRequest(Base):
    """排队等槽位的用户；先来先得，按 ``(requested_at, user_id)`` 排序。"""

    __tablename__ = "qq_slot_request"
    __table_args__ = (Index("idx_qq_slot_request_order", "requested_at", "user_id"),)

    user_id: Mapped[int] = _owner_column("qq_slot_request", primary_key=True)
    requested_at: Mapped[int] = mapped_column(BigInteger)
    gmt_create: Mapped[int] = mapped_column(BigInteger)
