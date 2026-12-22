"""item_source.raw_message_id index

按消息反查事务（来源 QQ、清理过期消息时的外键级联）原来只能全表扫描。

Revision ID: c1f6a9e3d724
Revises: b8d2f4a6c917
Create Date: 2026-12-22

"""

from collections.abc import Sequence

from alembic import op

revision: str = "c1f6a9e3d724"
down_revision: str | Sequence[str] | None = "b8d2f4a6c917"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

MESSAGE_INDEX = "idx_item_source_message"
TABLE_NAME = "item_source"


def upgrade() -> None:
    """Upgrade schema."""
    op.create_index(MESSAGE_INDEX, TABLE_NAME, ["raw_message_id"])


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(MESSAGE_INDEX, table_name=TABLE_NAME)
