"""study platform accounts and tasks, item origin

学习平台（学习通、U校园）的账号与作业两张表；事务加来源 ``origin``，按有没有来源群回填。

Revision ID: a5c8d2e7f914
Revises: d7b4e8f1c203
Create Date: 2026-12-28

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a5c8d2e7f914"
down_revision: str | Sequence[str] | None = "d7b4e8f1c203"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ITEM_TABLE = "notice_item"
ACCOUNT_TABLE = "study_account"
TASK_TABLE = "study_task"
ORIGIN_GROUP = "group"
ORIGIN_MANUAL = "manual"
STATUS_DONE = "done"
STATUS_EXPIRED = "expired"
EDITION_NONE = "none"
SHORT_LENGTH = 32

_item = sa.table(
    ITEM_TABLE,
    sa.column("status", sa.String()),
    sa.column("group_id", sa.BigInteger()),
    sa.column("origin", sa.String()),
)


def upgrade() -> None:
    """Upgrade schema：没有来源群的旧事务都是手动新建的。"""
    with op.batch_alter_table(ITEM_TABLE) as batch_op:
        batch_op.add_column(
            sa.Column("origin", sa.String(length=SHORT_LENGTH), server_default=ORIGIN_GROUP, nullable=False)
        )
    op.execute(_item.update().where(_item.c.group_id.is_(None)).values(origin=ORIGIN_MANUAL))
    op.create_table(
        ACCOUNT_TABLE,
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("user_id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("platform", sa.String(length=SHORT_LENGTH), nullable=False),
        sa.Column("account_cipher", sa.Text(), server_default="", nullable=False),
        sa.Column("password_cipher", sa.Text(), server_default="", nullable=False),
        sa.Column("session_cipher", sa.Text(), server_default="", nullable=False),
        sa.Column("state", sa.String(length=SHORT_LENGTH), nullable=False),
        sa.Column("state_changed_at", sa.BigInteger(), nullable=False),
        sa.Column("bound_at", sa.BigInteger(), nullable=False),
        sa.Column("first_synced_at", sa.BigInteger(), nullable=True),
        sa.Column("last_success_at", sa.BigInteger(), nullable=True),
        sa.Column("last_complete_at", sa.BigInteger(), nullable=True),
        sa.Column("next_sync_at", sa.BigInteger(), nullable=True),
        sa.Column("failure_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("gmt_create", sa.BigInteger(), nullable=False),
        sa.Column("gmt_modified", sa.BigInteger(), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["app_user.id"], name="fk_study_account_user_id", ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", "platform", name="uq_study_account_user_platform"),
    )
    op.create_index("idx_study_account_next_sync", ACCOUNT_TABLE, ["next_sync_at"])
    op.create_table(
        TASK_TABLE,
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("user_id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("platform", sa.String(length=SHORT_LENGTH), nullable=False),
        sa.Column("external_key", sa.String(length=160), nullable=False),
        sa.Column("course_key", sa.String(length=128), nullable=False),
        sa.Column("course_name", sa.String(length=128), nullable=False),
        sa.Column("unit_name", sa.String(length=128), server_default="", nullable=False),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("edition", sa.String(length=SHORT_LENGTH), server_default=EDITION_NONE, nullable=False),
        sa.Column("state", sa.String(length=SHORT_LENGTH), nullable=False),
        sa.Column("start_at", sa.BigInteger(), nullable=True),
        sa.Column("deadline_at", sa.BigInteger(), nullable=True),
        sa.Column("done_count", sa.Integer(), nullable=True),
        sa.Column("total_count", sa.Integer(), nullable=True),
        sa.Column("url", sa.String(length=500), server_default="", nullable=False),
        sa.Column("checked_at", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("submitted_at", sa.BigInteger(), nullable=True),
        sa.Column("missing_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("return_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("item_id", sa.Integer(), nullable=True),
        sa.Column("gmt_create", sa.BigInteger(), nullable=False),
        sa.Column("gmt_modified", sa.BigInteger(), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["app_user.id"], name="fk_study_task_user_id", ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["item_id"], ["notice_item.id"], name="fk_study_task_item_id", ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", "platform", "external_key", name="uq_study_task_user_platform_key"),
    )
    op.create_index("idx_study_task_item", TASK_TABLE, ["item_id"])


def downgrade() -> None:
    """Downgrade schema：平台账号与作业丢弃；已生成的事务保留，「已完成」旧版本不认识，改为已过期。"""
    op.drop_index("idx_study_task_item", table_name=TASK_TABLE)
    op.drop_table(TASK_TABLE)
    op.drop_index("idx_study_account_next_sync", table_name=ACCOUNT_TABLE)
    op.drop_table(ACCOUNT_TABLE)
    op.execute(_item.update().where(_item.c.status == STATUS_DONE).values(status=STATUS_EXPIRED))
    with op.batch_alter_table(ITEM_TABLE) as batch_op:
        batch_op.drop_column("origin")
