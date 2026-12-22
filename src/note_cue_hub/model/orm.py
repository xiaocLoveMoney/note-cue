"""管理后台自己的 ORM 模型。账号表用共享的 ``note_cue.model.account_orm``。

这里的表在独立的 ``HubBase`` 上，不混进共享的 ``Base``：否则事务前台的迁移一致性测试会看到不该有的表。
两个 metadata 之间不建 ``relationship``，SQLAlchemy 因此不知道先后，插入用户之后要先 ``flush`` 再插入节点。

不存服务器的域名、IP，也不存节点上报的日志文字：能存的字段只有这里列出的。
"""

import secrets

from sqlalchemy import (
    BigInteger,
    Boolean,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    String,
    Text,
    UniqueConstraint,
    false,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from note_cue.consts.auth_consts import TOKEN_HASH_LENGTH
from note_cue.model.account_orm import ACCOUNT_TABLES, CASCADE, AppUser
from note_cue_hub.consts.node_consts import (
    MAX_NODE_NAME_LENGTH,
    NODE_ARCH_LENGTH,
    NODE_PUBLIC_ID_BYTES,
    NODE_PUBLIC_ID_LENGTH,
    UPDATE_ERROR_LENGTH,
    UPDATE_POLICY_LENGTH,
    UPDATE_RESULT_LENGTH,
    UpdatePolicy,
)
from note_cue_hub.consts.release_consts import (
    PAUSE_REASON_LENGTH,
    RELEASE_STATE_LENGTH,
    RELEASE_VERSION_LENGTH,
    SHA256_HEX_LENGTH,
)

HUB_VERSION_TABLE = "hub_alembic_version"
"""管理后台迁移的版本表，不与事务前台的 ``alembic_version`` 混用。"""


def new_public_id() -> str:
    """新节点的公开标识：随机十六进制，出现在网址里。"""
    return secrets.token_hex(NODE_PUBLIC_ID_BYTES)


class HubBase(DeclarativeBase):
    """管理后台业务表的基类。"""


class Node(HubBase):
    """一台用户自带的服务器。除名字外的运行信息都由节点上报，内容不可信，只用于显示与灰度。"""

    __tablename__ = "node"
    __table_args__ = (
        UniqueConstraint("public_id", name="uq_node_public_id"),
        UniqueConstraint("token_hash", name="uq_node_token_hash"),
        Index("idx_node_user", "user_id", "id"),
        Index("idx_node_last_seen", "last_seen_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    public_id: Mapped[str] = mapped_column(String(NODE_PUBLIC_ID_LENGTH), default=new_public_id)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey(AppUser.__table__.c.id, ondelete=CASCADE, name="fk_node_user_id")
    )
    name: Mapped[str] = mapped_column(String(MAX_NODE_NAME_LENGTH))
    token_hash: Mapped[str | None] = mapped_column(String(TOKEN_HASH_LENGTH), nullable=True)
    """节点令牌的 SHA-256；没登记过或已吊销为空。"""
    arch: Mapped[str] = mapped_column(String(NODE_ARCH_LENGTH), default="")
    version: Mapped[str] = mapped_column(String(RELEASE_VERSION_LENGTH), default="")
    """空串表示还没装好。"""
    sequence: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    highest_sequence: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    """成功装过的最高序号；本机回滚后不降低。"""
    update_policy: Mapped[str] = mapped_column(String(UPDATE_POLICY_LENGTH), default=UpdatePolicy.MANUAL)
    is_healthy: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    slots_used: Mapped[int | None] = mapped_column(Integer, nullable=True)
    slots_total: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_update_sequence: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_update_result: Mapped[str] = mapped_column(String(UPDATE_RESULT_LENGTH), default="")
    last_update_error: Mapped[str] = mapped_column(String(UPDATE_ERROR_LENGTH), default="")
    last_update_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    offered_sequence: Mapped[int | None] = mapped_column(Integer, nullable=True)
    """灰度用：最近一次推荐给它的版本。"""
    offered_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    registered_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    last_seen_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    revoked_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    gmt_create: Mapped[int] = mapped_column(BigInteger)
    gmt_modified: Mapped[int] = mapped_column(BigInteger)


class NodeInstallToken(HubBase):
    """一次性安装令牌，只存摘要；消耗用带条件的 UPDATE。"""

    __tablename__ = "node_install_token"
    __table_args__ = (
        UniqueConstraint("token_hash", name="uq_node_install_token_token_hash"),
        Index("idx_node_install_token_node", "node_id", "id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    node_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("node.id", ondelete=CASCADE, name="fk_node_install_token_node_id")
    )
    token_hash: Mapped[str] = mapped_column(String(TOKEN_HASH_LENGTH))
    expires_at: Mapped[int] = mapped_column(BigInteger)
    used_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    gmt_create: Mapped[int] = mapped_column(BigInteger)


class Release(HubBase):
    """一个已发布的版本。``sequence`` 是签名清单里只增不减的发布序号，不由数据库生成。"""

    __tablename__ = "release"
    __table_args__ = (UniqueConstraint("version", name="uq_release_version"),)

    sequence: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    version: Mapped[str] = mapped_column(String(RELEASE_VERSION_LENGTH))
    min_sequence: Mapped[int] = mapped_column(Integer)
    security_sequence: Mapped[int] = mapped_column(Integer)
    install_sha256: Mapped[str] = mapped_column(String(SHA256_HEX_LENGTH))
    notes: Mapped[str] = mapped_column(Text, default="")
    state: Mapped[str] = mapped_column(String(RELEASE_STATE_LENGTH))
    created_at: Mapped[int] = mapped_column(BigInteger)
    canary_started_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    rollout_started_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    pause_reason: Mapped[str] = mapped_column(String(PAUSE_REASON_LENGTH), default="")
    gmt_create: Mapped[int] = mapped_column(BigInteger)
    gmt_modified: Mapped[int] = mapped_column(BigInteger)


def build_hub_metadata() -> MetaData:
    """管理后台数据库的完整结构：共享的账号表加 ``HubBase`` 的表，合并成一份新的 metadata。

    迁移与测试用它。不能直接用 ``Base.metadata``：同一进程里加载过事务前台的 ``orm.py`` 时，它还含业务表。
    """
    metadata = MetaData()
    for table in (*ACCOUNT_TABLES, *HubBase.metadata.sorted_tables):
        table.to_metadata(metadata)
    return metadata
