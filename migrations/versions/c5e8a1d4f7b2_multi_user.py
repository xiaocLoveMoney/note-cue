"""multi user: accounts, invites, audit, per-user settings and profile; user_id on business tables

Revision ID: c5e8a1d4f7b2
Revises: e6b1c4d8f203
Create Date: 2026-12-21 12:00:00.000000

升级：

1. 建新表 ``app_user`` ``invite_code`` ``auth_token`` ``audit_log`` ``user_setting`` ``user_profile`` ``announcement``。
2. 插入 owner 占位行（用户名 / 邮箱为占位值、口令为空、必须改口令）；真实值由启动时的 ``BootstrapService`` 填。
3. 业务表加 ``user_id`` 并全部回填为 owner，再改主键、唯一约束与索引。
4. ``app_setting`` 里的个人键搬到 owner 的 ``user_setting``；``session_version`` 键删除。
5. 单用户版存在 ``app_setting.dashboard_password_hash`` 的看板口令哈希（scrypt）原样搬到 owner 的 ``password_hash``：
   哈希不可逆，不能在这里换算法；应用能校验 scrypt，owner 首次登录成功后改存 argon2id。这是本人设过、正在用的口令，
   所以不要求改口令。格式不对的不搬，按没有口令处理（启动时用 ``DASHBOARD_PASSWORD`` 引导）。
6. ``app_setting.calendar_token`` 是用 ``SESSION_SECRET`` 加密的密文，迁移解不开，留在原处，由 ``BootstrapService``
   解密后把摘要写到 owner 的 ``calendar_token_hash``。

迁移不读环境变量、不读配置文件、不做哈希；同一份脚本在 SQLite 与 PostgreSQL 上都能跑（改表一律 batch 模式，
约束与索引显式命名，数据回填用 SQLAlchemy Core）。

降级：旧版本是单用户，只保留 owner 的数据，其他用户的业务数据删除；owner 的个人设置搬回 ``app_setting``
（其中的密钥是按用户派生的密钥加密的，旧版本解不开，需要在设置页重新填写）。

owner 的口令哈希仍是 scrypt（升级后没登录过）时搬回去；已是 argon2id 的旧版本不认识，不搬，旧版本回到用
``DASHBOARD_PASSWORD`` 引导（``.env`` 里必须有）。日历 token 只剩摘要，转移过的在旧版本里显示为已关闭，重新生成即可。
"""

import secrets
import time
import warnings
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c5e8a1d4f7b2"
down_revision: str | Sequence[str] | None = "e6b1c4d8f203"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

MILLIS_PER_SECOND = 1000
OWNER_ROLE = "owner"
ACTIVE_STATUS = "active"
OWNER_USERNAME = "owner"
OWNER_EMAIL = "owner@localhost.invalid"
INITIAL_SESSION_VERSION = "1"
USER_TABLE = "app_user"
USER_ID = "user_id"
CASCADE = "CASCADE"
SET_NULL = "SET NULL"
SESSION_VERSION_SETTING = "session_version"
PASSWORD_HASH_SETTING = "dashboard_password_hash"  # noqa: S105 -- 设置项的键名，不是口令
SCRYPT_PREFIX = "scrypt$"
"""单用户版口令哈希的格式前缀。"""
PERSONAL_SETTING_KEYS = (
    "mail_to",
    "mail_enabled",
    "llm_api_key",
    "llm_base_url",
    "llm_model",
    "llm_daily_budget_usd",
    "smtp_host",
    "smtp_port",
    "smtp_security",
    "smtp_user",
    "smtp_password",
    "bark_key",
    "bark_server",
    "mail_html_template",
    "ui_layout",
    "ui_default_home",
    "calendar_show_ignored",
    "proxy_url",
)
"""搬到 ``user_setting`` 的个人设置键（与 ``UserSettingKey`` 一致；迁移里写死，不依赖应用代码）。"""
LEGACY_UNKNOWN_KEYS = ("proxy_url",)
"""旧版本不认识的个人键，降级时直接丢弃。"""
TENANT_TABLES = (
    "group_info",
    "sync_cursor",
    "raw_message",
    "notice_item",
    "feedback",
    "llm_usage",
    "notification_log",
    "bulk_batch",
)
"""加 ``user_id`` 的业务表。"""
PRIMARY_KEY_WARNING = ".*specifies columns 'group_id' as primary_key=True"
"""SQLite 重建表改主键时 SQLAlchemy 发出的预期警告。"""
UNIQUE_NAMING = {"uq": "uq_%(table_name)s_%(column_0_name)s"}
"""SQLite 里未命名的唯一约束在 batch 模式下按这个规则取名，才能删掉。"""

SHORT_STRING = 32
USERNAME_LENGTH = 32
EMAIL_LENGTH = 254
NICKNAME_LENGTH = 64
HASH_LENGTH = 255
TOKEN_HASH_LENGTH = 64
NOTE_LENGTH = 128
CLIENT_IP_LENGTH = 45
SETTING_KEY_LENGTH = 64
ACCOUNT_KEY_LENGTH = 64
ACCOUNT_KEY_BYTES = 32
"""账号标识：建号时随机生成、与 id 无关，会话里一并保存并校验（SQLite 删号后 id 可能被复用）。"""
USER_TABLE_KWARGS = {"sqlite_autoincrement": True}
"""SQLite 下 ``app_user`` 用 AUTOINCREMENT，删号后 id 不再被新账号复用；batch 重建表时也要带上。"""

user_table = sa.table(
    USER_TABLE,
    sa.column("id", sa.Integer()),
    sa.column("username", sa.String()),
    sa.column("email", sa.String()),
    sa.column("nickname", sa.String()),
    sa.column("password_hash", sa.String()),
    sa.column("role", sa.String()),
    sa.column("status", sa.String()),
    sa.column("is_email_verified", sa.Boolean()),
    sa.column("must_change_password", sa.Boolean()),
    sa.column("session_version", sa.Integer()),
    sa.column("account_key", sa.String()),
    sa.column("recovery_code_hashes", sa.JSON()),
    sa.column("gmt_create", sa.BigInteger()),
    sa.column("gmt_modified", sa.BigInteger()),
)
app_setting_table = sa.table(
    "app_setting",
    sa.column("key", sa.String()),
    sa.column("value", sa.Text()),
    sa.column("gmt_create", sa.BigInteger()),
    sa.column("gmt_modified", sa.BigInteger()),
)
user_setting_table = sa.table(
    "user_setting",
    sa.column(USER_ID, sa.Integer()),
    sa.column("key", sa.String()),
    sa.column("value", sa.Text()),
    sa.column("gmt_create", sa.BigInteger()),
    sa.column("gmt_modified", sa.BigInteger()),
)


def _tenant_table(name: str, *extra: str) -> sa.TableClause:
    return sa.table(name, sa.column(USER_ID, sa.Integer()), *(sa.column(column) for column in extra))


def _now_millis() -> int:
    return int(time.time() * MILLIS_PER_SECOND)


def _unique_constraint_name(table: str, columns: list[str]) -> str | None:
    """按列找唯一约束的实际名字；SQLite 里未命名的约束返回 None。"""
    for constraint in sa.inspect(op.get_bind()).get_unique_constraints(table):
        if constraint["column_names"] == columns:
            return constraint["name"]
    return None


def _primary_key_name(table: str) -> str | None:
    """主键约束的实际名字；PostgreSQL 为 ``<表>_pkey``，SQLite 未命名时为 None。"""
    return sa.inspect(op.get_bind()).get_pk_constraint(table).get("name")


def _create_user_tables() -> None:
    op.create_table(
        USER_TABLE,
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("username", sa.String(length=USERNAME_LENGTH), nullable=False),
        sa.Column("email", sa.String(length=EMAIL_LENGTH), nullable=False),
        sa.Column("nickname", sa.String(length=NICKNAME_LENGTH), nullable=False),
        sa.Column("password_hash", sa.String(length=HASH_LENGTH), nullable=False),
        sa.Column("role", sa.String(length=SHORT_STRING), nullable=False),
        sa.Column("status", sa.String(length=SHORT_STRING), nullable=False),
        sa.Column("is_email_verified", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("must_change_password", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("session_version", sa.Integer(), server_default=INITIAL_SESSION_VERSION, nullable=False),
        sa.Column("account_key", sa.String(length=ACCOUNT_KEY_LENGTH), nullable=False),
        sa.Column("totp_secret", sa.Text(), nullable=True),
        sa.Column("totp_last_step", sa.BigInteger(), nullable=True),
        sa.Column("recovery_code_hashes", sa.JSON(), nullable=False),
        sa.Column("calendar_token_hash", sa.String(length=TOKEN_HASH_LENGTH), nullable=True),
        sa.Column("invite_id", sa.Integer(), nullable=True),
        sa.Column("invited_by", sa.Integer(), nullable=True),
        sa.Column("approved_by", sa.Integer(), nullable=True),
        sa.Column("approved_at", sa.BigInteger(), nullable=True),
        sa.Column("last_login_at", sa.BigInteger(), nullable=True),
        sa.Column("gmt_create", sa.BigInteger(), nullable=False),
        sa.Column("gmt_modified", sa.BigInteger(), nullable=False),
        sa.ForeignKeyConstraint(["invited_by"], ["app_user.id"], name="fk_app_user_invited_by", ondelete=SET_NULL),
        sa.ForeignKeyConstraint(["approved_by"], ["app_user.id"], name="fk_app_user_approved_by", ondelete=SET_NULL),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("username", name="uq_app_user_username"),
        sa.UniqueConstraint("email", name="uq_app_user_email"),
        sa.UniqueConstraint("calendar_token_hash", name="uq_app_user_calendar_token_hash"),
        sa.UniqueConstraint("account_key", name="uq_app_user_account_key"),
        **USER_TABLE_KWARGS,
    )
    op.create_table(
        "invite_code",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("code_hash", sa.String(length=TOKEN_HASH_LENGTH), nullable=False),
        sa.Column("note", sa.String(length=NOTE_LENGTH), nullable=False),
        sa.Column("max_uses", sa.Integer(), nullable=False),
        sa.Column("used_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("expires_at", sa.BigInteger(), nullable=True),
        sa.Column("is_revoked", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("created_by", sa.Integer(), nullable=True),
        sa.Column("gmt_create", sa.BigInteger(), nullable=False),
        sa.Column("gmt_modified", sa.BigInteger(), nullable=False),
        sa.ForeignKeyConstraint(["created_by"], ["app_user.id"], name="fk_invite_code_created_by", ondelete=SET_NULL),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("code_hash", name="uq_invite_code_code_hash"),
    )
    # app_user 与 invite_code 互相引用：两张表都建好之后再补这条外键
    with op.batch_alter_table(USER_TABLE, table_kwargs=USER_TABLE_KWARGS) as batch_op:
        batch_op.create_foreign_key("fk_app_user_invite_id", "invite_code", ["invite_id"], ["id"], ondelete=SET_NULL)
    op.create_table(
        "auth_token",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column(USER_ID, sa.Integer(), nullable=False),
        sa.Column("purpose", sa.String(length=SHORT_STRING), nullable=False),
        sa.Column("token_hash", sa.String(length=TOKEN_HASH_LENGTH), nullable=False),
        sa.Column("expires_at", sa.BigInteger(), nullable=False),
        sa.Column("used_at", sa.BigInteger(), nullable=True),
        sa.Column("gmt_create", sa.BigInteger(), nullable=False),
        sa.ForeignKeyConstraint([USER_ID], ["app_user.id"], name="fk_auth_token_user_id", ondelete=CASCADE),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("token_hash", name="uq_auth_token_token_hash"),
    )
    op.create_index("idx_auth_token_user_purpose", "auth_token", [USER_ID, "purpose"])
    op.create_table(
        "audit_log",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("actor_id", sa.Integer(), nullable=True),
        sa.Column("actor_name", sa.String(length=USERNAME_LENGTH), nullable=False),
        sa.Column("action", sa.String(length=SHORT_STRING), nullable=False),
        sa.Column("target_user_id", sa.Integer(), nullable=True),
        sa.Column("target_name", sa.String(length=USERNAME_LENGTH), nullable=False),
        sa.Column("detail", sa.JSON(), nullable=False),
        sa.Column("client_ip", sa.String(length=CLIENT_IP_LENGTH), nullable=False),
        sa.Column("gmt_create", sa.BigInteger(), nullable=False),
        sa.ForeignKeyConstraint(["actor_id"], ["app_user.id"], name="fk_audit_log_actor_id", ondelete=SET_NULL),
        sa.ForeignKeyConstraint(
            ["target_user_id"], ["app_user.id"], name="fk_audit_log_target_user_id", ondelete=SET_NULL
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("idx_audit_log_create", "audit_log", ["gmt_create"])
    op.create_index("idx_audit_log_action_create", "audit_log", ["action", "gmt_create"])
    op.create_index("idx_audit_log_target_create", "audit_log", ["target_user_id", "gmt_create"])
    op.create_table(
        "user_setting",
        sa.Column(USER_ID, sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("key", sa.String(length=SETTING_KEY_LENGTH), nullable=False),
        sa.Column("value", sa.Text(), nullable=False),
        sa.Column("gmt_create", sa.BigInteger(), nullable=False),
        sa.Column("gmt_modified", sa.BigInteger(), nullable=False),
        sa.ForeignKeyConstraint([USER_ID], ["app_user.id"], name="fk_user_setting_user_id", ondelete=CASCADE),
        sa.PrimaryKeyConstraint(USER_ID, "key", name="pk_user_setting"),
    )
    op.create_table(
        "user_profile",
        sa.Column(USER_ID, sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("identity", sa.JSON(), nullable=False),
        sa.Column("roles", sa.JSON(), nullable=False),
        sa.Column("interests", sa.JSON(), nullable=False),
        sa.Column("ignore_topics", sa.JSON(), nullable=False),
        sa.Column("alert_keywords", sa.JSON(), nullable=False),
        sa.Column("gmt_create", sa.BigInteger(), nullable=False),
        sa.Column("gmt_modified", sa.BigInteger(), nullable=False),
        sa.ForeignKeyConstraint([USER_ID], ["app_user.id"], name="fk_user_profile_user_id", ondelete=CASCADE),
        sa.PrimaryKeyConstraint(USER_ID),
    )
    op.create_table(
        "announcement",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("created_by", sa.Integer(), nullable=True),
        sa.Column("gmt_create", sa.BigInteger(), nullable=False),
        sa.Column("gmt_modified", sa.BigInteger(), nullable=False),
        sa.ForeignKeyConstraint(["created_by"], ["app_user.id"], name="fk_announcement_created_by", ondelete=SET_NULL),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("idx_announcement_active_create", "announcement", ["is_active", "gmt_create"])


def _insert_owner(now: int) -> int:
    bind = op.get_bind()
    bind.execute(
        user_table.insert().values(
            username=OWNER_USERNAME,
            email=OWNER_EMAIL,
            nickname="",
            password_hash="",
            role=OWNER_ROLE,
            status=ACTIVE_STATUS,
            is_email_verified=False,
            must_change_password=True,
            session_version=int(INITIAL_SESSION_VERSION),
            account_key=secrets.token_urlsafe(ACCOUNT_KEY_BYTES),
            recovery_code_hashes=[],
            gmt_create=now,
            gmt_modified=now,
        )
    )
    return bind.execute(sa.select(user_table.c.id).where(user_table.c.username == OWNER_USERNAME)).scalar_one()


def _add_user_id_columns(owner_id: int) -> None:
    bind = op.get_bind()
    for table in TENANT_TABLES:
        with op.batch_alter_table(table) as batch_op:
            batch_op.add_column(sa.Column(USER_ID, sa.Integer(), nullable=True))
        bind.execute(_tenant_table(table).update().values({USER_ID: owner_id}))


def _require_user_id(batch_op, table: str) -> None:
    batch_op.alter_column(USER_ID, existing_type=sa.Integer(), nullable=False)
    batch_op.create_foreign_key(f"fk_{table}_user_id", USER_TABLE, [USER_ID], ["id"], ondelete=CASCADE)


def _replace_primary_key(table: str, name: str) -> None:
    old_name = _primary_key_name(table)
    # SQLite 按重建表处理，临时表反射出的旧主键与新主键不一致时 SQLAlchemy 会警告并采用新主键，这正是要的结果
    with warnings.catch_warnings(), op.batch_alter_table(table) as batch_op:
        warnings.filterwarnings("ignore", message=PRIMARY_KEY_WARNING, category=sa.exc.SAWarning)
        _require_user_id(batch_op, table)
        if old_name:
            batch_op.drop_constraint(old_name, type_="primary")
        batch_op.create_primary_key(name, [USER_ID, "group_id"])


def _upgrade_constraints() -> None:
    _replace_primary_key("group_info", "pk_group_info")
    _replace_primary_key("sync_cursor", "pk_sync_cursor")
    with op.batch_alter_table("raw_message") as batch_op:
        _require_user_id(batch_op, "raw_message")
        batch_op.drop_constraint("uq_raw_message_group_message", type_="unique")
        batch_op.create_unique_constraint("uq_raw_message_user_group_message", [USER_ID, "group_id", "message_id"])
        batch_op.drop_index("idx_raw_message_pending")
        batch_op.drop_index("idx_raw_message_group_sent")
        batch_op.drop_index("idx_raw_message_group_sender_sent")
        batch_op.create_index("idx_raw_message_pending", [USER_ID, "is_processed", "prefilter_result", "sent_at"])
        batch_op.create_index("idx_raw_message_group_sent", [USER_ID, "group_id", "sent_at"])
        batch_op.create_index("idx_raw_message_group_sender_sent", [USER_ID, "group_id", "sender_id", "sent_at"])
    with op.batch_alter_table("notice_item") as batch_op:
        _require_user_id(batch_op, "notice_item")
        batch_op.drop_index("idx_notice_item_fingerprint")
        batch_op.drop_index("idx_notice_item_status_create")
        batch_op.create_index("idx_notice_item_fingerprint", [USER_ID, "fingerprint"])
        batch_op.create_index("idx_notice_item_status_create", [USER_ID, "status", "gmt_create"])
    with op.batch_alter_table("feedback") as batch_op:
        _require_user_id(batch_op, "feedback")
        batch_op.create_index("idx_feedback_user_create", [USER_ID, "gmt_create"])
    with op.batch_alter_table("llm_usage") as batch_op:
        _require_user_id(batch_op, "llm_usage")
        batch_op.drop_index("ix_llm_usage_day")
        batch_op.create_index("idx_llm_usage_user_day", [USER_ID, "day"])
    with op.batch_alter_table("bulk_batch") as batch_op:
        _require_user_id(batch_op, "bulk_batch")
        batch_op.drop_index("idx_bulk_batch_create")
        batch_op.create_index("idx_bulk_batch_create", [USER_ID, "gmt_create"])
    dedup_name = _unique_constraint_name("notification_log", ["dedup_key"]) or "uq_notification_log_dedup_key"
    with op.batch_alter_table("notification_log", naming_convention=UNIQUE_NAMING) as batch_op:
        _require_user_id(batch_op, "notification_log")
        batch_op.drop_constraint(dedup_name, type_="unique")
        batch_op.create_unique_constraint("uq_notification_log_user_dedup_key", [USER_ID, "dedup_key"])


def _move_personal_settings(owner_id: int) -> None:
    bind = op.get_bind()
    rows = bind.execute(sa.select(app_setting_table).where(app_setting_table.c.key.in_(PERSONAL_SETTING_KEYS))).all()
    if rows:
        bind.execute(
            user_setting_table.insert(),
            [
                {
                    USER_ID: owner_id,
                    "key": row.key,
                    "value": row.value,
                    "gmt_create": row.gmt_create,
                    "gmt_modified": row.gmt_modified,
                }
                for row in rows
            ],
        )
    obsolete = (*PERSONAL_SETTING_KEYS, SESSION_VERSION_SETTING)
    bind.execute(app_setting_table.delete().where(app_setting_table.c.key.in_(obsolete)))


def _move_password_hash(owner_id: int) -> None:
    bind = op.get_bind()
    is_password_row = app_setting_table.c.key == PASSWORD_HASH_SETTING
    encoded = bind.execute(sa.select(app_setting_table.c.value).where(is_password_row)).scalar_one_or_none()
    if encoded and encoded.startswith(SCRYPT_PREFIX) and len(encoded) <= HASH_LENGTH:
        bind.execute(
            user_table.update()
            .where(user_table.c.id == owner_id)
            .values(password_hash=encoded, must_change_password=False)
        )
    bind.execute(app_setting_table.delete().where(is_password_row))


def upgrade() -> None:
    """Upgrade schema：见模块说明。"""
    now = _now_millis()
    _create_user_tables()
    owner_id = _insert_owner(now)
    _add_user_id_columns(owner_id)
    _upgrade_constraints()
    _move_personal_settings(owner_id)
    _move_password_hash(owner_id)


# ---------------------------------------------------------------- downgrade


def _owner_id() -> int | None:
    bind = op.get_bind()
    statement = sa.select(user_table.c.id).where(user_table.c.role == OWNER_ROLE).order_by(user_table.c.id).limit(1)
    return bind.execute(statement).scalar_one_or_none()


def _delete_other_users_data(owner_id: int | None) -> None:
    """旧版本是单用户：只保留 owner 的业务数据。迁移时外键约束不生效，关联表要自己先删。"""
    bind = op.get_bind()
    notice_item = _tenant_table("notice_item", "id")
    raw_message = _tenant_table("raw_message", "id")
    item_source = sa.table("item_source", sa.column("item_id"), sa.column("raw_message_id"))

    def is_other(table: sa.TableClause) -> sa.ColumnElement[bool]:
        return sa.true() if owner_id is None else table.c[USER_ID] != owner_id

    bulk_batch = _tenant_table("bulk_batch", "id")
    bulk_batch_item = sa.table("bulk_batch_item", sa.column("batch_id"))
    other_batches = sa.select(bulk_batch.c.id).where(is_other(bulk_batch))
    bind.execute(bulk_batch_item.delete().where(bulk_batch_item.c.batch_id.in_(other_batches)))
    other_items = sa.select(notice_item.c.id).where(is_other(notice_item))
    other_messages = sa.select(raw_message.c.id).where(is_other(raw_message))
    bind.execute(
        item_source.delete().where(
            sa.or_(item_source.c.item_id.in_(other_items), item_source.c.raw_message_id.in_(other_messages))
        )
    )
    for name in (
        "bulk_batch",
        "feedback",
        "notification_log",
        "llm_usage",
        "notice_item",
        "raw_message",
        "sync_cursor",
        "group_info",
    ):
        table = _tenant_table(name)
        bind.execute(table.delete().where(is_other(table)))


def _restore_personal_settings(owner_id: int | None) -> None:
    if owner_id is None:
        return
    bind = op.get_bind()
    restorable = tuple(key for key in PERSONAL_SETTING_KEYS if key not in LEGACY_UNKNOWN_KEYS)
    rows = bind.execute(
        sa.select(user_setting_table).where(
            user_setting_table.c[USER_ID] == owner_id, user_setting_table.c.key.in_(restorable)
        )
    ).all()
    if rows:
        bind.execute(app_setting_table.delete().where(app_setting_table.c.key.in_([row.key for row in rows])))
        bind.execute(
            app_setting_table.insert(),
            [
                {"key": row.key, "value": row.value, "gmt_create": row.gmt_create, "gmt_modified": row.gmt_modified}
                for row in rows
            ],
        )


def _restore_password_hash(owner_id: int | None, now: int) -> None:
    if owner_id is None:
        return
    bind = op.get_bind()
    encoded = bind.execute(sa.select(user_table.c.password_hash).where(user_table.c.id == owner_id)).scalar_one()
    if encoded.startswith(SCRYPT_PREFIX):
        bind.execute(
            app_setting_table.insert().values(
                key=PASSWORD_HASH_SETTING, value=encoded, gmt_create=now, gmt_modified=now
            )
        )


def _restore_primary_key(table: str, name: str) -> None:
    with op.batch_alter_table(table) as batch_op:
        batch_op.drop_constraint(f"fk_{table}_user_id", type_="foreignkey")
        batch_op.drop_constraint(name, type_="primary")
        batch_op.create_primary_key(f"{table}_pkey", ["group_id"])
        batch_op.drop_column(USER_ID)


def _downgrade_constraints() -> None:
    with op.batch_alter_table("bulk_batch") as batch_op:
        batch_op.drop_constraint("fk_bulk_batch_user_id", type_="foreignkey")
        batch_op.drop_index("idx_bulk_batch_create")
        batch_op.create_index("idx_bulk_batch_create", ["gmt_create"])
        batch_op.drop_column(USER_ID)
    with op.batch_alter_table("notification_log") as batch_op:
        batch_op.drop_constraint("fk_notification_log_user_id", type_="foreignkey")
        batch_op.drop_constraint("uq_notification_log_user_dedup_key", type_="unique")
        batch_op.create_unique_constraint("uq_notification_log_dedup_key", ["dedup_key"])
        batch_op.drop_column(USER_ID)
    with op.batch_alter_table("llm_usage") as batch_op:
        batch_op.drop_constraint("fk_llm_usage_user_id", type_="foreignkey")
        batch_op.drop_index("idx_llm_usage_user_day")
        batch_op.create_index("ix_llm_usage_day", ["day"])
        batch_op.drop_column(USER_ID)
    with op.batch_alter_table("feedback") as batch_op:
        batch_op.drop_constraint("fk_feedback_user_id", type_="foreignkey")
        batch_op.drop_index("idx_feedback_user_create")
        batch_op.drop_column(USER_ID)
    with op.batch_alter_table("notice_item") as batch_op:
        batch_op.drop_constraint("fk_notice_item_user_id", type_="foreignkey")
        batch_op.drop_index("idx_notice_item_fingerprint")
        batch_op.drop_index("idx_notice_item_status_create")
        batch_op.create_index("idx_notice_item_fingerprint", ["fingerprint"])
        batch_op.create_index("idx_notice_item_status_create", ["status", "gmt_create"])
        batch_op.drop_column(USER_ID)
    with op.batch_alter_table("raw_message") as batch_op:
        batch_op.drop_constraint("fk_raw_message_user_id", type_="foreignkey")
        batch_op.drop_constraint("uq_raw_message_user_group_message", type_="unique")
        batch_op.create_unique_constraint("uq_raw_message_group_message", ["group_id", "message_id"])
        batch_op.drop_index("idx_raw_message_pending")
        batch_op.drop_index("idx_raw_message_group_sent")
        batch_op.drop_index("idx_raw_message_group_sender_sent")
        batch_op.create_index("idx_raw_message_pending", ["is_processed", "prefilter_result", "sent_at"])
        batch_op.create_index("idx_raw_message_group_sent", ["group_id", "sent_at"])
        batch_op.create_index("idx_raw_message_group_sender_sent", ["group_id", "sender_id", "sent_at"])
        batch_op.drop_column(USER_ID)
    _restore_primary_key("sync_cursor", "pk_sync_cursor")
    _restore_primary_key("group_info", "pk_group_info")


def _drop_user_tables() -> None:
    op.drop_index("idx_announcement_active_create", table_name="announcement")
    op.drop_table("announcement")
    op.drop_table("user_profile")
    op.drop_table("user_setting")
    op.drop_index("idx_audit_log_target_create", table_name="audit_log")
    op.drop_index("idx_audit_log_action_create", table_name="audit_log")
    op.drop_index("idx_audit_log_create", table_name="audit_log")
    op.drop_table("audit_log")
    op.drop_index("idx_auth_token_user_purpose", table_name="auth_token")
    op.drop_table("auth_token")
    with op.batch_alter_table(USER_TABLE) as batch_op:
        batch_op.drop_constraint("fk_app_user_invite_id", type_="foreignkey")
    op.drop_table("invite_code")
    op.drop_table(USER_TABLE)


def downgrade() -> None:
    """Downgrade schema：见模块说明。只保留 owner 的数据。"""
    owner_id = _owner_id()
    _delete_other_users_data(owner_id)
    _restore_personal_settings(owner_id)
    _restore_password_hash(owner_id, _now_millis())
    _downgrade_constraints()
    _drop_user_tables()
