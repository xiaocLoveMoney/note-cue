"""hub initial: shared account tables, node, node_install_token, release

Revision ID: 9a3d6c1e7f40
Revises:
Create Date: 2026-12-22 12:00:00.000000

一次建好管理后台的全部表，并插入 owner 占位行（用户名、邮箱为占位值，口令为空，必须改口令）；
真实值由启动时的 ``OwnerBootstrap`` 填。

账号表的结构与事务前台一致，但建表语句在这里写全，不调用前台的迁移脚本：两个应用各自升级，互不牵连。
以后改 ``account_orm.py`` 要同时在两边各写一条迁移，漏了由 ``tests/hub/test_hub_migration.py`` 发现。

迁移不读环境变量、不做哈希，SQLite 与 PostgreSQL 共用同一份脚本。
"""

import secrets
import time
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "9a3d6c1e7f40"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

MILLIS_PER_SECOND = 1000
OWNER_ROLE = "owner"
ACTIVE_STATUS = "active"
OWNER_USERNAME = "owner"
OWNER_EMAIL = "owner@localhost.invalid"
INITIAL_SESSION_VERSION = "1"
USER_TABLE = "app_user"
CASCADE = "CASCADE"
SET_NULL = "SET NULL"
INVITE_FOREIGN_KEY = "fk_app_user_invite_id"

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
"""账号标识：建号时随机生成、与 id 无关，会话里一并保存并校验。"""
PUBLIC_ID_LENGTH = 32
TINY_STRING = 16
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


def _create_account_tables() -> None:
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
        batch_op.create_foreign_key(INVITE_FOREIGN_KEY, "invite_code", ["invite_id"], ["id"], ondelete=SET_NULL)
    op.create_table(
        "auth_token",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("purpose", sa.String(length=SHORT_STRING), nullable=False),
        sa.Column("token_hash", sa.String(length=TOKEN_HASH_LENGTH), nullable=False),
        sa.Column("expires_at", sa.BigInteger(), nullable=False),
        sa.Column("used_at", sa.BigInteger(), nullable=True),
        sa.Column("gmt_create", sa.BigInteger(), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["app_user.id"], name="fk_auth_token_user_id", ondelete=CASCADE),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("token_hash", name="uq_auth_token_token_hash"),
    )
    op.create_index("idx_auth_token_user_purpose", "auth_token", ["user_id", "purpose"])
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
        "app_setting",
        sa.Column("key", sa.String(length=SETTING_KEY_LENGTH), nullable=False),
        sa.Column("value", sa.Text(), nullable=False),
        sa.Column("gmt_create", sa.BigInteger(), nullable=False),
        sa.Column("gmt_modified", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("key"),
    )


def _create_hub_tables() -> None:
    op.create_table(
        "node",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("public_id", sa.String(length=PUBLIC_ID_LENGTH), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=SHORT_STRING), nullable=False),
        sa.Column("token_hash", sa.String(length=TOKEN_HASH_LENGTH), nullable=True),
        sa.Column("arch", sa.String(length=TINY_STRING), nullable=False),
        sa.Column("version", sa.String(length=SHORT_STRING), nullable=False),
        sa.Column("sequence", sa.Integer(), server_default="0", nullable=False),
        sa.Column("highest_sequence", sa.Integer(), server_default="0", nullable=False),
        sa.Column("update_policy", sa.String(length=TINY_STRING), nullable=False),
        sa.Column("is_healthy", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("slots_used", sa.Integer(), nullable=True),
        sa.Column("slots_total", sa.Integer(), nullable=True),
        sa.Column("last_update_sequence", sa.Integer(), nullable=True),
        sa.Column("last_update_result", sa.String(length=TINY_STRING), nullable=False),
        sa.Column("last_update_error", sa.String(length=SHORT_STRING), nullable=False),
        sa.Column("last_update_at", sa.BigInteger(), nullable=True),
        sa.Column("offered_sequence", sa.Integer(), nullable=True),
        sa.Column("offered_at", sa.BigInteger(), nullable=True),
        sa.Column("registered_at", sa.BigInteger(), nullable=True),
        sa.Column("last_seen_at", sa.BigInteger(), nullable=True),
        sa.Column("revoked_at", sa.BigInteger(), nullable=True),
        sa.Column("gmt_create", sa.BigInteger(), nullable=False),
        sa.Column("gmt_modified", sa.BigInteger(), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["app_user.id"], name="fk_node_user_id", ondelete=CASCADE),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("public_id", name="uq_node_public_id"),
        sa.UniqueConstraint("token_hash", name="uq_node_token_hash"),
    )
    op.create_index("idx_node_user", "node", ["user_id", "id"])
    op.create_index("idx_node_last_seen", "node", ["last_seen_at"])
    op.create_table(
        "node_install_token",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("node_id", sa.Integer(), nullable=False),
        sa.Column("token_hash", sa.String(length=TOKEN_HASH_LENGTH), nullable=False),
        sa.Column("expires_at", sa.BigInteger(), nullable=False),
        sa.Column("used_at", sa.BigInteger(), nullable=True),
        sa.Column("gmt_create", sa.BigInteger(), nullable=False),
        sa.ForeignKeyConstraint(["node_id"], ["node.id"], name="fk_node_install_token_node_id", ondelete=CASCADE),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("token_hash", name="uq_node_install_token_token_hash"),
    )
    op.create_index("idx_node_install_token_node", "node_install_token", ["node_id", "id"])
    op.create_table(
        "release",
        sa.Column("sequence", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("version", sa.String(length=SHORT_STRING), nullable=False),
        sa.Column("min_sequence", sa.Integer(), nullable=False),
        sa.Column("security_sequence", sa.Integer(), nullable=False),
        sa.Column("install_sha256", sa.String(length=TOKEN_HASH_LENGTH), nullable=False),
        sa.Column("notes", sa.Text(), nullable=False),
        sa.Column("state", sa.String(length=TINY_STRING), nullable=False),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.Column("canary_started_at", sa.BigInteger(), nullable=True),
        sa.Column("rollout_started_at", sa.BigInteger(), nullable=True),
        sa.Column("pause_reason", sa.String(length=SHORT_STRING), nullable=False),
        sa.Column("gmt_create", sa.BigInteger(), nullable=False),
        sa.Column("gmt_modified", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("sequence"),
        sa.UniqueConstraint("version", name="uq_release_version"),
    )


def _insert_owner() -> None:
    now = int(time.time() * MILLIS_PER_SECOND)
    op.get_bind().execute(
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


def upgrade() -> None:
    """建好全部表并插入 owner 占位行。"""
    _create_account_tables()
    _create_hub_tables()
    _insert_owner()


def downgrade() -> None:
    """删除全部表。"""
    for table in ("release", "node_install_token", "node", "app_setting", "audit_log", "auth_token"):
        op.drop_table(table)
    # app_user 与 invite_code 互相引用：先去掉补上的那条外键
    with op.batch_alter_table(USER_TABLE, table_kwargs=USER_TABLE_KWARGS) as batch_op:
        batch_op.drop_constraint(INVITE_FOREIGN_KEY, type_="foreignkey")
    op.drop_table("invite_code")
    op.drop_table(USER_TABLE)
