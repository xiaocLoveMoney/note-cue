"""raw message conversation indexes

Revision ID: 9e4f3a1b7d25
Revises: 7c1d2e9a4b60
Create Date: 2026-12-12 03:30:00.000000

"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "9e4f3a1b7d25"
down_revision: str | Sequence[str] | None = "7c1d2e9a4b60"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

GROUP_SENT_INDEX = "idx_raw_message_group_sent"
GROUP_SENDER_SENT_INDEX = "idx_raw_message_group_sender_sent"
TABLE_NAME = "raw_message"


def upgrade() -> None:
    """Upgrade schema."""
    op.create_index(GROUP_SENT_INDEX, TABLE_NAME, ["group_id", "sent_at"])
    op.create_index(GROUP_SENDER_SENT_INDEX, TABLE_NAME, ["group_id", "sender_id", "sent_at"])


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(GROUP_SENDER_SENT_INDEX, table_name=TABLE_NAME)
    op.drop_index(GROUP_SENT_INDEX, table_name=TABLE_NAME)
