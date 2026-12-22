"""bulk batch and feedback source

Revision ID: e6b1c4d8f203
Revises: 361ed094ab61
Create Date: 2026-12-20 10:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e6b1c4d8f203"
down_revision: str | Sequence[str] | None = "361ed094ab61"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SHORT_STRING_LENGTH = 32
SOURCE_SINGLE = "single"


def upgrade() -> None:
    """Upgrade schema：反馈加来源列（已有反馈都是逐条点的，记为 single）；新增批量操作批次表，供限时撤销。"""
    with op.batch_alter_table("feedback") as batch_op:
        batch_op.add_column(
            sa.Column("source", sa.String(length=SHORT_STRING_LENGTH), server_default=SOURCE_SINGLE, nullable=False)
        )
    op.create_table(
        "bulk_batch",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("verdict", sa.String(length=SHORT_STRING_LENGTH), nullable=False),
        sa.Column("changed_count", sa.Integer(), nullable=False),
        sa.Column("remaining_count", sa.Integer(), nullable=False),
        sa.Column("undone_at", sa.BigInteger(), nullable=True),
        sa.Column("restored_count", sa.Integer(), nullable=False),
        sa.Column("gmt_create", sa.BigInteger(), nullable=False),
        sa.Column("gmt_modified", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("idx_bulk_batch_create", "bulk_batch", ["gmt_create"], unique=False)
    op.create_table(
        "bulk_batch_item",
        sa.Column("batch_id", sa.Integer(), nullable=False),
        sa.Column("item_id", sa.Integer(), nullable=False),
        sa.Column("previous_status", sa.String(length=SHORT_STRING_LENGTH), nullable=False),
        sa.Column("previous_is_relevant", sa.Boolean(), nullable=False),
        sa.Column("applied_status", sa.String(length=SHORT_STRING_LENGTH), nullable=False),
        sa.Column("applied_is_relevant", sa.Boolean(), nullable=False),
        sa.Column("applied_modified", sa.BigInteger(), nullable=False),
        sa.Column("feedback_id", sa.Integer(), nullable=True),
        sa.ForeignKeyConstraint(["batch_id"], ["bulk_batch.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["feedback_id"], ["feedback.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["item_id"], ["notice_item.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("batch_id", "item_id"),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table("bulk_batch_item")
    op.drop_index("idx_bulk_batch_create", table_name="bulk_batch")
    op.drop_table("bulk_batch")
    with op.batch_alter_table("feedback") as batch_op:
        batch_op.drop_column("source")
