"""raw message sender name

Revision ID: 7c1d2e9a4b60
Revises: 35ab0a3f282f
Create Date: 2026-12-12 01:40:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "7c1d2e9a4b60"
down_revision: str | Sequence[str] | None = "35ab0a3f282f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    with op.batch_alter_table("raw_message") as batch_op:
        batch_op.add_column(sa.Column("sender_name", sa.String(length=128), nullable=False, server_default=""))


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table("raw_message") as batch_op:
        batch_op.drop_column("sender_name")
