"""业务表的 ORM 模型（DO 层）。时间字段统一为毫秒时间戳整数，避免 SQLite 丢失时区。

多用户化：业务表都带 ``user_id``（FK ``app_user.id`` ON DELETE CASCADE），读写一律带 ``user_id`` 条件；
约束与索引显式命名，SQLite 与 PostgreSQL 共用同一套定义。账号与系统设置的表在 ``account_orm.py``，这里转出，
原有的导入路径不变。
"""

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
from sqlalchemy.orm import Mapped, mapped_column, relationship

from note_cue.consts.bulk_consts import FeedbackSource
from note_cue.consts.group_consts import DEFAULT_GROUP_TIER
from note_cue.consts.item_consts import FINGERPRINT_LENGTH, ItemOrigin, ItemStatus
from note_cue.consts.qq_consts import MAX_QQ_LABEL_LENGTH
from note_cue.consts.setting_consts import SETTING_KEY_LENGTH
from note_cue.consts.slot_consts import MAX_SLOT_PATH_LENGTH, MAX_SLOT_SERVICE_LENGTH, MAX_SLOT_URL_LENGTH
from note_cue.consts.study_consts import (
    MAX_COURSE_KEY_LENGTH,
    MAX_COURSE_NAME_LENGTH,
    MAX_EXTERNAL_KEY_LENGTH,
    MAX_TASK_TITLE_LENGTH,
    MAX_TASK_URL_LENGTH,
    MAX_UNIT_NAME_LENGTH,
    StudyAccountState,
    StudyEdition,
)
from note_cue.model.account_orm import (
    CASCADE,
    SET_NULL,
    SHORT_STRING_LENGTH,
    USER_ID_REFERENCE,
    OptStr,
    owner_column,
)
from note_cue.model.account_orm import AppSetting as AppSetting
from note_cue.model.account_orm import AppUser as AppUser
from note_cue.model.account_orm import AuditLog as AuditLog
from note_cue.model.account_orm import AuthToken as AuthToken
from note_cue.model.account_orm import Base as Base
from note_cue.model.account_orm import InviteCode as InviteCode
from note_cue.model.account_orm import new_account_key as new_account_key

NAME_LENGTH = 128
MESSAGE_ID_LENGTH = 64
DEDUP_KEY_LENGTH = 160
USER_QQ_ID_REFERENCE = "user_qq.id"
FINGERPRINT_HEX_LENGTH = 64
"""HMAC-SHA256 十六进制长度。"""


def _same_as_create(context: DefaultExecutionContext) -> int:
    """插入默认值：与同一行的 ``gmt_create`` 相同。"""
    return context.get_current_parameters()["gmt_create"]


class UserSetting(Base):
    """个人设置（键值对）；密钥类的值是 ``SecretBox.for_user`` 的密文。"""

    __tablename__ = "user_setting"
    __table_args__ = (PrimaryKeyConstraint("user_id", "key", name="pk_user_setting"),)

    user_id: Mapped[int] = owner_column("user_setting", primary_key=True)
    key: Mapped[str] = mapped_column(String(SETTING_KEY_LENGTH), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")
    gmt_create: Mapped[int] = mapped_column(BigInteger)
    gmt_modified: Mapped[int] = mapped_column(BigInteger)


class UserProfile(Base):
    """个人画像（取代 ``config/profile.yaml``）；没有行等同于空画像。各字段是字符串列表。"""

    __tablename__ = "user_profile"

    user_id: Mapped[int] = owner_column("user_profile", primary_key=True)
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

    user_id: Mapped[int] = owner_column("group_info", primary_key=True)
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
    user_id: Mapped[int] = owner_column("raw_message")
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


class UserQq(Base):
    """QQ 档案：账号登录过的一个 QQ 号，退出或换号之后仍保留。消息与事务的来源记到这里，不记槽位编号。

    ``id`` 只在内部用；页面与接口用账号内编号 ``seq``，它从 1 递增、不复用。
    """

    __tablename__ = "user_qq"
    __table_args__ = (
        UniqueConstraint("user_id", "seq", name="uq_user_qq_user_seq"),
        UniqueConstraint("user_id", "self_id", name="uq_user_qq_user_self"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = owner_column("user_qq")
    seq: Mapped[int] = mapped_column(Integer)
    self_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    """QQ 号；升级时建的第一条还不知道号码，为空，下次登录时填上。展示前一律脱敏。"""
    label: Mapped[str | None] = mapped_column(String(MAX_QQ_LABEL_LENGTH), nullable=True)
    """用户写的备注名。"""
    is_disowned: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    """用户说明这个停用的号已不归自己：历史保留，但 @ 它不再算「@我」。重新登录时清除。"""
    gmt_create: Mapped[int] = mapped_column(BigInteger)
    gmt_modified: Mapped[int] = mapped_column(BigInteger)


class UserQqGroup(Base):
    """一个 QQ 在一个群里的状态：现在在不在群里，以及它自己的同步进度（用于补漏，各 QQ 互不影响）。"""

    __tablename__ = "user_qq_group"
    __table_args__ = (PrimaryKeyConstraint("user_qq_id", "group_id", name="pk_user_qq_group"),)

    user_qq_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey(USER_QQ_ID_REFERENCE, ondelete=CASCADE, name="fk_user_qq_group_user_qq_id"),
        primary_key=True,
        autoincrement=False,
    )
    group_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    is_joined: Mapped[bool] = mapped_column(Boolean, default=True)
    last_message_seq: Mapped[int] = mapped_column(BigInteger, default=0)
    last_notice_at: Mapped[int] = mapped_column(BigInteger, default=0)
    gmt_modified: Mapped[int] = mapped_column(BigInteger)


class RawMessageQq(Base):
    """原始消息来自哪些 QQ。同一条群消息只存一行，来源可以有多个。不带 ``user_id``：写入时校验两边同属一个用户。"""

    __tablename__ = "raw_message_qq"
    __table_args__ = (
        PrimaryKeyConstraint("raw_message_id", "user_qq_id", name="pk_raw_message_qq"),
        Index("idx_raw_message_qq_qq_message", "user_qq_id", "raw_message_id"),
    )

    raw_message_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("raw_message.id", ondelete=CASCADE, name="fk_raw_message_qq_raw_message_id"),
        primary_key=True,
        autoincrement=False,
    )
    user_qq_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey(USER_QQ_ID_REFERENCE, ondelete=CASCADE, name="fk_raw_message_qq_user_qq_id"),
        primary_key=True,
        autoincrement=False,
    )


class NoticeItem(Base):
    """整理出的事务。"""

    __tablename__ = "notice_item"
    __table_args__ = (
        Index("idx_notice_item_fingerprint", "user_id", "fingerprint"),
        Index("idx_notice_item_status_create", "user_id", "status", "gmt_create"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = owner_column("notice_item")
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
    group_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    """首个来源所在的群；不是来自群消息的事务为空，来源看 ``origin``。"""
    origin: Mapped[str] = mapped_column(
        String(SHORT_STRING_LENGTH), default=ItemOrigin.GROUP, server_default=ItemOrigin.GROUP.value
    )
    """事务来源（``ItemOrigin``）。"""
    reschedule_count: Mapped[int] = mapped_column(Integer, default=0)
    previous_start_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    previous_deadline_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    """最近一次改期之前的开始 / 截止时间，看板与日历用来显示「原定时间」。没改过期则为空。"""
    read_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    """最近一次读过的时刻；为空即未读。延后到点后早于 ``snoozed_until`` 的也算未读（判定见 ``item_dao``）。"""
    snoozed_until: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    """延后到什么时候；到点后保留原值，事务据此排进「延后到点」分组，确认、忽略、纠正时清空。"""
    is_starred: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    gmt_create: Mapped[int] = mapped_column(BigInteger)
    gmt_modified: Mapped[int] = mapped_column(BigInteger)

    sources: Mapped[list["ItemSource"]] = relationship(back_populates="item", cascade="all, delete-orphan")


class ItemSource(Base):
    """事务与原始消息的多对多关系，用于溯源。不带 ``user_id``：读写时经 ``notice_item.user_id`` 校验归属。"""

    __tablename__ = "item_source"
    # 主键以 item_id 开头，按消息反查（来源 QQ、删除消息时的外键级联）用不上它
    __table_args__ = (Index("idx_item_source_message", "raw_message_id"),)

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
    user_id: Mapped[int] = owner_column("feedback")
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
    user_id: Mapped[int] = owner_column("bulk_batch")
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
    previous_snoozed_until: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    """操作前的延后时间：确认、忽略会清空它，撤销时恢复。"""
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
    user_id: Mapped[int] = owner_column("llm_usage")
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
    user_id: Mapped[int] = owner_column("notification_log")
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


class QqSlot(Base):
    """LLBot 槽位（系统表）：一行对应 compose 里预置的一组容器，``user_id`` 是当前占用者。

    ``fault`` 非空即「异常」：不参与分配，也不建运行时。密文列一律用系统级 ``SecretBox``。
    """

    __tablename__ = "qq_slot"
    __table_args__ = (
        UniqueConstraint("user_id", "ordinal", name="uq_qq_slot_user_ordinal"),
        UniqueConstraint("user_qq_id", name="uq_qq_slot_user_qq"),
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
    ordinal: Mapped[int | None] = mapped_column(Integer, nullable=True)
    """占用者的第几个接入位置（1 到 ``MAX_ACCOUNT_SLOTS``）；没有占用者时为空，释放后可以再用。"""
    user_qq_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey(USER_QQ_ID_REFERENCE, ondelete=SET_NULL, name="fk_qq_slot_user_qq_id"), nullable=True
    )
    """当前登录的 QQ 档案；还没登录过、或已退出登录时为空。"""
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
    is_token_sync_pending: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    """账号保存的 Auth Token 还没下发到这个槽位。"""
    gmt_create: Mapped[int] = mapped_column(BigInteger)
    gmt_modified: Mapped[int] = mapped_column(BigInteger)


class QqSlotRequest(Base):
    """排队等槽位的用户；先来先得，按 ``(requested_at, user_id)`` 排序。"""

    __tablename__ = "qq_slot_request"
    __table_args__ = (Index("idx_qq_slot_request_order", "requested_at", "user_id"),)

    user_id: Mapped[int] = owner_column("qq_slot_request", primary_key=True)
    requested_at: Mapped[int] = mapped_column(BigInteger)
    gmt_create: Mapped[int] = mapped_column(BigInteger)


class StudyAccount(Base):
    """学习平台账号，每个用户每个平台一个；账号、密码、会话都是 ``SecretBox.for_user`` 的密文。"""

    __tablename__ = "study_account"
    __table_args__ = (
        UniqueConstraint("user_id", "platform", name="uq_study_account_user_platform"),
        Index("idx_study_account_next_sync", "next_sync_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = owner_column("study_account")
    platform: Mapped[str] = mapped_column(String(SHORT_STRING_LENGTH))
    account_cipher: Mapped[str] = mapped_column(Text, default="", server_default="")
    """登录账号的密文；扫码绑定的为空串。"""
    password_cipher: Mapped[str] = mapped_column(Text, default="", server_default="")
    """密码的密文；扫码绑定的为空串，会话失效后要重新扫码。"""
    session_cipher: Mapped[str] = mapped_column(Text, default="", server_default="")
    """登录会话的密文（格式见 ``manager/study/session.py``）。"""
    state: Mapped[str] = mapped_column(String(SHORT_STRING_LENGTH), default=StudyAccountState.SYNCING)
    """账号状态（``StudyAccountState``，不会是 ``UNBOUND``）。"""
    state_changed_at: Mapped[int] = mapped_column(BigInteger)
    """最近一次变成现在这个状态的时刻；账号提醒邮件的去重键用它。"""
    bound_at: Mapped[int] = mapped_column(BigInteger)
    """最近一次绑定或重新登录成功的时刻。同步写库前核对它：中途重新绑定过的，这次结果作废。"""
    first_synced_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    """绑定后第一次同步成功的时刻；为空时已有的未交作业不逐条推送，合成一封汇总。"""
    last_success_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    last_complete_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    """最近一次读全的时刻；落后 ``last_success_at`` 太久时，页面提示可能有课程没读到。"""
    next_sync_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    """定时任务最早什么时候再同步；为空表示要等用户处理。"""
    failure_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    """连续失败次数，成功后清零。"""
    gmt_create: Mapped[int] = mapped_column(BigInteger)
    gmt_modified: Mapped[int] = mapped_column(BigInteger)


class StudyTask(Base):
    """学习平台上的一份作业（U校园新版是一个单元）。解绑时删除，已生成的事务保留。"""

    __tablename__ = "study_task"
    __table_args__ = (
        UniqueConstraint("user_id", "platform", "external_key", name="uq_study_task_user_platform_key"),
        Index("idx_study_task_item", "item_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = owner_column("study_task")
    platform: Mapped[str] = mapped_column(String(SHORT_STRING_LENGTH))
    external_key: Mapped[str] = mapped_column(String(MAX_EXTERNAL_KEY_LENGTH))
    course_key: Mapped[str] = mapped_column(String(MAX_COURSE_KEY_LENGTH))
    course_name: Mapped[str] = mapped_column(String(MAX_COURSE_NAME_LENGTH))
    unit_name: Mapped[str] = mapped_column(String(MAX_UNIT_NAME_LENGTH), default="", server_default="")
    title: Mapped[str] = mapped_column(String(MAX_TASK_TITLE_LENGTH))
    edition: Mapped[str] = mapped_column(
        String(SHORT_STRING_LENGTH), default=StudyEdition.NONE, server_default=StudyEdition.NONE.value
    )
    state: Mapped[str] = mapped_column(String(SHORT_STRING_LENGTH))
    """作业状态（``StudyTaskState``）。"""
    start_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    deadline_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    done_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    total_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    url: Mapped[str] = mapped_column(String(MAX_TASK_URL_LENGTH), default="", server_default="")
    checked_at: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")
    """上次确认截止时间的时刻；0 表示还没确认过。"""
    submitted_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    """同步发现它变成已交的时刻；绑定时就已经交了的为空。"""
    missing_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    """连续多少次完整同步没再出现。"""
    return_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    """被退回重做的次数，退回推送的去重键用它。"""
    item_id: Mapped[int | None] = mapped_column(
        ForeignKey("notice_item.id", ondelete=SET_NULL, name="fk_study_task_item_id"), nullable=True
    )
    gmt_create: Mapped[int] = mapped_column(BigInteger)
    gmt_modified: Mapped[int] = mapped_column(BigInteger)
